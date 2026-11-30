"""Claude-powered features, added next to the original endpoints.

New endpoints
  GET  /captures/{capture_id}/ai     what Claude saw in a photo (caption, objects, tags, text)
  POST /captures/ai/backfill         tag every photo that isn't tagged yet
  POST /query                        ask a question, get an answer + evidence photos
  POST /query/{query_id}/grade       (testing) record which photo was the right one
  GET  /metrics                      numbers for the report
  GET  /metrics/queries              raw question log

Environment variables (set in Railway -> Variables)
  ANTHROPIC_API_KEY   required for AI; without it uploads still work, tagging is skipped
  API_KEY             optional; when set, every request must send header X-API-Key
  UPLOAD_DIR          where photos are saved (point at a Railway Volume, e.g. /data/uploads)
  BEACONS             optional JSON map of beacon IDs to place names
                      e.g. {"beacon-lab-3": "Lab table 3"}
  TAG_MODEL / QUERY_MODEL / ANSWER_MODEL / MAX_IMAGE_EDGE / TOP_K   optional tuning
"""
import json
import logging
import os
import secrets
import statistics
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path

from fastapi import APIRouter, BackgroundTasks, FastAPI, HTTPException, Request, Security
from fastapi.security import APIKeyHeader
from pydantic import BaseModel, Field

import ai_store
from ai_client import Candidate, ClaudeVision, prepare_image

log = logging.getLogger("visualrecall.ai")

UPLOAD_DIR = Path(os.getenv("UPLOAD_DIR", "uploads"))
DEFAULT_TOP_K = int(os.getenv("TOP_K", "4"))
BEACONS: dict[str, str] = json.loads(os.getenv("BEACONS") or "{}")

vision = ClaudeVision()  # tests replace this with a fake
router = APIRouter()


# -- startup & security ---------------------------------------------------------

@asynccontextmanager
async def lifespan(app: FastAPI):
    try:
        ai_store.ensure_tables()
    except Exception as e:  # keep the original API usable even if this fails
        log.error("Could not create AI tables: %s", e)
    yield


_api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False)


def require_api_key(request: Request, key: str | None = Security(_api_key_header)):
    """Off unless the API_KEY variable is set. Photos under /uploads stay public
    (their names are random) so the app's image views keep working."""
    expected = os.getenv("API_KEY")
    if not expected or request.url.path == "/":
        return
    if not key or not secrets.compare_digest(key, expected):
        raise HTTPException(status_code=401, detail="Missing or wrong X-API-Key header")


# -- helpers --------------------------------------------------------------------

def parse_time(value: str | None) -> datetime | None:
    """ISO 8601 -> naive UTC datetime (how MySQL stores captured_at)."""
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise HTTPException(400, f"Bad timestamp {value!r}. Use ISO 8601, e.g. 2026-11-26T14:05:00-08:00")
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def file_for(media_url: str) -> Path:
    return UPLOAD_DIR / Path(media_url).name


def iso(dt) -> str | None:
    return dt.isoformat() if isinstance(dt, datetime) else dt


def median(values):
    values = [float(v) for v in values if v is not None]
    return round(statistics.median(values)) if values else None


# -- tagging (Job 1) ------------------------------------------------------------

def tag_capture(capture_id: int, media_url: str, captured_at) -> None:
    """Runs in the background after an upload. Never raises."""
    try:
        if not os.getenv("ANTHROPIC_API_KEY"):
            ai_store.mark(capture_id, "skipped", "ANTHROPIC_API_KEY is not set")
            return
        path = file_for(media_url)
        if not path.exists():
            ai_store.mark(capture_id, "failed", "Photo file is missing (wiped by a redeploy?)")
            return
        row = ai_store.get(capture_id) or {}
        jpeg = prepare_image(path.read_bytes())
        when = iso(row.get("captured_at") or captured_at) or "unknown"
        tags, latency = vision.tag_image(jpeg, when, row.get("location_label"))
        ai_store.save_tags(capture_id, tags, vision.tag_model, latency)
    except Exception as e:
        log.exception("Tagging failed for capture %s", capture_id)
        try:
            ai_store.mark(capture_id, "failed", f"{type(e).__name__}: {e}"[:2000])
        except Exception:
            pass


def schedule_tagging(background: BackgroundTasks, capture_id: int, media_url: str,
                     captured_at, beacon_id: str | None, beacon_rssi: int | None) -> str:
    """Called by the upload endpoint after the capture row is saved.
    Returns the AI status to include in the upload response. Never raises."""
    try:
        label = BEACONS.get(beacon_id) if beacon_id else None
        ai_store.start(capture_id, beacon_id, beacon_rssi, label)
        background.add_task(tag_capture, capture_id, media_url, captured_at)
        return "processing"
    except Exception:
        log.exception("Could not schedule tagging for capture %s", capture_id)
        return "not_scheduled"


# -- routes ---------------------------------------------------------------------

@router.get("/captures/{capture_id}/ai")
def get_capture_ai(capture_id: int):
    row = ai_store.get(capture_id)
    if not row:
        raise HTTPException(404, "No such capture")
    return row


@router.post("/captures/ai/backfill", status_code=202)
def backfill(background: BackgroundTasks):
    """Tag every photo that has no AI tags yet (e.g. ones uploaded before this feature)."""
    rows = ai_store.untagged_captures()
    for r in rows:
        ai_store.start(r["capture_id"], r["beacon_id"], r["beacon_rssi"], r["location_label"])
        background.add_task(tag_capture, r["capture_id"], r["media_url"], r["captured_at"])
    return {"scheduled": len(rows)}


