"""Contradictory Claims Finder engine.

Finds factual claims that contradict each other across the pages of one
website. Five steps: ingest pages, extract claims (Claude, Batch API),
pair similar claims from different pages (local embeddings), judge each pair
(Claude, Batch API), and write a report.

Used by find_contradictions.py (command line) and by the Colab notebook,
which embeds a copy of this file.
"""
import csv, datetime, hashlib, json, os, re, time
from collections import Counter, defaultdict
from pathlib import Path
from urllib.parse import unquote, urlparse

RUNS_DIR = Path(os.environ.get('CCF_RUNS_DIR', 'runs'))

# Spend cap per run, in US dollars. A paid step will not be submitted if its
# high estimate plus what the run has already spent would go over this.
MAX_SPEND_USD = float(os.environ.get('CCF_MAX_SPEND_USD', '5'))

# =====================================================================
#  RUN DIR + STATE
# =====================================================================
STAGES = ['created', 'ingested', 'extract_gate', 'extract_running',
          'extracted', 'clustered', 'judge_gate', 'judge_running',
          'judged', 'reported']

def slugify(name):
    slug = re.sub(r'[^a-z0-9]+', '-', name.strip().lower()).strip('-')
    return slug or 'site'

class RunDir:
    """Wraps RUNS_DIR/<slug>/ and its state.json."""
    def __init__(self, slug):
        self.slug = slug
        self.path = RUNS_DIR / slug
        self.input_dir = self.path / 'input'
        self.state_path = self.path / 'state.json'
    @property
    def chunks(self):              return self.path / 'chunks.jsonl'
    @property
    def claims(self):              return self.path / 'claims.jsonl'
    @property
    def clusters(self):            return self.path / 'clusters.jsonl'
    @property
    def contradictions(self):      return self.path / 'contradictions.csv'
    @property
    def contradictions_only(self): return self.path / 'contradictions_only.csv'
    @property
    def report(self):              return self.path / 'report.md'
    def load(self):
        if not self.state_path.exists():
            return {}
        return json.loads(self.state_path.read_text())
    def save(self, state):
        state['updated_at'] = time.time()
        tmp = self.state_path.with_suffix('.json.tmp')
        tmp.write_text(json.dumps(state, indent=2, ensure_ascii=False))
        tmp.replace(self.state_path)
    def update(self, **fields):
        state = self.load()
        state.update(fields)
        self.save(state)
        return state

def create_run(site, domain_hint, thorough, exclude_substrings):
    slug = slugify(site)
    run = RunDir(slug)
    run.input_dir.mkdir(parents=True, exist_ok=True)
    run.update(slug=slug, site=site, domain_hint=domain_hint.strip(),
               thorough=bool(thorough),
               exclude_substrings=[s for s in exclude_substrings if s.strip()],
               status='created', created_at=time.time(), last_error=None,
               spent_usd=0.0)
    return run


# =====================================================================
#  STEP 1 — INGEST  (free, local)
# =====================================================================
HEADING_SENTINEL = '@@HEADING@@ '
GENERIC_CHROME = {
    'table of contents', 'no items found.', 'copy link', 'all articles',
    'learn more', 'read more', 'get started', 'subscribe', 'sign up',
    'share this article', 'back to top'}
GENERIC_CTA = [
    re.compile(r'^learn more\.?$', re.I), re.compile(r'^read more\.?$', re.I),
    re.compile(r'^get started.*$', re.I),
    re.compile(r'^subscribe.*newsletter.*$', re.I),
    re.compile(r'^sign up.*$', re.I),
    re.compile(r'^contact (us|sales).*$', re.I),
    re.compile(r'^request a (demo|consultation|quote).*$', re.I),
    re.compile(r'^thank you!.*submission.*received!?$', re.I),
    re.compile(r'^oops!.*submitting the form\.?$', re.I)]
FOOTER_CUT_MARKERS = ['Subscribe to our newsletter', 'Related Articles',
    'Get the guide', 'Start your journey', 'Sign up for our newsletter']
COMPONENT_PLACEHOLDER = re.compile(r'^\{\{[a-z0-9\-_]+\}\}$', re.I)
INVISIBLE_ONLY = re.compile(r'^[\s\u200b\u200c\u200d\u2060\ufeff\-]+$')
HTML_HINT = re.compile(r'<!doctype html|<html|<body|</(p|div|span|a|h[1-6])>', re.I)
CANONICAL_RE = re.compile(r'<link[^>]+rel=["\']canonical["\'][^>]+href=["\']([^"\']+)["\']', re.I)
OGURL_RE = re.compile(r'<meta[^>]+property=["\']og:url["\'][^>]+content=["\']([^"\']+)["\']', re.I)

def url_from_filename(name):
    stem = name
    for prefix in ('original_', 'rendered_'):
        if stem.startswith(prefix):
            stem = stem[len(prefix):]; break
    for ext in ('.txt', '.html', '.htm'):
        if stem.endswith(ext):
            stem = stem[:-len(ext)]; break
    for scheme in ('https', 'http'):
        if stem.startswith(scheme + '_'):
            rest = stem[len(scheme) + 1:]
            return unquote(scheme + '://' + rest.replace('_', '/'))
    return unquote('https://' + stem.replace('_', '/'))

def _is_html(sample):
    return bool(HTML_HINT.search(sample[:4000]))

def _html_to_text(raw):
    url = None
    m = CANONICAL_RE.search(raw) or OGURL_RE.search(raw)
    if m:
        url = m.group(1).strip()
    try:
        from bs4 import BeautifulSoup
        soup = BeautifulSoup(raw, 'html.parser')
        if url is None:
            link = soup.find('link', rel=lambda v: v and 'canonical' in v)
            if link and link.get('href'):
                url = link['href'].strip()
            else:
                og = soup.find('meta', property='og:url')
                if og and og.get('content'):
                    url = og['content'].strip()
        for tag in soup(['nav', 'footer', 'script', 'style', 'aside',
                         'header', 'noscript', 'iframe', 'form', 'button',
                         'svg']):
            tag.decompose()
        for h in soup.find_all(['h1', 'h2', 'h3']):
            h.insert_before('\n\n' + HEADING_SENTINEL + h.get_text(' ', strip=True) + '\n\n')
        text = soup.get_text('\n')
    except Exception:
        text = re.sub(r'<[^>]+>', ' ', raw)
    return url, text

