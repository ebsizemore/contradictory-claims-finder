# Contradictory Claims Finder

[![Open In Colab](https://colab.research.google.com/assets/colab-badge.svg)](https://colab.research.google.com/github/ebsizemore/contradictory-claims-finder/blob/main/contradictory_claims_finder.ipynb)

Finds factual claims that contradict each other across the pages of one website. One page says a standard bike rents for $25 a day and another says $30. The FAQ gives a 24-hour cancellation window and the booking page says 48 hours. People rarely spot these, but AI search tools read every page, so a mismatch can end up in their answers about you.

The method is explained in the article [Fixing Contradictory Claims on Your Website for AIO (free tool)](https://www.linkedin.com/pulse/fixing-contradictory-claims-your-website-aio-free-tool-sizemore-jmane) by Everett Sizemore.

## What you need to provide

| What | Required? | Where it goes |
|---|---|---|
| **An Anthropic API key** with credit on it | Yes | Colab: Secrets (key icon in the left sidebar), named `ANTHROPIC_API_KEY`. Command line: the `ANTHROPIC_API_KEY` environment variable or a `.env` file (copy [`.env.example`](.env.example)). Get a key at [console.anthropic.com](https://console.anthropic.com/settings/keys). |
| **The pages to check** | Yes | One of: a Screaming Frog text export (folder or `.zip`), an XML sitemap URL, or a list of page URLs |
| **A spend cap** | No, but check the default | `MAX_SPEND_USD` in the notebook form, or `--max-spend` on the command line. Default: $5 per run |
| **Site name and topic** | Site name yes, topic optional | Used in the prompts and to name the run folder |

Nothing else is needed: no server, no database, no other accounts. Your key is never printed or saved by this tool. You pay Anthropic directly for what you use.

## What it costs

Two of the five steps call Claude through Anthropic's [Batch API](https://docs.anthropic.com/en/docs/build-with-claude/batch-processing), which costs half the normal price but can take a few minutes to finish (sometimes longer on big sites).

| Step | What it does | Cost |
|---|---|---|
| 1 Ingest | Reads the pages, strips navigation and repeated boilerplate, splits pages into sections | Free |
| 2 Extract | Claude Haiku 5.5 pulls out each checkable claim: prices, timelines, eligibility rules, steps, statistics | Paid, small |
| 3 Pair | A local embedding model (all-MiniLM-L6-v2) pairs similar claims that come from different pages | Free |
| 4 Judge | Claude Sonnet 5.5 labels each pair: contradict, nuanced, agree or unrelated | Paid, the larger part |
| 5 Report | Writes `report.md`, `contradictions.csv` and `contradictions_only.csv` | Free |

Before each paid step the tool prints an estimate and waits for you to type `yes`. If the estimate would take the run past your spend cap, the step is not submitted at all. The report ends with the actual cost of the run, worked out from the token counts Anthropic returns.

For scale: the 5-page sample site in [`examples/sample-site`](examples/sample-site) cost about 1 cent, and 7 pages of a public software project's documentation (144 sections, 470 claims) cost about 6 cents. You can also set a monthly limit for your key in the Anthropic Console.

## Option 1: Google Colab (easiest)

1. Click **Open in Colab** above, then **File > Save a copy in Drive** so you have your own copy.
2. Add your API key: click the key icon in the left sidebar, add a secret named `ANTHROPIC_API_KEY`, paste the key and turn on notebook access. (If you skip this, the notebook asks for the key in a hidden box. It is kept in memory for that session only.)
3. Fill in the **Settings** form (site name, optional topic, spend cap).
4. In the **Pages** form, enter a sitemap URL or a few page URLs, or leave both blank to upload a Screaming Frog `.zip`.
5. **Runtime > Run all.** Type `yes` at the two cost prompts. The report shows at the bottom and the files download to your computer.

Keep the tab open while the batches run. If Colab disconnects, the batch still finishes at Anthropic, but the notebook loses track of it and you would need to start again.

**Getting a Screaming Frog export:** crawl the site with HTML storage turned on, then use Bulk Export > Web > All Page Text. Put the files in their own folder and zip it.

## Option 2: command line

Needs Python 3.10 or later.

```
git clone https://github.com/ebsizemore/contradictory-claims-finder.git
cd contradictory-claims-finder
python -m venv .venv
source .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env           # then open .env and paste your key
```

Try it on the sample site first:

```
python find_contradictions.py --site "Example Bike Rentals" --input examples/sample-site
```

Then on your own pages:

```
python find_contradictions.py --site "Example Co" --sitemap https://www.example.com/sitemap.xml --limit 200
python find_contradictions.py --site "Example Co" --urls my-urls.txt
python find_contradictions.py --site "Example Co" --input screaming-frog-export.zip
```

Results go to `runs/<site-name>/`. If a run stops part way (you close the terminal, the batch takes a long time), run the same command again and it picks up where it left off without paying twice.

| Option | What it does |
|---|---|
| `--topic "payroll software"` | One line about the site's subject. Helps extraction. |
| `--thorough` | Pairs claims at 0.80 similarity instead of 0.90. Finds more contradictions, but Step 4 costs roughly 5 to 7 times as much. |
| `--exclude "/tag/,/author/"` | Skips URLs that contain any of these. |
| `--max-spend 2` | Spend cap for the run, in US dollars. |
| `--yes` | Skips the typed `yes` before paid steps. The spend cap still applies. |
| `--retry` | Re-judges only pairs that failed (for example when the account ran out of credit), then rebuilds the report. |
| `--fresh` | Deletes the earlier run for this site name and starts over. |

Advanced settings are environment variables (put them in `.env`): `CCF_EXTRACT_MODEL`, `CCF_JUDGE_MODEL`, `CCF_JUDGE_EFFORT` (low, medium or high), `CCF_MAX_SPEND_USD`, `CCF_RUNS_DIR`. If you change models, update the prices near the top of Step 2 and Step 4 in `ccf.py` so the estimates stay right.

## Reading the report

- **contradict**: a reader cannot believe both pages. Fix one of them.
- **nuanced**: both could be true, but the wording is inconsistent or one page looks out of date. Worth an editing pass.
- **agree** and **unrelated**: no action needed. They are in `contradictions.csv` so you can check the tool's work.

Each finding lists both URLs, the exact text from each page and a one or two sentence explanation. `contradictions_only.csv` is the list to hand to whoever edits the site.

## Limits

- The default 0.90 similarity threshold favours precision. It can miss contradictions that are worded very differently on the two pages. Use `--thorough` or `THOROUGH_MODE` to catch more.
- A paragraph that appears word for word on many pages is treated as boilerplate and skipped.
- Pages are read as text. Content that only appears after JavaScript runs is missed unless your Screaming Frog crawl used JavaScript rendering.
- Sitemap and URL downloads go one page per second with the user agent `contradictory-claims-finder`. Some sites block that; use a Screaming Frog export for those.
- Your page text is sent to Anthropic's API to be analysed. See Anthropic's [commercial terms and privacy policy](https://www.anthropic.com/legal).

## Files

| File | What it is |
|---|---|
| `contradictory_claims_finder.ipynb` | The Colab notebook. It embeds a copy of `ccf.py`, so it needs nothing else. |
| `ccf.py` | The engine: all five steps. |
| `find_contradictions.py` | The command line tool. |
| `scripts/build_notebook.py` | Rebuilds the notebook after you change `ccf.py`. |
| `examples/sample-site/` | Five made-up pages for a made-up bike rental shop, with a few contradictions planted in them. |

## License

MIT. See [LICENSE](LICENSE). If you build on this, a link back to this repository or the article is appreciated.
