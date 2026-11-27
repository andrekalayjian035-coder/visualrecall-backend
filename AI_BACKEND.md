# AI features (Claude)

Claude describes every uploaded photo and answers questions about them, citing
the photo it used as evidence. The original endpoints the Android app uses
(`POST /captures/upload`, `GET /captures`, `DELETE /captures`) work exactly as
before.

## How it works

1. **Upload** (`POST /captures/upload`): the photo is saved as before. Then
   Claude tags it in the background: caption, objects and where they are,
   search tags, any readable text, and a quality check (blur, glare, ...).
   Results go in a new `capture_ai` table; the `captures` table is unchanged.
2. **Ask** (`POST /query`): Claude turns the question into keywords, MySQL
   full-text search finds the best few photos, and Claude looks at those
   photos to answer. The answer must point at a real photo, or the status
   becomes `unclear`.

| File | What's in it |
|---|---|
| `ai_routes.py` | New endpoints, background tagging, optional API key |
| `ai_client.py` | Every Claude API call |
| `ai_prompts.py` | Instructions and JSON formats Claude follows (tune these first) |
| `ai_store.py` | New MySQL tables (created automatically) and queries |
| `tests/` | Tests using a real MySQL and a fake Claude (free, offline) |

## New endpoints

| Method | Path | What it does |
|---|---|---|
| GET | `/captures/{id}/ai` | What Claude saw in one photo, plus tagging status |
| POST | `/captures/ai/backfill` | Tag every photo that isn't tagged yet |
| POST | `/query` | `{"question": "...", "location"?, "job_id"?, "since"?, "until"?, "top_k"?}` → answer, status (`answered` / `unclear` / `not_found`), evidence photos, timings |
| POST | `/query/{id}/grade` | During testing: `{"expected_capture_id": 12}` records whether the right photo came back |
| GET | `/metrics` | Tagging time, upload-to-searchable time, failures, answer time, retrieval accuracy |
| GET | `/metrics/queries` | Every question asked, for a spreadsheet |

New **optional** upload fields (the app can start sending them any time):
`captured_at` (ISO 8601 with timezone, e.g. `2026-11-26T14:05:00-08:00`),
`beacon_id`, `beacon_rssi`. The upload response also gains `ai_status`.

## Railway setup

Variables (service → Variables):

| Variable | Needed? | Value |
|---|---|---|
| `ANTHROPIC_API_KEY` | Yes | From console.anthropic.com. Without it, uploads still work and tagging is skipped. |
| `UPLOAD_DIR` | Yes, with a Volume | `/data/uploads` |
| `BEACONS` | Optional | `{"beacon-lab-3": "Lab table 3", "beacon-rm-210": "Room 210"}` |
| `API_KEY` | Optional | Any long random string. When set, every request needs the header `X-API-Key`, so update the app first. Photos under `/uploads` stay public. |
| `TAG_MODEL`, `QUERY_MODEL`, `ANSWER_MODEL` | Optional | Defaults: `claude-haiku-5-5`, `claude-haiku-5-5`, `claude-sonnet-5-5` |

**Volume:** right-click the backend service → Attach Volume → mount path
`/data`. Without it, every redeploy deletes the uploaded photos.

After the first deploy with a key set, call `POST /captures/ai/backfill` once
to tag photos uploaded earlier.

## Running the tests

They delete all rows, so use a throwaway database:

```bash
pip install -r requirements.txt pytest httpx
export MYSQLHOST=127.0.0.1 MYSQLPORT=3306 MYSQLUSER=... MYSQLPASSWORD=... MYSQLDATABASE=vr_test
pytest -q
```