def _split_paragraphs(text):
    out = []
    for block in re.split(r'\n\s*\n', text):
        joined = re.sub(r'[ \t]+', ' ', block.replace('\n', ' ')).strip()
        if joined:
            out.append(joined)
    return out

def _norm(p):
    return re.sub(r'\s+', ' ', p).strip().lower()

def _phash(p):
    body = p[len(HEADING_SENTINEL):] if p.startswith(HEADING_SENTINEL) else p
    return hashlib.sha1(_norm(body).encode()).hexdigest()

def _trim_footer(text):
    cut = len(text)
    for marker in FOOTER_CUT_MARKERS:
        i = text.find(marker)
        if i != -1 and i < cut:
            cut = i
    return text[:cut]

def _is_chrome(p):
    body = p[len(HEADING_SENTINEL):] if p.startswith(HEADING_SENTINEL) else p
    n = _norm(body)
    if n in GENERIC_CHROME:
        return True
    if COMPONENT_PLACEHOLDER.match(body.strip()):
        return True
    if INVISIBLE_ONLY.match(body):
        return True
    if re.fullmatch(r'(updated\s+)?\w+\s+\d{1,2},\s+\d{4}', n):
        return True
    return False

def _is_cta(p):
    body = p[len(HEADING_SENTINEL):] if p.startswith(HEADING_SENTINEL) else p
    return any(rx.match(body) for rx in GENERIC_CTA)

def _is_heading(p):
    if p.startswith(HEADING_SENTINEL):
        return True
    if len(p) > 120 or '\n' in p:
        return False
    if not re.search(r'[A-Za-z]', p):
        return False
    return len(p.split()) <= 18

def _clean_paragraphs(raw):
    url = None
    if _is_html(raw):
        url, text = _html_to_text(raw)
    else:
        text = raw
    text = _trim_footer(text)
    paras = _split_paragraphs(text)
    keep = [p for p in paras if not _is_chrome(p) and not _is_cta(p)]
    return url, keep

def _chunk_by_heading(paragraphs):
    sections, heading, body = [], None, []
    for p in paragraphs:
        if _is_heading(p):
            if body:
                sections.append((heading, ' '.join(body)))
                body = []
            heading = p[len(HEADING_SENTINEL):] if p.startswith(HEADING_SENTINEL) else p
        else:
            body.append(p)
    if body:
        sections.append((heading, ' '.join(body)))
    return sections

def ingest(run, dedup_pct=3.0):
    files = sorted(p for p in run.input_dir.iterdir()
                   if p.suffix.lower() in ('.txt', '.html', '.htm') and p.is_file())
    if not files:
        raise RuntimeError('No .txt/.html files found in ' + str(run.input_dir) +
                           '. Expected a Screaming Frog page-export folder.')
    parsed = {}
    for f in files:
        raw = f.read_text(encoding='utf-8', errors='replace')
        parsed[f] = _clean_paragraphs(raw)
    freq = Counter()
    for _, paras in parsed.values():
        for h in {_phash(p) for p in paras}:
            freq[h] += 1
    n_files = len(files)
    threshold = max(2, round(n_files * dedup_pct / 100.0))
    boilerplate = {h for h, c in freq.items() if c >= threshold}
    n_url_from_filename = n_with_content = total_chunks = 0
    samples = []
    with run.chunks.open('w') as out:
        for f in files:
            url, paras = parsed[f]
            if not url:
                url = url_from_filename(f.name)
                n_url_from_filename += 1
            kept = [p for p in paras
                    if not (_phash(p) in boilerplate and not _is_heading(p))]
            sections = _chunk_by_heading(kept)
            title = sections[0][0] if sections and sections[0][0] else None
            file_chunks = 0
            for heading, bodytext in sections:
                if len(bodytext) < 80:
                    continue
                rec = {'url': url, 'title': title, 'page_section': heading,
                       'text': bodytext, 'source_file': f.name}
                out.write(json.dumps(rec, ensure_ascii=False) + '\n')
                total_chunks += 1
                file_chunks += 1
                if len(samples) < 5:
                    preview = bodytext[:240] + ('...' if len(bodytext) > 240 else '')
                    samples.append({'url': url, 'section': heading or '(none)',
                                    'text': preview})
            if file_chunks:
                n_with_content += 1
    if total_chunks == 0:
        raise RuntimeError('Ingestion produced 0 chunks — the export may be '
                           'empty, all-boilerplate, or an unexpected format.')
    return {'n_files': n_files, 'n_files_with_content': n_with_content,
            'n_chunks': total_chunks, 'n_url_from_filename': n_url_from_filename,
            'boilerplate_paragraphs_learned': len(boilerplate),
            'samples': samples}


# =====================================================================
#  STEP 2 — EXTRACT  (Claude Haiku, Batch API; paid)
# =====================================================================
# Prices are US dollars per million tokens at Batch API rates (half the
# standard price). Check https://www.anthropic.com/pricing if you change
# models, and update these numbers so the estimates stay right.
EXTRACT_MODEL = os.environ.get('CCF_EXTRACT_MODEL', 'claude-haiku-5-5')
X_PRICE_INPUT, X_PRICE_CACHE_WRITE = 0.05, 0.0625
X_PRICE_CACHE_READ, X_PRICE_OUTPUT = 0.005, 0.25