class QueryRequest(BaseModel):
    question: str = Field(min_length=1, max_length=500)
    location: str | None = Field(None, description="limit to one place name from BEACONS")
    job_id: int | None = None
    since: str | None = Field(None, description="ISO time, e.g. 2026-11-26T09:00:00-08:00")
    until: str | None = None
    top_k: int | None = Field(None, ge=1, le=8)


@router.post("/query")
def query(req: QueryRequest):
    t0 = time.perf_counter()
    top_k = req.top_k or DEFAULT_TOP_K
    since, until = parse_time(req.since), parse_time(req.until)
    if not os.getenv("ANTHROPIC_API_KEY"):
        raise HTTPException(503, "ANTHROPIC_API_KEY is not set on the server")

    # 1. question -> keywords (Job 2)
    terms, terms_ms = vision.search_terms(req.question)
    keywords = terms["keywords"] + ([terms["place_hint"]] if terms["place_hint"] else [])

    # 2. keyword search; if nothing matches, look at the most recent photos instead
    s0 = time.perf_counter()
    hits = ai_store.search(keywords, req.location, req.job_id, since, until, top_k)
    used_fallback = not hits
    if used_fallback:
        hits = ai_store.recent_ready(req.location, req.job_id, since, until, top_k)
    search_ms = int((time.perf_counter() - s0) * 1000)

    # 3. Claude looks at the candidate photos themselves (Job 3)
    candidates, by_id = [], {}
    for h in hits:
        path = file_for(h["media_url"])
        if path.exists():  # skip rows whose photo file was lost
            candidates.append(Candidate(h["capture_id"], prepare_image(path.read_bytes()),
                                        iso(h["captured_at"]), h["location_label"]))
            by_id[h["capture_id"]] = h
    if not candidates:
        result, answer_ms = {
            "status": "not_found",
            "answer": "No saved photos match that question, time or place yet.",
            "confidence": "high",
            "evidence": [],
        }, 0
    else:
        result, answer_ms = vision.answer(req.question, candidates)

    # 4. only trust evidence that points at a photo Claude was actually shown
    status = result["status"].lower()
    evidence = [e for e in result["evidence"] if int(e["capture_id"]) in by_id]
    if status == "answered" and not evidence:
        status = "unclear"
    confidence = result["confidence"].lower()
    total_ms = int((time.perf_counter() - t0) * 1000)

    query_id = ai_store.log_query({
        "question": req.question,
        "keywords_json": json.dumps(keywords),
        "candidate_ids": json.dumps(list(by_id)),
        "status": status,
        "answer": result["answer"],
        "confidence": confidence,
        "evidence_ids": json.dumps([int(e["capture_id"]) for e in evidence]),
        "terms_ms": terms_ms,
        "search_ms": search_ms,
        "answer_ms": answer_ms,
        "total_ms": total_ms,
    })

    return {
        "query_id": query_id,
        "status": status,
        "answer": result["answer"],
        "confidence": confidence,
        "evidence": [
            {
                "capture_id": int(e["capture_id"]),
                "reason": e["reason"],
                "media_url": by_id[int(e["capture_id"])]["media_url"],
                "captured_at": iso(by_id[int(e["capture_id"])]["captured_at"]),
                "location": by_id[int(e["capture_id"])]["location_label"],
            }
            for e in evidence
        ],
        "candidates_considered": list(by_id),
        "keywords": keywords,
        "used_recent_fallback": used_fallback,
        "timings_ms": {"terms": terms_ms, "search": search_ms, "answer": answer_ms, "total": total_ms},
    }


class GradeRequest(BaseModel):
    expected_capture_id: int


@router.post("/query/{query_id}/grade")
def grade(query_id: int, req: GradeRequest):
    """During testing, record which photo SHOULD have been returned."""
    out = ai_store.grade(query_id, req.expected_capture_id)
    if not out:
        raise HTTPException(404, "No such query")
    return out


@router.get("/metrics")
def metrics():
    caps = ai_store.capture_stats()
    ready = [c for c in caps if c["status"] == "ready"]
    qlog = ai_store.query_log()
    graded = [q for q in qlog if q["correct"] is not None]
    return {
        "captures": {
            "total": len(caps),
            "ready": len(ready),
            "processing": sum(c["status"] == "processing" for c in caps),
            "failed": sum(c["status"] == "failed" for c in caps),
            "skipped": sum(c["status"] == "skipped" for c in caps),
            "unusable_quality": sum(c["usable"] == 0 for c in ready),
            "median_tag_ms": median(c["tag_latency_ms"] for c in ready),
            "median_upload_to_searchable_ms": median(c["to_searchable_ms"] for c in ready),
        },
        "queries": {
            "total": len(qlog),
            "by_status": {s: sum(q["status"] == s for q in qlog) for s in ("answered", "unclear", "not_found")},
            "median_total_ms": median(q["total_ms"] for q in qlog),
            "median_answer_ms": median(q["answer_ms"] for q in qlog),
            "graded": len(graded),
            "retrieval_accuracy": round(sum(q["correct"] for q in graded) / len(graded), 3) if graded else None,
        },
    }


@router.get("/metrics/queries")
def metrics_queries():
    """Raw question log, for exporting to a spreadsheet."""
    return ai_store.query_log()
