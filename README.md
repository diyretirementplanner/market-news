# Market archive
Free, automated weekly market digest with monthly and annual summary pages.

## Setup
1. Create a **public** GitHub repo and push these files.
2. Settings → Pages → Deploy from branch → `main` / `/docs`.
3. Settings → Actions → General → Workflow permissions → Read and write.
4. (Optional AI summaries) Settings → Secrets → Actions → add `GEMINI_API_KEY` (free key from Google AI Studio).
   Optionally add a repository variable `GEMINI_MODEL` if the default in config.json is retired.
5. Actions → "Update market archive" → Run workflow (tick "Take a weekly snapshot now") to test.

## How it works
- Daily: pulls RSS headlines into `data/pool/YYYY-MM.jsonl` (feeds only keep recent items, hence daily).
- Saturday: picks the week's top headlines, pulls market closes from FRED, optionally asks Gemini for a recap, and saves `data/weeks/<friday>.json`.
- Every run rebuilds `docs/`: latest page, weekly pages, monthly and yearly summaries, archive index.
- Backfill markets for a past week: `python tools/run.py snapshot 2026-12-11` (headlines can't be backfilled from RSS).

Edit `config.json` to change feeds, keyword scoring, markets, or headline count. Feeds that fail are skipped.