EXTRACT_SYSTEM = '''You extract atomic factual claims from web content for cross-page contradiction detection.

The content is from the website "{site}"{domain_clause}.

For each input chunk, return ONLY a JSON array (no prose, no markdown fence). Each element:
{{
  "claim_text": "<one-sentence atomic claim>",
  "claim_type": "<one of: timeline | price | eligibility | process_step | statistic | comparison | capability | geographic | other>",
  "entities": ["<entity1>", "<entity2>", ...],
  "source_snippet": "<exact substring (<=200 chars) from the chunk that supports the claim>"
}}

Rules:
- Only verifiable factual claims. SKIP marketing language, opinions, CTAs, questions, hedged statements, and definitions of terms.
- Verifiable = specific timelines, prices/fees, eligibility rules, process steps, capabilities, geographic restrictions, statistics, comparisons.
- Atomic = ONE claim per object. Split compound statements into multiple objects.
- entities = key named entities only (product/plan names, form or document names, organizations, places, ages, amounts, dates).
- source_snippet = exact verbatim substring from the chunk, <= 200 chars.
- If the chunk has no factual claims, return [].
- Output ONLY the JSON array. No prose before or after.'''

def x_build_system(state):
    hint = (state.get('domain_hint') or '').strip()
    clause = (', whose content is about ' + hint) if hint else ''
    return EXTRACT_SYSTEM.format(site=state.get('site', 'the site'),
                                domain_clause=clause)

def _x_load_chunks(run):
    return [json.loads(l) for l in run.chunks.open()]

def _x_user_message(chunk):
    section = chunk.get('page_section') or '(none)'
    return 'Section heading: ' + section + '\n\nChunk text:\n' + chunk['text']

