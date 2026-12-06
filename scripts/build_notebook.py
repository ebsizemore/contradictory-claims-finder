#!/usr/bin/env python3
"""Rebuild contradictory_claims_finder.ipynb from ccf.py.

The notebook embeds a full copy of ccf.py so it runs in Colab with nothing
else to download. Edit ccf.py, then run:  python scripts/build_notebook.py
"""
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENGINE = (ROOT / 'ccf.py').read_text()
REPO = 'ebsizemore/contradictory-claims-finder'
NB_NAME = 'contradictory_claims_finder.ipynb'

cells = []


def md(text):
    cells.append({'cell_type': 'markdown', 'metadata': {}, 'source': text.strip('\n')})


def code(text, form=False):
    meta = {'cellView': 'form'} if form else {}
    cells.append({'cell_type': 'code', 'metadata': meta, 'execution_count': None,
                  'outputs': [], 'source': text.strip('\n')})


md(f"""
# Contradictory Claims Finder

[![Open In Colab](https://colab.research.google.com/assets/colab-badge.svg)](https://colab.research.google.com/github/{REPO}/blob/main/{NB_NAME})

Finds factual claims that contradict each other across the pages of one website: a price that is $25 on one page and $30 on another, a refund window of 24 hours here and 48 hours there. AI search tools read all of your pages, so mismatches like these can end up in their answers.

Background: [Fixing Contradictory Claims on Your Website for AIO (free tool)](https://www.linkedin.com/pulse/fixing-contradictory-claims-your-website-aio-free-tool-sizemore-jmane) by Everett Sizemore. Code and docs: [github.com/{REPO}](https://github.com/{REPO}).

### What you need
1. **An Anthropic API key** with credit on it. You pay Anthropic directly. Get one at [console.anthropic.com](https://console.anthropic.com/settings/keys).
2. **The pages to check**, in one of three forms:
   - a `.zip` of a Screaming Frog text export (crawl with HTML storage on, then Bulk Export > Web > All Page Text, put the files in their own folder and zip it), or
   - an XML sitemap URL, or
   - a list of page URLs.

### How to add your API key (pick one)
- **Best:** click the key icon in Colab's left sidebar (Secrets), add a secret named `ANTHROPIC_API_KEY`, paste your key as the value and turn on notebook access. It stays in your Colab account and is never written into the notebook.
- Or leave Secrets empty: a hidden box will ask for the key when you run Setup 2. It is kept only in memory for this session.

### Cost
| Step | What it does | Cost |
|---|---|---|
| 1 Ingest | Reads the pages and splits them into sections | Free |
| 2 Extract | Claude Haiku pulls out each factual claim (Batch API) | Paid, usually a few cents per 100 pages |
| 3 Pair | A small local model pairs similar claims from different pages | Free |
| 4 Judge | Claude Sonnet decides whether each pair agrees or contradicts (Batch API) | Paid, the larger cost |
| 5 Report | Writes `report.md` and CSV files and downloads them | Free |

Before each paid step the notebook prints an estimate and waits for you to type `yes`. **`MAX_SPEND_USD`** (default $5) is a hard cap per run: a step that could push the run past it is not submitted. A test on the 5-page sample site in the repo cost about 1 cent; the estimate shown before each paid step tells you what your own site will cost. You can also set a monthly limit for your key in the Anthropic Console.

### How to run it
Use **Runtime > Run all**, or run the cells one at a time. Watch for three things that need you: the API key box (if you did not use Secrets), the file picker (if you upload a zip), and the `yes` prompts before the paid steps.

The paid steps use Anthropic's Batch API, which is half price but can take a few minutes (sometimes longer for big sites). The cell prints a status line every minute and finishes on its own. Keep the tab open: if Colab disconnects, the batch keeps running at Anthropic but this notebook loses track of it, and you would need to start again.
""")

