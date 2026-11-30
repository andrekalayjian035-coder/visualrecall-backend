"""Test setup. Tests run against a real MySQL/MariaDB database and a FAKE Claude,
so they cost nothing and need no API key.

Point them at a throwaway database (they delete all rows!):
    export MYSQLHOST=127.0.0.1 MYSQLPORT=3306 MYSQLUSER=... MYSQLPASSWORD=... MYSQLDATABASE=vr_test
    pytest -q
"""
import io
import os
import sys
import tempfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

os.environ.setdefault("UPLOAD_DIR", tempfile.mkdtemp(prefix="vr-uploads-"))
os.environ["BEACONS"] = '{"beacon-lab-3": "Lab table 3", "beacon-rm-210": "Room 210"}'
for var in ("MYSQLHOST", "MYSQLPORT", "MYSQLUSER", "MYSQLPASSWORD", "MYSQLDATABASE"):
    if var not in os.environ:
        pytest.exit(f"Set {var} (and the other MYSQL* variables) to a test database first", returncode=2)

from fastapi.testclient import TestClient  # noqa: E402
from PIL import Image  # noqa: E402

import ai_routes  # noqa: E402
import ai_store  # noqa: E402
import main  # noqa: E402

CAPTURES_TABLE = """
CREATE TABLE IF NOT EXISTS captures (
  capture_id BIGINT AUTO_INCREMENT PRIMARY KEY,
  job_id INT NOT NULL,
  technician_id INT NOT NULL,
  media_type VARCHAR(20) NOT NULL,
  media_url VARCHAR(500) NOT NULL,
  captured_at DATETIME(3),
  uploaded_at DATETIME(3) DEFAULT CURRENT_TIMESTAMP(3),
  device_source VARCHAR(50)
)"""


class FakeVision:
    """Stands in for Claude. Red photos are 'a charger on a lab bench';
    everything else is 'a whiteboard with a deadline'."""
    tag_model = "fake-tagger"

    def tag_image(self, jpeg, captured_at, location_label):
        r, g, b = Image.open(io.BytesIO(jpeg)).convert("RGB").getpixel((5, 5))
        if r > 200 and g < 80:
            return {
                "caption": "A lab bench with a laptop and a white USB-C charger next to it.",
                "scene_type": "lab bench",
                "objects": [
                    {"name": "laptop", "position": "center", "near": ["charger"]},
                    {"name": "charger", "position": "right of laptop", "near": ["laptop"]},
                ],
                "tags": ["laptop", "charger", "usb-c cable", "power adapter"],
                "visible_text": "",
                "image_quality": {"usable": True, "issues": ["none"]},
            }, 900
        return {
            "caption": "A whiteboard with notes about a project deadline.",
            "scene_type": "classroom",
            "objects": [{"name": "whiteboard", "position": "center", "near": []}],
            "tags": ["whiteboard", "notes", "deadline"],
            "visible_text": "Milestone 2 due Dec 4",
            "image_quality": {"usable": True, "issues": ["none"]},
        }, 800

    def search_terms(self, question):
        words = [w.strip("?.,").lower() for w in question.split() if len(w) > 3]
        return {"keywords": words, "place_hint": ""}, 150

    def answer(self, question, candidates):
        first = candidates[0].capture_id
        return {
            "status": "Answered",  # mixed case on purpose: backend must normalize it
            "answer": f"See photo {first}.",
            "confidence": "High",
            "evidence": [
                {"capture_id": first, "reason": "shows it"},
                {"capture_id": 999999, "reason": "not shown to Claude; must be dropped"},
            ],
        }, 1200


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.delenv("API_KEY", raising=False)
    monkeypatch.setattr(ai_routes, "vision", FakeVision())
    ai_store._run(CAPTURES_TABLE)
    with TestClient(main.app) as c:  # runs startup (creates AI tables)
        ai_store._run("DELETE FROM captures")
        ai_store._run("DELETE FROM capture_ai")
        ai_store._run("DELETE FROM ai_query_log")
        yield c


def jpeg(color, size=(400, 300)):
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, "JPEG")
    return buf.getvalue()


RED, WHITE = (255, 0, 0), (255, 255, 255)


def upload(client, color=RED, headers=None, **extra):
    """Uploads exactly the way the Android app does, plus optional new fields."""
    data = {"job_id": "1", "technician_id": "1", "device_source": "Meta Glasses", **extra}
    r = client.post(
        "/captures/upload",
        files={"photo": ("capture_1.jpg", jpeg(color), "image/jpeg")},
        data=data,
        headers=headers or {},
    )
    assert r.status_code == 200, r.text
    return r.json()
