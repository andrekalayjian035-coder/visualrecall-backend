"""Prompts and JSON schemas sent to Claude.

Every Claude call uses structured outputs (output_config.format), so the
response is always valid JSON matching the schema below. All fields are
required to keep the schemas simple and within structured-output limits.
"""

# ---------------------------------------------------------------------------
# 1. Tagging a new capture (runs once per photo, at ingest time)
# ---------------------------------------------------------------------------

TAG_SYSTEM = """You index photos taken with smart glasses so the wearer can find them later.

Describe only what is actually visible. Never guess at things you cannot see.
- caption: one or two plain sentences describing the scene.
- objects: the important, findable things (chargers, notebooks, laptops, bottles,
  keys, tools, lab equipment, whiteboards, signs). For each, say roughly where it
  is in the frame and what it is next to or on top of.
- tags: short lowercase search words, including synonyms a person might type
  (e.g. "charger", "usb-c cable", "power adapter").
- visible_text: transcribe readable text exactly (whiteboards, labels, signs).
  Use "" if there is none. Write [unclear] for words you cannot read.
- image_quality: mark usable=false if the photo is too blurry, dark, glared, or
  far away to be useful, and list the issues.

People: do not identify anyone or guess names. Refer to them only as "a person"
and do not describe their appearance beyond what is needed to describe the scene."""

TAG_SCHEMA = {
    "type": "object",
    "properties": {
        "caption": {"type": "string"},
        "scene_type": {
            "type": "string",
            "description": "e.g. classroom, lab bench, office desk, hallway, kitchen",
        },
        "objects": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "position": {
                        "type": "string",
                        "description": "rough place in frame, e.g. 'left side of table', 'top right'",
                    },
                    "near": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["name", "position", "near"],
                "additionalProperties": False,
            },
        },
        "tags": {"type": "array", "items": {"type": "string"}},
        "visible_text": {"type": "string"},
        "image_quality": {
            "type": "object",
            "properties": {
                "usable": {"type": "boolean"},
                "issues": {
                    "type": "array",
                    "items": {
                        "type": "string",
                        "enum": [
                            "blur", "glare", "too_dark", "too_far",
                            "cluttered", "obstructed", "bad_angle", "none",
                        ],
                    },
                },
            },
            "required": ["usable", "issues"],
            "additionalProperties": False,
        },
    },
    "required": ["caption", "scene_type", "objects", "tags", "visible_text", "image_quality"],
    "additionalProperties": False,
}


def tag_user_text(captured_at: str, location_label: str | None) -> str:
    loc = location_label or "unknown"
    return (
        f"Captured at: {captured_at}\n"
        f"Location from BLE beacon: {loc}\n\n"
        "Index this photo."
    )


# ---------------------------------------------------------------------------
# 2. Turning a question into search words (cheap, fast)
# ---------------------------------------------------------------------------

QUERY_SYSTEM = """Turn the user's question into search keywords for a photo index.
The index contains captions, object names, tags, and transcribed text.
Return single words or short phrases, including likely synonyms
(e.g. "charger" -> "charger", "power adapter", "cable"). Leave out filler words.
If the question names a place (lab, office, classroom, hallway, a table), put it in place_hint, else ""."""

QUERY_SCHEMA = {
    "type": "object",
    "properties": {
        "keywords": {"type": "array", "items": {"type": "string"}},
        "place_hint": {"type": "string"},
    },
    "required": ["keywords", "place_hint"],
    "additionalProperties": False,
}


# ---------------------------------------------------------------------------
# 3. Answering from saved evidence
# ---------------------------------------------------------------------------

ANSWER_SYSTEM = """You help someone recall what they saw, using ONLY the saved photos given to you.

Rules:
- Base the answer only on what is visible in the photos and their metadata
  (time and location). Do not use outside knowledge to fill gaps.
- Cite the photo(s) you used by their capture_id in evidence.
- If the photos do not show the answer, use status "not_found".
- If a photo seems relevant but is too blurry, dark, far away, or ambiguous to be
  sure, use status "unclear" and say what is unclear. Do not guess.
- If several photos disagree, prefer the most recent one and mention the change.
- Keep the answer short: one to three sentences.
- Do not identify people by name."""

ANSWER_SCHEMA = {
    "type": "object",
    "properties": {
        "status": {"type": "string", "enum": ["answered", "unclear", "not_found"]},
        "answer": {"type": "string"},
        "confidence": {"type": "string", "enum": ["low", "medium", "high"]},
        "evidence": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "capture_id": {"type": "integer"},
                    "reason": {"type": "string", "description": "what in this photo supports the answer"},
                },
                "required": ["capture_id", "reason"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["status", "answer", "confidence", "evidence"],
    "additionalProperties": False,
}