md("""
## Setup 1: install packages
Takes a minute or two the first time.
""")
code("""
%pip install -q "anthropic>=0.80" "sentence-transformers>=3.0" "beautifulsoup4>=4.12" "requests>=2.31" numpy
print('Packages installed.')
""")

md("""
## Setup 2: settings and API key
Fill in the form, then run the cell.

- **SITE_NAME**: the site or brand name. It goes into the prompts and names the run folder.
- **TOPIC**: optional, one line about what the site covers, e.g. `payroll software`. Helps the claim extraction.
- **THOROUGH_MODE**: off = pairs claims at 0.90 similarity (fewer pairs, cheaper). On = 0.80 (finds more, about 5 to 7 times the Step 4 cost).
- **EXCLUDE_SUBSTRINGS**: optional, comma-separated parts of URLs to skip, e.g. `/tag/, /author/`.
- **MAX_SPEND_USD**: the most this run may spend in total.
- **START_FRESH**: tick to delete an earlier run with the same SITE_NAME in this session and start over.
""")
code("""
#@title Settings { display-mode: "form" }
SITE_NAME = "Example Co"  #@param {type:"string"}
TOPIC = ""  #@param {type:"string"}
THOROUGH_MODE = False  #@param {type:"boolean"}
EXCLUDE_SUBSTRINGS = ""  #@param {type:"string"}
MAX_SPEND_USD = 5.0  #@param {type:"number"}
START_FRESH = False  #@param {type:"boolean"}

import os, getpass

API_KEY = None
try:
    from google.colab import userdata
    API_KEY = userdata.get('ANTHROPIC_API_KEY')
except Exception:
    pass
if not API_KEY:
    API_KEY = os.environ.get('ANTHROPIC_API_KEY')
if not API_KEY:
    print('>>> Paste your Anthropic API key in the hidden box below and press Enter <<<')
    API_KEY = getpass.getpass('Anthropic API key (hidden, not saved): ').strip()
assert API_KEY, 'An Anthropic API key is required.'
print('API key loaded (not shown). Site:', SITE_NAME)
""", form=True)

md("""
## Setup 3: the engine
Defines the five steps. No edits needed; just run it. (This is a copy of `ccf.py` from the GitHub repo.)
""")
code(ENGINE + """

# Notebook settings
try:
    import google.colab  # noqa: F401
    RUNS_DIR = Path('/content/ccf-runs')
except ImportError:
    RUNS_DIR = Path('runs')
RUNS_DIR.mkdir(parents=True, exist_ok=True)
print('Engine ready. Runs are saved in', RUNS_DIR)
""")

