#!/usr/bin/env python3
"""Find contradictory claims across the pages of a website.

Examples:
  python find_contradictions.py --site "Example Co" --input export.zip
  python find_contradictions.py --site "Example Co" --sitemap https://example.com/sitemap.xml --limit 100
  python find_contradictions.py --site "Example Co" --urls urls.txt

Your Anthropic API key is read from the ANTHROPIC_API_KEY environment
variable (or a .env file in this folder). It is never printed or saved.
Run the same command again to resume a run that stopped part way.
"""
import argparse
import os
import shutil
import sys
import time
from pathlib import Path


def load_dotenv(path=Path(__file__).resolve().parent / '.env'):
    """Read KEY=value lines from .env without overriding real env vars."""
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        k, v = line.split('=', 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


load_dotenv()
import ccf  # noqa: E402  (reads CCF_* settings from the environment)


def confirm(text, auto_yes):
    print(text)
    if auto_yes:
        print('--yes given: going ahead (spend cap still applies).')
        return
    ans = input("Type 'yes' to approve this spend (anything else stops): ").strip().lower()
    if ans != 'yes':
        sys.exit('Stopped. Nothing was submitted and nothing was spent.')


def wait_for(status_fn, label, poll):
    while True:
        s = status_fn()
        print(time.strftime('%H:%M:%S'), label,
              'status={processing_status} done={succeeded} errors={errored} '
              'processing={processing}'.format(**s), flush=True)
        if s['processing_status'] == 'ended':
            return
        time.sleep(poll)


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--site', required=True,
                    help='Site or brand name. Used in the prompts and as the run folder name.')
    src = ap.add_mutually_exclusive_group()
    src.add_argument('--input', help='Screaming Frog page export: a folder or a .zip of .txt/.html files.')
    src.add_argument('--urls', help='Text file with one page URL per line.')
    src.add_argument('--sitemap', help='XML sitemap URL. Pages listed in it are downloaded.')
    ap.add_argument('--limit', type=int, default=200, help='Max pages to take from a sitemap (default 200).')
    ap.add_argument('--topic', default='', help='Optional one-line topic, e.g. "payroll software".')
    ap.add_argument('--thorough', action='store_true',
                    help='Similarity threshold 0.80 instead of 0.90. Finds more, costs 5 to 7 times more in step 4.')
    ap.add_argument('--exclude', default='', help='Comma-separated URL parts to skip, e.g. "/tag/,/author/".')
    ap.add_argument('--max-spend', type=float, default=ccf.MAX_SPEND_USD,
                    help='Spend cap for the run in US dollars (default %(default)s).')
    ap.add_argument('--yes', action='store_true', help='Skip the typed approval before each paid step.')
    ap.add_argument('--poll', type=int, default=30, help='Seconds between batch status checks.')
    ap.add_argument('--runs-dir', default=str(ccf.RUNS_DIR), help='Where run folders go (default ./runs).')
    ap.add_argument('--fresh', action='store_true', help='Delete any earlier run for this site and start over.')
    ap.add_argument('--retry', action='store_true',
                    help='Re-judge only the pairs a previous run could not judge, then rebuild the report.')
    a = ap.parse_args()

    if not (os.environ.get('ANTHROPIC_API_KEY') or os.environ.get('ANTHROPIC_AUTH_TOKEN')):
        sys.exit('Set ANTHROPIC_API_KEY first (environment variable or .env file). See README.')

    ccf.RUNS_DIR = Path(a.runs_dir)
    ccf.RUNS_DIR.mkdir(parents=True, exist_ok=True)
    slug = ccf.slugify(a.site)
    run = ccf.RunDir(slug)
    if a.fresh and run.path.exists():
        shutil.rmtree(run.path)
    state = run.load()

    if not state:
        if not (a.input or a.urls or a.sitemap):
            sys.exit('New run: give --input, --urls or --sitemap.')
        run = ccf.create_run(a.site, a.topic, a.thorough, a.exclude.split(','))
        run.update(max_spend_usd=a.max_spend)
        if a.input:
            n = ccf.load_export(run, a.input)
            print('Copied', n, 'files from', a.input)
        else:
            if a.urls:
                urls = [u.strip() for u in Path(a.urls).read_text().splitlines() if u.strip()]
            else:
                urls = ccf.urls_from_sitemap(a.sitemap, limit=a.limit)
            print('Downloading', len(urls), 'pages (1 per second)...')
            ok, failed = ccf.fetch_pages(run, urls)
            print('Downloaded', ok, 'pages.', len(failed), 'failed.')
            for u, err in failed[:10]:
                print('  failed:', u, '-', err)
        state = run.load()
    else:
        print('Resuming run for', repr(state.get('site')), '- status:', state.get('status'))
        if a.max_spend != state.get('max_spend_usd'):
            run.update(max_spend_usd=a.max_spend)

    status = run.load()['status']

    if status == 'created':
        stats = ccf.ingest(run)
        run.update(status='ingested', **stats)
        print('STEP 1 DONE - {n_files} files, {n_chunks} text chunks, '
              '{boilerplate_paragraphs_learned} boilerplate paragraphs removed'.format(**stats))

    st = run.load()
    if st['status'] in ('ingested', 'extract_running'):
        if not st.get('extract_batch_id'):
            est = ccf.extract_estimate(run)
            ccf.check_budget(run, est['cost_high'])
            confirm(est['text'], a.yes)
            print('Submitted extraction batch', ccf.extract_submit(run, None))
        wait_for(lambda: ccf.extract_status(run, None), 'extract', a.poll)
        res = ccf.extract_collect(run, None)
        print('STEP 2 DONE - {claims} claims (ok={succeeded} errors={errored} '
              'unparsed={parse_failed}), cost ${cost_usd:.3f}'.format(**res))

    if run.load()['status'] == 'extracted':
        res = ccf.cluster(run)
        print('STEP 3 DONE - {claims} claims, {clusters} cross-page pairs at '
              'threshold {sim_threshold}'.format(**res))
        if res['clusters'] == 0:
            ccf._write_csv(run, [])
            run.update(status='judged', clusters_judged=0, clusters_unjudged=0)

    st = run.load()
    if st['status'] in ('clustered', 'judge_running'):
        if not st.get('judge_batch_id'):
            est = ccf.judge_estimate(run)
            ccf.check_budget(run, est['cost_high'])
            confirm(est['text'], a.yes)
            print('Submitted judging batch', ccf.judge_submit(run, None))
        wait_for(lambda: ccf.judge_status(run, None), 'judge', a.poll)
        res = ccf.judge_collect(run, None)
        print('STEP 4 DONE - {rows} judgments, {clusters_unjudged} pairs not judged, '
              'cost ${cost_usd:.3f}'.format(**res))

    st = run.load()
    if a.retry or st['status'] == 'judge_retry_running':
        if st.get('judge_retry_batch_id') or ccf.missing_clusters(run):
            if not st.get('judge_retry_batch_id'):
                est = ccf.judge_estimate_retry(run)
                ccf.check_budget(run, est['cost_high'])
                confirm(est['text'], a.yes)
                print('Submitted retry batch', ccf.judge_submit_retry(run, None))
            wait_for(lambda: ccf.judge_status(run, None, retry=True), 'retry', a.poll)
            res = ccf.judge_collect_retry(run, None)
            print('RETRY DONE - {clusters_unjudged} pairs still not judged'.format(**res))
        else:
            print('Nothing to retry. Every pair is judged.')

    if run.load()['status'] in ('judged', 'reported'):
        res = ccf.report(run)
        st = run.load()
        print('STEP 5 DONE - {} contradictions, {} nuanced'.format(
            res['contradictions'], res['nuanced']))
        print('Total API cost for this run: ${:.3f}'.format(float(st.get('spent_usd', 0))))
        print('Report:', run.report)
        print('All judgments:', run.contradictions)
        if run.contradictions_only.exists():
            print('Contradictions only:', run.contradictions_only)


if __name__ == '__main__':
    try:
        main()
    except KeyboardInterrupt:
        sys.exit('\nStopped. Run the same command again to pick up where it left off.')