def _toks(text):
    return max(1, len(text) // 4)

def extract_estimate(run):
    state = run.load()
    chunks = _x_load_chunks(run)
    n = len(chunks)
    sys_t = _toks(x_build_system(state))
    user_t = sum(_toks(_x_user_message(c)) for c in chunks)
    cache_write = sys_t
    cache_read = sys_t * (n - 1) if n > 1 else 0
    out_low, out_high = n * 3 * 60, n * 5 * 100
    cost_low = (user_t * X_PRICE_INPUT + cache_write * X_PRICE_CACHE_WRITE
                + cache_read * X_PRICE_CACHE_READ + out_low * X_PRICE_OUTPUT) / 1e6
    cost_high = (user_t * X_PRICE_INPUT + cache_write * X_PRICE_CACHE_WRITE
                 + cache_read * X_PRICE_CACHE_READ + out_high * X_PRICE_OUTPUT) / 1e6
    text = ('Step 2 — claim extraction (' + EXTRACT_MODEL + ', Batch API + prompt caching)\n'
            + 'Chunks to process: {:,}\n'.format(n)
            + 'Approx input tokens: {:,}\n'.format(sys_t + user_t + cache_read)
            + 'Approx output tokens: {:,}–{:,} (3–5 claims/chunk)\n'.format(out_low, out_high)
            + 'ESTIMATED COST: ${:.3f} – ${:.3f}\n'.format(cost_low, cost_high)
            + '(heuristic token counts, typically within ±15%)')
    return {'n_chunks': n, 'cost_low': round(cost_low, 2),
            'cost_high': round(cost_high, 2), 'text': text}

def _anth(api_key=None):
    # With api_key=None the SDK reads ANTHROPIC_API_KEY from the environment.
    import anthropic
    return anthropic.Anthropic(api_key=api_key) if api_key else anthropic.Anthropic()

def check_budget(run, cost_high):
    """Raise if submitting a step that may cost cost_high would break the cap."""
    st = run.load()
    cap = float(st.get('max_spend_usd', MAX_SPEND_USD))
    spent = float(st.get('spent_usd', 0.0))
    if spent + cost_high > cap:
        raise RuntimeError(
            'Spend cap reached: this step could cost up to ${:.2f}, the run has '
            'spent ${:.2f}, and the cap is ${:.2f}. Raise MAX_SPEND_USD (or '
            '--max-spend) if you want to go ahead, or use EXCLUDE_SUBSTRINGS / '
            'fewer pages to make the job smaller.'.format(cost_high, spent, cap))

def _usage_cost(usage, p_in, p_cw, p_cr, p_out):
    if usage is None:
        return 0.0
    g = lambda k: (getattr(usage, k, 0) or 0)
    return (g('input_tokens') * p_in + g('cache_creation_input_tokens') * p_cw
            + g('cache_read_input_tokens') * p_cr + g('output_tokens') * p_out) / 1e6

def _text_of(message):
    return next((blk.text for blk in message.content
                 if getattr(blk, 'type', None) == 'text'), '')

def extract_submit(run, api_key):
    from anthropic.types.message_create_params import MessageCreateParamsNonStreaming
    from anthropic.types.messages.batch_create_params import Request
    state = run.load()
    if state.get('extract_batch_id'):
        return state['extract_batch_id']
    check_budget(run, extract_estimate(run)['cost_high'])
    chunks = _x_load_chunks(run)
    system = x_build_system(state)
    requests = [Request(custom_id='chunk-{:05d}'.format(i),
        params=MessageCreateParamsNonStreaming(model=EXTRACT_MODEL, max_tokens=4096,
            thinking={'type': 'disabled'},
            system=[{'type': 'text', 'text': system,
                     'cache_control': {'type': 'ephemeral'}}],
            messages=[{'role': 'user', 'content': _x_user_message(c)}]))
        for i, c in enumerate(chunks)]
    batch = _anth(api_key).messages.batches.create(requests=requests)
    run.update(extract_batch_id=batch.id, status='extract_running')
    return batch.id

def extract_status(run, api_key):
    bid = run.load()['extract_batch_id']
    b = _anth(api_key).messages.batches.retrieve(bid)
    rc = b.request_counts
    return {'batch_id': bid, 'processing_status': b.processing_status,
            'succeeded': rc.succeeded, 'errored': rc.errored,
            'processing': rc.processing}

def extract_collect(run, api_key):
    bid = run.load()['extract_batch_id']
    cl = _anth(api_key)
    b = cl.messages.batches.retrieve(bid)
    if b.processing_status != 'ended':
        raise RuntimeError('Batch not ended (status: ' + b.processing_status + ').')
    chunks = _x_load_chunks(run)
    by_id = {'chunk-{:05d}'.format(i): c for i, c in enumerate(chunks)}
    total = n_ok = n_err = n_bad = 0
    cost = 0.0
    with run.claims.open('w') as out:
        for r in cl.messages.batches.results(bid):
            src = by_id.get(r.custom_id)
            if src is None:
                continue
            if r.result.type != 'succeeded':
                n_err += 1
                continue
            msg = r.result.message
            cost += _usage_cost(msg.usage, X_PRICE_INPUT, X_PRICE_CACHE_WRITE,
                                X_PRICE_CACHE_READ, X_PRICE_OUTPUT)
            if msg.stop_reason == 'refusal':
                n_err += 1
                continue
            n_ok += 1
            try:
                claims = json.loads(_extract_json_array(_text_of(msg)))
                if not isinstance(claims, list):
                    raise ValueError('not a list')
            except (json.JSONDecodeError, ValueError):
                n_bad += 1
                continue
            for c in claims:
                if not isinstance(c, dict):
                    continue
                c['source_url'] = src['url']
                c['page_section'] = src.get('page_section')
                c['source_file'] = src['source_file']
                c['source_chunk_id'] = r.custom_id
                out.write(json.dumps(c, ensure_ascii=False) + '\n')
                total += 1
    spent = float(run.load().get('spent_usd', 0.0)) + cost
    run.update(status='extracted', claims_count=total, extract_succeeded=n_ok,
               extract_errored=n_err, extract_parse_failed=n_bad,
               extract_cost_usd=round(cost, 4), spent_usd=round(spent, 4))
    return {'claims': total, 'succeeded': n_ok, 'errored': n_err,
            'parse_failed': n_bad, 'cost_usd': cost}


# =====================================================================
#  STEP 3 — PAIR  (local MiniLM embeddings; free)
# =====================================================================
# Each qualifying cross-URL edge becomes its own 2-claim cluster. Transitive
# single-linkage merging is deliberately NOT used — at corpus scale it
# collapses into one giant useless component.
TOP_K = 10
EMBED_MODEL = 'sentence-transformers/all-MiniLM-L6-v2'
SIM_THRESHOLD = 0.90           # default: fewer pairs, cheaper, high precision
SIM_THRESHOLD_THOROUGH = 0.80  # thorough mode: 5 to 7 times more pairs

def _c_load_claims(run):
    return [json.loads(l) for l in run.claims.open()]

def cluster(run):
    import numpy as np
    from sentence_transformers import SentenceTransformer
    state = run.load()
    sim_threshold = SIM_THRESHOLD_THOROUGH if state.get('thorough') else SIM_THRESHOLD
    excludes = [s.lower() for s in state.get('exclude_substrings', [])]
    claims = _c_load_claims(run)
    n = len(claims)
    if n < 2:
        raise RuntimeError('Need >=2 claims, got {}.'.format(n))
    model = SentenceTransformer(EMBED_MODEL)
    embs = model.encode([c['claim_text'] for c in claims],
                        normalize_embeddings=True, show_progress_bar=True)
    embs = np.asarray(embs, dtype=np.float32)
    sim = embs @ embs.T
    np.fill_diagonal(sim, -1.0)
    def excluded(url):
        u = (url or '').lower()
        return any(sub in u for sub in excludes)
    edge_score = {}
    for i in range(n):
        url_i = claims[i]['source_url']
        if excluded(url_i):
            continue
        row = sim[i]
        for j in np.argsort(-row)[:TOP_K]:
            j = int(j)
            if row[j] < sim_threshold:
                break
            url_j = claims[j]['source_url']
            if url_j == url_i or excluded(url_j):
                continue
            a, b = (i, j) if i < j else (j, i)
            s = float(row[j])
            if edge_score.get((a, b), 0.0) < s:
                edge_score[(a, b)] = s
    ordered = sorted(edge_score, key=lambda e: -edge_score[e])
    with run.clusters.open('w') as out:
        for cid, (a, b) in enumerate(ordered):
            members = []
            for idx in (a, b):
                c = claims[idx]
                members.append({'claim_index': idx, 'claim_text': c['claim_text'],
                    'claim_type': c.get('claim_type', 'other'),
                    'entities': c.get('entities', []),
                    'source_snippet': c.get('source_snippet', ''),
                    'source_url': c['source_url'],
                    'page_section': c.get('page_section'),
                    'source_chunk_id': c.get('source_chunk_id')})
            out.write(json.dumps({'cluster_id': 'cluster-{:05d}'.format(cid),
                'size': 2,
                'unique_urls': len({m['source_url'] for m in members}),
                'members': members,
                'edges': [{'claim_a': a, 'claim_b': b,
                           'similarity': round(edge_score[(a, b)], 4)}]},
                ensure_ascii=False) + '\n')
    upd = {'status': 'clustered', 'clusters_count': len(ordered),
           'sim_threshold': sim_threshold}
    if not state.get('claims_count'):
        upd['claims_count'] = n
    run.update(**upd)
    return {'clusters': len(ordered), 'sim_threshold': sim_threshold,
            'claims': n}


# =====================================================================
#  STEP 4 — JUDGE  (Claude Sonnet, Batch API; paid; supports retry)
# =====================================================================
JUDGE_MODEL = os.environ.get('CCF_JUDGE_MODEL', 'claude-sonnet-5-5')
# Effort controls how much the judge model thinks before answering
# (low, medium, high). Thinking tokens are billed as output tokens.
JUDGE_EFFORT = os.environ.get('CCF_JUDGE_EFFORT', 'medium')
J_PRICE_INPUT, J_PRICE_CACHE_WRITE = 1.00, 1.25
J_PRICE_CACHE_READ, J_PRICE_OUTPUT = 0.05, 5.00
CSV_COLUMNS = ['cluster_id', 'classification', 'claim_type_a', 'claim_type_b',
    'claim_a', 'url_a', 'snippet_a', 'claim_b', 'url_b', 'snippet_b', 'reasoning']
SEVERITY = {'contradict': 0, 'nuanced': 1, 'agree': 2, 'unrelated': 3}

JUDGE_SYSTEM = '''You classify pairs of factual claims for cross-page contradiction detection on the website "{site}"{domain_clause}.

Each input is a cluster of 2 claims an embedding model judged semantically similar AND that came from different URLs on the site. For every unordered pair within the cluster, decide how the claims relate.

CLASSIFICATION RUBRIC
- contradict — Incompatible factual statements about the same thing; a reader cannot believe both (e.g. one page says "$535", another says "$1,440" for the same item at the same time).
- nuanced — Reconcilable but the inconsistent phrasing is misleading or one looks stale: same fact in different units, one a stricter subset of the other, or close-but-non-matching numbers that could both be true at different times. Reasoning must explain the gap.
- agree — Affirm the same fact from different angles. No conflict.
- unrelated — Different things despite surface similarity (shared vocabulary, names, "$"). Embedder false-positives go here.

OUTPUT FORMAT
Output ONLY a JSON array (no prose, no markdown fence). Each element:
{{
  "a": <claim_index integer>,
  "b": <claim_index integer where b > a>,
  "classification": "contradict" | "nuanced" | "agree" | "unrelated",
  "reasoning": "<1-2 sentences; substantive for contradict/nuanced; short phrase OK for agree/unrelated>"
}}
Use the claim_index values exactly as given. Cover every unordered pair.
Compare using source_snippet (raw page evidence) as primary input — claim_text is a paraphrase and may smooth over real wording differences.'''

def j_build_system(state):
    hint = (state.get('domain_hint') or '').strip()
    clause = (' (content about ' + hint + ')') if hint else ''
    return JUDGE_SYSTEM.format(site=state.get('site', 'the site'),
                               domain_clause=clause)

def _j_load_clusters(run):
    return [json.loads(l) for l in run.clusters.open()]

def _judged_cluster_ids(run):
    if not run.contradictions.exists():
        return set()
    with run.contradictions.open(encoding='utf-8') as fh:
        return {row['cluster_id'] for row in csv.DictReader(fh)}

def missing_clusters(run):
    done = _judged_cluster_ids(run)
    return [c for c in _j_load_clusters(run) if c['cluster_id'] not in done]

def _j_user_message(cl):
    lines = ['Cluster {} ({} members across {} URLs):'.format(
        cl['cluster_id'], cl['size'], cl['unique_urls']), '']
    for m in cl['members']:
        lines += ['claim_index={}'.format(m['claim_index']),
            '  claim_text:     ' + m['claim_text'],
            '  source_url:     ' + m['source_url'],
            '  page_section:   ' + (m.get('page_section') or '(none)'),
            '  source_snippet: ' + m['source_snippet'], '']
    pairs = cl['size'] * (cl['size'] - 1) // 2
    lines.append('Emit {} pair judgment(s), one per unordered pair (a<b).'.format(pairs))
    return '\n'.join(lines)

def _j_estimate_for(state, clusters, label):
    n = len(clusters)
    sys_t = _toks(j_build_system(state))
    user_t = sum(_toks(_j_user_message(c)) for c in clusters)
    pairs = sum(c['size'] * (c['size'] - 1) // 2 for c in clusters)
    cache_write = sys_t
    cache_read = sys_t * (n - 1) if n > 1 else 0
    out_low, out_high = pairs * 150, pairs * 900  # includes thinking tokens
    base = user_t * J_PRICE_INPUT + cache_write * J_PRICE_CACHE_WRITE + cache_read * J_PRICE_CACHE_READ
    cost_low = (base + out_low * J_PRICE_OUTPUT) / 1e6
    cost_high = (base + out_high * J_PRICE_OUTPUT) / 1e6
    text = ('Step 4 — ' + label + ' (' + JUDGE_MODEL + ', Batch API + prompt caching)\n'
            + 'Clusters to judge: {:,}  (pair judgments: {:,})\n'.format(n, pairs)
            + 'Approx input tokens: {:,}\n'.format(sys_t + user_t + cache_read)
            + 'ESTIMATED COST: ${:.3f} – ${:.3f}\n'.format(cost_low, cost_high)
            + '(heuristic token counts, typically within ±15%)')
    return {'n_clusters': n, 'cost_low': round(cost_low, 2),
            'cost_high': round(cost_high, 2), 'text': text}

def judge_estimate(run):
    return _j_estimate_for(run.load(), _j_load_clusters(run),
                           'contradiction judging')

def judge_estimate_retry(run):
    return _j_estimate_for(run.load(), missing_clusters(run),
                           'RETRY of failed/unjudged clusters')

def _j_submit(run, api_key, clusters, batch_key, status_after):
    from anthropic.types.message_create_params import MessageCreateParamsNonStreaming
    from anthropic.types.messages.batch_create_params import Request
    state = run.load()
    if state.get(batch_key):
        return state[batch_key]
    if not clusters:
        raise RuntimeError('No clusters to submit.')
    check_budget(run, _j_estimate_for(state, clusters, 'judging')['cost_high'])
    system = j_build_system(state)
    requests = [Request(custom_id=cl['cluster_id'],
        params=MessageCreateParamsNonStreaming(model=JUDGE_MODEL, max_tokens=16000,
            output_config={'effort': JUDGE_EFFORT},
            system=[{'type': 'text', 'text': system,
                     'cache_control': {'type': 'ephemeral'}}],
            messages=[{'role': 'user', 'content': _j_user_message(cl)}]))
        for cl in clusters]
    batch = _anth(api_key).messages.batches.create(requests=requests)
    run.update(**{batch_key: batch.id, 'status': status_after})
    return batch.id

def judge_submit(run, api_key):
    return _j_submit(run, api_key, _j_load_clusters(run),
                     'judge_batch_id', 'judge_running')

def judge_submit_retry(run, api_key):
    return _j_submit(run, api_key, missing_clusters(run),
                     'judge_retry_batch_id', 'judge_retry_running')

def judge_status(run, api_key, retry=False):
    bid = run.load()['judge_retry_batch_id' if retry else 'judge_batch_id']
    b = _anth(api_key).messages.batches.retrieve(bid)
    rc = b.request_counts
    return {'batch_id': bid, 'processing_status': b.processing_status,
            'succeeded': rc.succeeded, 'errored': rc.errored,
            'processing': rc.processing}

def _extract_json_array(text):
    # Models sometimes wrap the JSON array in ```json fences or add a line of
    # prose before it. Strip both before json.loads.
    text = text.strip()
    if '```' in text:
        parts = text.split('```', 2)
        if len(parts) >= 2:
            cand = parts[1]
            if cand.startswith('json'):
                cand = cand[4:]
            text = cand.strip()
    if not text.startswith('['):
        start = text.find('[')
        if start != -1:
            depth, end = 0, -1
            for k in range(start, len(text)):
                if text[k] == '[':
                    depth += 1
                elif text[k] == ']':
                    depth -= 1
                    if depth == 0:
                        end = k
                        break
            if end != -1:
                text = text[start:end + 1]
    return text

def _parse_batch(cl, bid, clusters_by_id):
    rows, n_ok, n_err, n_bad = [], 0, 0, 0
    cost = 0.0
    for r in cl.messages.batches.results(bid):
        cluster_ = clusters_by_id.get(r.custom_id)
        if cluster_ is None:
            continue
        if r.result.type != 'succeeded':
            n_err += 1
            continue
        msg = r.result.message
        cost += _usage_cost(msg.usage, J_PRICE_INPUT, J_PRICE_CACHE_WRITE,
                            J_PRICE_CACHE_READ, J_PRICE_OUTPUT)
        if msg.stop_reason == 'refusal':
            n_err += 1
            continue
        n_ok += 1
        text = _text_of(msg)
        try:
            judged = json.loads(_extract_json_array(text))
            if not isinstance(judged, list):
                raise ValueError
        except (json.JSONDecodeError, ValueError):
            n_bad += 1
            continue
        by_idx = {m['claim_index']: m for m in cluster_['members']}
        for p in judged:
            if not isinstance(p, dict):
                continue
            a, b2 = by_idx.get(p.get('a')), by_idx.get(p.get('b'))
            cls = p.get('classification')
            if a is None or b2 is None or cls not in SEVERITY:
                continue
            rows.append({'cluster_id': r.custom_id, 'classification': cls,
                'claim_type_a': a.get('claim_type', 'other'),
                'claim_type_b': b2.get('claim_type', 'other'),
                'claim_a': a['claim_text'], 'url_a': a['source_url'],
                'snippet_a': a['source_snippet'],
                'claim_b': b2['claim_text'], 'url_b': b2['source_url'],
                'snippet_b': b2['source_snippet'],
                'reasoning': p.get('reasoning', '')})
    return rows, n_ok, n_err, n_bad, cost

def _write_csv(run, rows):
    rows.sort(key=lambda x: (SEVERITY[x['classification']], x['cluster_id']))
    with run.contradictions.open('w', newline='', encoding='utf-8') as fh:
        w = csv.DictWriter(fh, fieldnames=CSV_COLUMNS, quoting=csv.QUOTE_MINIMAL)
        w.writeheader()
        w.writerows(rows)

def _finalize_state(run, rows, n_ok, n_err, n_bad, cost):
    state = run.load()
    spent = float(state.get('spent_usd', 0.0)) + cost
    total_clusters = state.get('clusters_count', 0)
    judged = len({r['cluster_id'] for r in rows})
    counts = Counter(r['classification'] for r in rows)
    run.update(status='judged',
        judged_counts={k: counts.get(k, 0)
                       for k in ['contradict', 'nuanced', 'agree', 'unrelated']},
        judge_succeeded=n_ok, judge_errored=n_err, judge_parse_failed=n_bad,
        clusters_judged=judged,
        clusters_unjudged=max(0, total_clusters - judged),
        judge_cost_usd=round(float(state.get('judge_cost_usd', 0.0)) + cost, 4),
        spent_usd=round(spent, 4))
    return {'rows': len(rows), 'clusters_judged': judged,
            'clusters_unjudged': max(0, total_clusters - judged),
            'succeeded': n_ok, 'errored': n_err, 'parse_failed': n_bad,
            'cost_usd': cost}

def judge_collect(run, api_key):
    bid = run.load()['judge_batch_id']
    cl = _anth(api_key)
    b = cl.messages.batches.retrieve(bid)
    if b.processing_status != 'ended':
        raise RuntimeError('Batch not ended (status: ' + b.processing_status + ').')
    clusters_by_id = {c['cluster_id']: c for c in _j_load_clusters(run)}
    rows, n_ok, n_err, n_bad, cost = _parse_batch(cl, bid, clusters_by_id)
    _write_csv(run, rows)
    return _finalize_state(run, rows, n_ok, n_err, n_bad, cost)

def judge_collect_retry(run, api_key):
    bid = run.load()['judge_retry_batch_id']
    cl = _anth(api_key)
    b = cl.messages.batches.retrieve(bid)
    if b.processing_status != 'ended':
        raise RuntimeError('Retry batch not ended (status: ' + b.processing_status + ').')
    clusters_by_id = {c['cluster_id']: c for c in _j_load_clusters(run)}
    new_rows, n_ok, n_err, n_bad, cost = _parse_batch(cl, bid, clusters_by_id)
    existing = []
    if run.contradictions.exists():
        with run.contradictions.open(encoding='utf-8') as fh:
            existing = list(csv.DictReader(fh))
    retried_ids = {r['cluster_id'] for r in new_rows}
    merged = [r for r in existing if r['cluster_id'] not in retried_ids]
    merged.extend(new_rows)
    _write_csv(run, merged)
    out = _finalize_state(run, merged, n_ok, n_err, n_bad, cost)
    run.update(judge_retry_batch_id=None)
    return out


# =====================================================================
#  STEP 5 — REPORT  (deterministic; free)
# =====================================================================
TYPE_LABEL = {'price': 'Prices / fees',
    'timeline': 'Timelines & processing times',
    'eligibility': 'Eligibility rules', 'process_step': 'Process steps',
    'statistic': 'Statistics', 'comparison': 'Comparisons',
    'capability': 'Capabilities / features', 'geographic': 'Geographic',
    'other': 'Other'}

def _md_link(url):
    slug = url.rstrip('/').rsplit('/', 1)[-1] or url
    return '[' + slug + '](' + url + ')'

def _r_rows(run):
    with run.contradictions.open(encoding='utf-8') as fh:
        return list(csv.DictReader(fh))

def report(run):
    state = run.load()
    rows = _r_rows(run)
    counts = Counter(r['classification'] for r in rows)
    contradicts = [r for r in rows if r['classification'] == 'contradict']
    nuanced = [r for r in rows if r['classification'] == 'nuanced']
    if contradicts:
        with run.contradictions_only.open('w', newline='', encoding='utf-8') as fh:
            w = csv.DictWriter(fh, fieldnames=rows[0].keys(),
                               quoting=csv.QUOTE_MINIMAL)
            w.writeheader()
            w.writerows(contradicts)
    by_type = defaultdict(list)
    for r in contradicts:
        by_type[r.get('claim_type_a') or 'other'].append(r)
    ordered_types = sorted(by_type, key=lambda t: -len(by_type[t]))
    site = state.get('site', 'the site')
    today = datetime.date.today().isoformat()
    thr = state.get('sim_threshold', 0.90)
    mode = 'thorough (higher recall)' if state.get('thorough') else 'high-precision'
    clusters_total = state.get('clusters_count') or 0
    clusters_judged = len({r['cluster_id'] for r in rows})
    clusters_unjudged = max(0, clusters_total - clusters_judged)
    coverage = (100.0 * clusters_judged / clusters_total) if clusters_total else 100.0
    L = []
    L.append('# ' + site + ': contradictory claims report\n')
    L.append('**Generated:** ' + today + '  ')
    L.append('**Mode:** ' + mode + ' (similarity threshold ' + str(thr) + ', pair-only)  ')
    if state.get('domain_hint'):
        L.append('**Content domain:** ' + state['domain_hint'] + '  ')
    L.append('')
    L.append('## Summary\n')
    L.append('| Classification | Count | Meaning |')
    L.append('|---|---:|---|')
    L.append('| **contradict** | {} | Incompatible facts — a reader cannot believe both |'.format(counts.get('contradict', 0)))
    L.append('| **nuanced** | {} | Reconcilable but misleading or one looks stale |'.format(counts.get('nuanced', 0)))
    L.append('| agree | {} | Same fact stated consistently (good) |'.format(counts.get('agree', 0)))
    L.append('| unrelated | {} | Embedder false-positives, correctly dismissed |'.format(counts.get('unrelated', 0)))
    L.append('')
    L.append('From **{} extracted claims** across **{} cross-page candidate pairs**, '
             'the pipeline found **{} genuine contradictions** and '
             '**{} nuanced inconsistencies**.'.format(
                 state.get('claims_count', '?'), state.get('clusters_count', '?'),
                 len(contradicts), len(nuanced)))
    L.append('')
    if clusters_unjudged > 0:
        L.append('> ⚠️ **PARTIAL COVERAGE — this report is incomplete.** '
                 'Only **{:,} of {:,}** candidate pairs ({:.0f}%) were judged; '
                 '**{:,} were not** (Step-4 batch errors, typically depleted API '
                 'credit). The findings below are real but a *floor* — '
                 'proportionally there are likely ~{:,} more contradictions in '
                 'the unjudged pairs. Top up credit and run the retry step to '
                 'complete this report.'.format(
                     clusters_judged, clusters_total, coverage, clusters_unjudged,
                     round(len(contradicts) * clusters_unjudged / max(1, clusters_judged))))
        L.append('')
    if not contradicts:
        L.append('No genuine contradictions were found at this threshold. '
                 'Consider re-running in thorough mode (0.80) for higher recall.')
    else:
        L.append('---\n')
        L.append('## Genuine contradictions, grouped by type\n')
        for t in ordered_types:
            label = TYPE_LABEL.get(t, t)
            group = by_type[t]
            L.append('### ' + label + ' — {} pair(s)\n'.format(len(group)))
            for r in group:
                L.append('- **' + _md_link(r['url_a']) + '** vs **' + _md_link(r['url_b']) + '**')
                L.append('  - ' + r['reasoning'])
                L.append('  - A: "' + r['snippet_a'].strip() + '"')
                L.append('  - B: "' + r['snippet_b'].strip() + '"')
            L.append('')
    if nuanced:
        L.append('---\n')
        L.append('## Nuanced inconsistencies — {}\n'.format(len(nuanced)))
        ncount = Counter(r.get('claim_type_a') or 'other' for r in nuanced)
        L.append('Lower-severity (no page is *wrong*, just inconsistent or '
                 'less complete). Recommended as a separate editorial pass. '
                 'Breakdown by type:\n')
        L.append('| Type | Count |')
        L.append('|---|---:|')
        for t, c in ncount.most_common():
            L.append('| ' + TYPE_LABEL.get(t, t) + ' | {} |'.format(c))
        L.append('\nFull detail in `contradictions.csv` (filter '
                 '`classification=nuanced`).')
        L.append('')
    L.append('---\n')
    L.append('## Methodology & caveats\n')
    L.append('| Step | What ran |')
    L.append('|---|---|')
    L.append('| 1 Ingest | {} files → {} chunks (auto boilerplate removal) |'.format(
        state.get('n_files', '?'), state.get('n_chunks', '?')))
    L.append('| 2 Extract | {} (Batch API) → {} claims |'.format(EXTRACT_MODEL, state.get('claims_count', '?')))
    L.append('| 3 Cluster | MiniLM-L6-v2, threshold {}, pair-only → {} pairs |'.format(
        thr, state.get('clusters_count', '?')))
    L.append('| 4 Judge | {} (Batch API, effort {}) → {:,}/{:,} pairs judged ({:.0f}% coverage), {:,} judgments |'.format(
        JUDGE_MODEL, JUDGE_EFFORT, clusters_judged, clusters_total, coverage, len(rows)))
    L.append('')
    L.append('**API cost for this run:** ${:.2f} (extraction ${:.2f}, judging ${:.2f}), '
             'worked out from the token counts Anthropic returned.'.format(
                 float(state.get('spent_usd', 0.0)),
                 float(state.get('extract_cost_usd', 0.0)),
                 float(state.get('judge_cost_usd', 0.0))))
    L.append('')
    L.append('This run is **' + mode + '**. At threshold ' + str(thr) + ', '
             'contradictions with lower surface similarity are not surfaced; a '
             'thorough-mode (0.80) re-run improves recall at higher cost. Claims '
             'inside unrendered CMS/template components are not analyzed unless '
             'the export was rendered.')
    L.append('')
    L.append('## Artifacts\n')
    L.append('| File | Contents |')
    L.append('|---|---|')
    L.append('| `report.md` | This report |')
    L.append('| `contradictions.csv` | All pairwise judgments |')
    L.append('| `contradictions_only.csv` | Genuine contradictions only (content team) |')
    L.append('| `clusters.jsonl` / `claims.jsonl` / `chunks.jsonl` | Intermediates |')
    L.append('')
    run.report.write_text('\n'.join(L), encoding='utf-8')
    run.update(status='reported', report_contradictions=len(contradicts),
               report_nuanced=len(nuanced), clusters_judged=clusters_judged,
               clusters_unjudged=clusters_unjudged)
    return {'contradictions': len(contradicts), 'nuanced': len(nuanced),
            'report_path': str(run.report)}


# =====================================================================
#  INPUT HELPERS  (copy an export into a run, or fetch pages by URL)
# =====================================================================
PAGE_EXTS = ('.txt', '.html', '.htm')

def load_export(run, path):
    """Copy a Screaming Frog export (folder or .zip) into the run's input dir."""
    import shutil, tempfile, zipfile
    path = Path(path)
    tmp = None
    if path.is_file() and path.suffix.lower() == '.zip':
        tmp = Path(tempfile.mkdtemp())
        with zipfile.ZipFile(path) as zf:
            for member in zf.namelist():
                # Skip absolute paths and ../ entries.
                target = (tmp / member).resolve()
                if not str(target).startswith(str(tmp.resolve())):
                    continue
                zf.extract(member, tmp)
        root = tmp
    elif path.is_dir():
        root = path
    else:
        raise RuntimeError('Expected a folder or a .zip file: ' + str(path))
    found = [p for p in root.rglob('*')
             if p.is_file() and p.suffix.lower() in PAGE_EXTS
             and not p.name.startswith('._')]
    if not found:
        raise RuntimeError('No .txt or .html files found in ' + str(path))
    for p in found:
        shutil.copyfile(p, run.input_dir / p.name)
    if tmp:
        shutil.rmtree(tmp, ignore_errors=True)
    return len(found)

USER_AGENT = 'contradictory-claims-finder (+https://github.com/ebsizemore/contradictory-claims-finder)'

def urls_from_sitemap(sitemap_url, limit=500):
    """Read page URLs from an XML sitemap (follows sitemap index files)."""
    import requests
    from xml.etree import ElementTree
    seen, out, todo = set(), [], [sitemap_url]
    while todo and len(out) < limit:
        sm = todo.pop(0)
        if sm in seen:
            continue
        seen.add(sm)
        r = requests.get(sm, headers={'User-Agent': USER_AGENT}, timeout=30)
        r.raise_for_status()
        root = ElementTree.fromstring(r.content)
        tag = root.tag.split('}')[-1]
        locs = [el.text.strip() for el in root.iter() if el.tag.endswith('loc') and el.text]
        if tag == 'sitemapindex':
            todo.extend(locs)
        else:
            out.extend(locs)
    return out[:limit]

def fetch_pages(run, urls, delay=1.0):
    """Download each URL's HTML into the run's input dir. Returns (ok, failed)."""
    import requests
    ok, failed = 0, []
    for i, url in enumerate(urls):
        url = url.strip()
        if not url or url.startswith('#'):
            continue
        try:
            r = requests.get(url, headers={'User-Agent': USER_AGENT}, timeout=30)
            r.raise_for_status()
            ctype = r.headers.get('content-type', 'text/html').lower()
            if 'html' in ctype:
                html = r.text
            elif ctype.startswith('text/'):
                import html as _h
                html = '<html><body><pre>' + _h.escape(r.text) + '</pre></body></html>'
            else:
                raise ValueError('not a web page: ' + ctype)
            # Make sure the page keeps its URL even without a canonical tag.
            if not CANONICAL_RE.search(html) and not OGURL_RE.search(html):
                html = '<link rel="canonical" href="' + url + '">\n' + html
            u = urlparse(url)
            name = re.sub(r'[^A-Za-z0-9._-]+', '_', u.netloc + u.path).strip('_') or 'page'
            (run.input_dir / ('{:04d}_'.format(i) + name[:150] + '.html')).write_text(
                html, encoding='utf-8')
            ok += 1
        except Exception as e:
            failed.append((url, str(e)[:200]))
        time.sleep(delay)
    return ok, failed