md("""
## Setup 4: choose the pages
Fill in **one** of the two URL fields, or leave both empty to upload a Screaming Frog `.zip` (a file picker opens).

- **SITEMAP_URL**: e.g. `https://www.example.com/sitemap.xml`. Sitemap index files are followed. **PAGE_LIMIT** caps how many pages are downloaded.
- **PAGE_URLS**: page URLs separated by spaces or commas.

Pages are downloaded one per second. If a site blocks the download, use a Screaming Frog export instead. If this SITE_NAME already has a run in this session and START_FRESH is off, the earlier run is reused and nothing is downloaded.
""")
code("""
#@title Pages { display-mode: "form" }
SITEMAP_URL = ""  #@param {type:"string"}
PAGE_URLS = ""  #@param {type:"string"}
PAGE_LIMIT = 200  #@param {type:"integer"}
LOCAL_INPUT_PATH = ""  #@param {type:"string"}
# LOCAL_INPUT_PATH is only for running outside Colab: a folder or .zip on your computer.

import shutil

slug = slugify(SITE_NAME)
existing = RunDir(slug).load()
if existing and not START_FRESH:
    run = RunDir(slug)
    print('Reusing the earlier run for', repr(SITE_NAME), '- status:', existing.get('status'))
else:
    if existing:
        shutil.rmtree(RunDir(slug).path, ignore_errors=True)
        print('START_FRESH: deleted the earlier run for', repr(SITE_NAME))
    run = create_run(SITE_NAME, TOPIC, THOROUGH_MODE, EXCLUDE_SUBSTRINGS.split(','))
    run.update(max_spend_usd=float(MAX_SPEND_USD))
    urls = []
    if SITEMAP_URL.strip():
        urls = urls_from_sitemap(SITEMAP_URL.strip(), limit=int(PAGE_LIMIT))
        print('Found', len(urls), 'pages in the sitemap.')
    elif PAGE_URLS.strip():
        urls = [u for u in re.split(r'[\\s,]+', PAGE_URLS) if u.startswith('http')]
    if urls:
        print('Downloading', len(urls), 'pages...')
        ok, failed = fetch_pages(run, urls)
        print('Downloaded', ok, 'pages.', len(failed), 'failed.')
        for u, err in failed[:10]:
            print('  failed:', u, '-', err)
    elif LOCAL_INPUT_PATH.strip():
        print('Copied', load_export(run, LOCAL_INPUT_PATH.strip()), 'files.')
    else:
        from google.colab import files
        print('Choose the .zip of your export folder...')
        up = files.upload()
        if not up:
            raise RuntimeError('No file chosen. Run this cell again and pick a .zip.')
        zname = next(iter(up))
        zpath = Path('/content') / Path(zname).name
        zpath.write_bytes(up[zname])
        print('Copied', load_export(run, zpath), 'files from', zname)
print('Run folder:', run.path)
""", form=True)

md("""
## Step 1: ingest (free)
Check the numbers. If `Files` is far from what you expected, fix Setup 4 before spending anything.
""")
code("""
stats = ingest(run)
run.update(status='ingested', **stats)
print('STEP 1 COMPLETE')
print('  Files:               {:,}'.format(stats['n_files']))
print('  Files with content:  {:,}'.format(stats['n_files_with_content']))
print('  Text chunks:         {:,}'.format(stats['n_chunks']))
print('  Boilerplate removed: {:,} paragraphs'.format(stats['boilerplate_paragraphs_learned']))
print('\\n  Sample chunks:')
for s in stats['samples']:
    print('   - [' + (s['section'] or '(none)') + '] ' + s['url'])
    print('     ' + s['text'][:200])
""")

md("""
---
## Step 2: extract claims (paid)
Prints the estimate, then **waits for you to type `yes`**. Nothing is billed until you do. If a batch was already submitted (for example you ran the cell twice), it picks that batch up again without a new charge.
""")
code("""
POLL_SECONDS = 60

def wait_for(status_fn, label):
    print('Waiting for Anthropic to finish the batch. A status line prints every',
          POLL_SECONDS, 'seconds.')
    while True:
        s = status_fn()
        print(time.strftime('%H:%M:%S'), label,
              'status={processing_status} done={succeeded} errors={errored} '
              'processing={processing}'.format(**s), flush=True)
        if s['processing_status'] == 'ended':
            return
        time.sleep(POLL_SECONDS)

def approve(est):
    print(est['text'])
    check_budget(run, est['cost_high'])
    print('\\nThis spends money on YOUR Anthropic account (cap for this run: ${:.2f}).'.format(
        float(run.load().get('max_spend_usd', MAX_SPEND_USD))))
    if input("Type 'yes' to go ahead (anything else stops): ").strip().lower() != 'yes':
        raise RuntimeError('Stopped. Nothing was submitted and nothing was spent.')

st = run.load()
if not st.get('extract_batch_id'):
    approve(extract_estimate(run))
    print('Submitted batch', extract_submit(run, API_KEY))
else:
    print('Picking up batch', st['extract_batch_id'], '(no new charge)')
wait_for(lambda: extract_status(run, API_KEY), 'extract')
res = extract_collect(run, API_KEY)
print('\\nSTEP 2 COMPLETE - {claims:,} claims (ok={succeeded:,} errors={errored:,} '
      'unparsed={parse_failed:,}), cost ${cost_usd:.3f}'.format(**res))
""")

