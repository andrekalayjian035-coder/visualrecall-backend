import ai_routes
import ai_store
from conftest import RED, WHITE, upload


# -- the Android app's existing endpoints must behave exactly as before -------------

def test_original_upload_list_and_image_still_work(client):
    r = upload(client)
    assert {"message", "capture_id", "media_url"} <= set(r)
    assert r["message"] == "Photo uploaded successfully"

    rows = client.get("/captures").json()
    assert len(rows) == 1
    assert set(rows[0]) == {"capture_id", "job_id", "technician_id", "media_type",
                            "media_url", "captured_at", "uploaded_at", "device_source"}
    assert rows[0]["device_source"] == "Meta Glasses"

    img = client.get(r["media_url"])
    assert img.status_code == 200 and img.content[:2] == b"\xff\xd8"


def test_clear_captures_also_clears_ai_rows(client):
    upload(client)
    upload(client, WHITE)
    r = client.delete("/captures").json()
    assert r == {"message": "Captures cleared successfully", "deleted_count": 2}
    assert ai_store._run("SELECT COUNT(*) AS n FROM capture_ai", fetch="one")["n"] == 0


# -- tagging ------------------------------------------------------------------------

def test_upload_is_tagged_with_location_and_photo_time(client):
    r = upload(client, beacon_id="beacon-lab-3", beacon_rssi="-61",
               captured_at="2026-11-26T10:00:00-08:00")
    assert r["ai_status"] == "processing"

    ai = client.get(f"/captures/{r['capture_id']}/ai").json()
    assert ai["status"] == "ready"
    assert ai["location_label"] == "Lab table 3"
    assert ai["captured_at"].startswith("2026-11-26T18:00:00")  # stored in UTC
    assert "charger" in ai["tags"]
    assert ai["objects"][1]["name"] == "charger"
    assert ai["usable"] is True


def test_bad_timestamp_rejected(client):
    r = client.post("/captures/upload",
                    files={"photo": ("x.jpg", b"x", "image/jpeg")},
                    data={"job_id": "1", "technician_id": "1", "captured_at": "yesterday"})
    assert r.status_code == 400


def test_no_api_key_means_upload_works_but_tagging_skipped(client, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    r = upload(client)
    ai = client.get(f"/captures/{r['capture_id']}/ai").json()
    assert ai["status"] == "skipped"
    assert client.post("/query", json={"question": "where is the charger"}).status_code == 503


def test_tagging_failure_is_recorded_not_raised(client, monkeypatch):
    class Broken:
        tag_model = "broken"

        def tag_image(self, *a):
            raise RuntimeError("network down")

    monkeypatch.setattr(ai_routes, "vision", Broken())
    r = upload(client)
    ai = client.get(f"/captures/{r['capture_id']}/ai").json()
    assert ai["status"] == "failed" and "network down" in ai["error"]


def test_backfill_tags_untagged_photos(client, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    a, b = upload(client), upload(client, WHITE)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    assert client.post("/captures/ai/backfill").json() == {"scheduled": 2}
    for r in (a, b):
        assert client.get(f"/captures/{r['capture_id']}/ai").json()["status"] == "ready"


# -- questions ----------------------------------------------------------------------

def test_query_finds_the_right_photo(client):
    charger = upload(client, beacon_id="beacon-lab-3")["capture_id"]
    upload(client, WHITE, beacon_id="beacon-rm-210")

    r = client.post("/query", json={"question": "Which table had the charger?"}).json()
    assert r["status"] == "answered"
    assert r["confidence"] == "high"
    assert r["candidates_considered"][0] == charger
    assert [e["capture_id"] for e in r["evidence"]] == [charger]  # made-up id dropped
    assert r["evidence"][0]["location"] == "Lab table 3"
    assert r["evidence"][0]["media_url"].startswith("/uploads/")
    assert r["used_recent_fallback"] is False


def test_like_search_backs_up_fulltext(client, monkeypatch):
    charger = upload(client, beacon_id="beacon-lab-3")["capture_id"]
    upload(client, WHITE)
    monkeypatch.setattr(ai_store, "_fulltext_search", lambda *a: [])  # simulate a stale index
    r = client.post("/query", json={"question": "Which table had the charger?"}).json()
    assert r["candidates_considered"][0] == charger
    assert r["used_recent_fallback"] is False


def test_visible_text_is_searchable(client):
    upload(client)
    board = upload(client, WHITE)["capture_id"]
    r = client.post("/query", json={"question": "When is milestone due?"}).json()
    assert r["candidates_considered"][0] == board


def test_filters_and_not_found(client):
    upload(client, beacon_id="beacon-lab-3", captured_at="2026-11-26T10:00:00-08:00")
    r = client.post("/query", json={"question": "where was the charger", "location": "Room 210"}).json()
    assert r["status"] == "not_found" and r["evidence"] == []
    r = client.post("/query", json={"question": "where was the charger", "since": "2026-11-27T00:00:00Z"}).json()
    assert r["status"] == "not_found"
    r = client.post("/query", json={"question": "where was the charger", "job_id": 2}).json()
    assert r["status"] == "not_found"


def test_missing_photo_file_is_skipped(client):
    r = upload(client)
    (ai_routes.UPLOAD_DIR / r["media_url"].split("/")[-1]).unlink()  # simulate a redeploy wipe
    q = client.post("/query", json={"question": "where was the charger"}).json()
    assert q["status"] == "not_found"


def test_grading_and_metrics(client):
    charger = upload(client)["capture_id"]
    q = client.post("/query", json={"question": "Which table had the charger?"}).json()
    g = client.post(f"/query/{q['query_id']}/grade", json={"expected_capture_id": charger}).json()
    assert g["correct"] is True

    m = client.get("/metrics").json()
    assert m["captures"]["ready"] == 1
    assert m["captures"]["median_tag_ms"] == 900
    assert m["captures"]["median_upload_to_searchable_ms"] is not None
    assert m["queries"]["retrieval_accuracy"] == 1.0
    assert m["queries"]["by_status"]["answered"] == 1
    assert len(client.get("/metrics/queries").json()) == 1


# -- optional API key -----------------------------------------------------------------

def test_api_key_when_enabled(client, monkeypatch):
    r = upload(client)  # key not set yet: open, like today
    monkeypatch.setenv("API_KEY", "s3cret")
    assert client.get("/captures").status_code == 401
    assert client.get("/captures", headers={"X-API-Key": "wrong"}).status_code == 401
    assert client.get("/captures", headers={"X-API-Key": "s3cret"}).status_code == 200
    assert client.get("/").status_code == 200              # health check stays open
    assert client.get(r["media_url"]).status_code == 200   # app's image views keep working