md("""
## Step 3: pair similar claims (free)
Embeds every claim with a small local model (downloads about 90 MB the first time) and keeps pairs of similar claims that come from different pages. Each pair is judged on its own; similar claims are not merged into bigger groups, because at site scale that turns into one giant useless group.
""")
code("""
res = cluster(run)
print('STEP 3 COMPLETE - {claims:,} claims, {clusters:,} cross-page pairs at '
      'threshold {sim_threshold}'.format(**res))
if res['clusters'] == 0:
    _write_csv(run, [])
    run.update(status='judged', clusters_judged=0, clusters_unjudged=0)
    print('No pairs to judge. Try THOROUGH_MODE for more pairs. Skip to Step 5.')
""")

md("""
---
## Step 4: judge each pair (paid)
Same as Step 2: an estimate, then a typed `yes`. This is usually the bigger cost.
""")
code("""
st = run.load()
if st.get('status') == 'judged':
    print('Already judged.')
else:
    if not st.get('judge_batch_id'):
        approve(judge_estimate(run))
        print('Submitted batch', judge_submit(run, API_KEY))
    else:
        print('Picking up batch', st['judge_batch_id'], '(no new charge)')
    wait_for(lambda: judge_status(run, API_KEY), 'judge')
    res = judge_collect(run, API_KEY)
    print('\\nSTEP 4 COMPLETE - {rows:,} judgments, {clusters_unjudged:,} pairs not judged, '
          'cost ${cost_usd:.3f}'.format(**res))
    if res['clusters_unjudged']:
        print('Some pairs were not judged (often a sign the account ran out of credit). '
              'Use the retry section at the bottom.')
""")

md("""
## Step 5: report (free)
Writes `report.md`, `contradictions.csv` (every judgment) and `contradictions_only.csv`, shows the report below and downloads the files.
""")
code("""
from IPython.display import Markdown, display

res = report(run)
st = run.load()
print('STEP 5 COMPLETE - {contradictions:,} contradictions, {nuanced:,} nuanced'.format(**res))
print('Total API cost for this run: ${:.3f}'.format(float(st.get('spent_usd', 0))))
try:
    from google.colab import files
    files.download(str(run.report))
    files.download(str(run.contradictions))
    if run.contradictions_only.exists():
        files.download(str(run.contradictions_only))
except ImportError:
    print('Files are in', run.path)
display(Markdown(run.report.read_text(encoding='utf-8')))
""")

md("""
---
## Retry pairs that were not judged (optional)
Only needed if Step 4 said some pairs were not judged. Add credit to your Anthropic account first, run this cell, then run Step 5 again.
""")
code("""
st = run.load()
if not st.get('judge_retry_batch_id') and not missing_clusters(run):
    print('Nothing to retry. Every pair is judged.')
else:
    if not st.get('judge_retry_batch_id'):
        approve(judge_estimate_retry(run))
        print('Submitted batch', judge_submit_retry(run, API_KEY))
    wait_for(lambda: judge_status(run, API_KEY, retry=True), 'retry')
    res = judge_collect_retry(run, API_KEY)
    print('RETRY COMPLETE - {clusters_unjudged:,} pairs still not judged. '
          'Now run Step 5 again.'.format(**res))
""")

nb = {
    'nbformat': 4, 'nbformat_minor': 0,
    'metadata': {'colab': {'provenance': [], 'toc_visible': True},
                 'kernelspec': {'display_name': 'Python 3', 'name': 'python3'},
                 'language_info': {'name': 'python'}},
    'cells': cells,
}
for c in nb['cells']:
    lines = c['source'].split('\n')
    c['source'] = [l + '\n' for l in lines[:-1]] + [lines[-1]]
(ROOT / NB_NAME).write_text(json.dumps(nb, indent=1, ensure_ascii=False) + '\n')
print('Wrote', NB_NAME, 'with', len(cells), 'cells')
