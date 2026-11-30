"""All calls to the Claude API live here.

To compare against a local vision model later, write another class with the
same three methods (tag_image, search_terms, answer) and swap it in.
"""
import base64
import io
import json
import os
import time
from dataclasses import dataclass

import anthropic
from PIL import Image, ImageOps

import ai_prompts as prompts

TAG_MODEL = os.getenv("TAG_MODEL", "claude-haiku-5-5")
QUERY_MODEL = os.getenv("QUERY_MODEL", "claude-haiku-5-5")
ANSWER_MODEL = os.getenv("ANSWER_MODEL", "claude-sonnet-5-5")

# Photos are shrunk so the long edge is at most this many pixels before they go
# to Claude. Smaller = cheaper and faster. Raise it if small text is unreadable.
MAX_IMAGE_EDGE = int(os.getenv("MAX_IMAGE_EDGE", "1600"))


@dataclass
class Candidate:
    capture_id: int
    jpeg_bytes: bytes
    captured_at: str
    location_label: str | None


def prepare_image(raw: bytes) -> bytes:
    """Fix phone rotation, shrink, and re-encode as JPEG for Claude."""
    img = ImageOps.exif_transpose(Image.open(io.BytesIO(raw))).convert("RGB")
    img.thumbnail((MAX_IMAGE_EDGE, MAX_IMAGE_EDGE))
    out = io.BytesIO()
    img.save(out, "JPEG", quality=90)
    return out.getvalue()


class ClaudeVision:
    def __init__(self, client=None):
        self._client = client
        self.tag_model = TAG_MODEL
        self.query_model = QUERY_MODEL
        self.answer_model = ANSWER_MODEL

    @property
    def client(self):
        # Created on first use, so the server still starts without an API key.
        if self._client is None:
            self._client = anthropic.Anthropic()  # reads ANTHROPIC_API_KEY
        return self._client

    @staticmethod
    def _image_block(jpeg_bytes: bytes) -> dict:
        return {
            "type": "image",
            "source": {
                "type": "base64",
                "media_type": "image/jpeg",
                "data": base64.standard_b64encode(jpeg_bytes).decode(),
            },
        }

    def _json_call(self, model, system, content, schema, max_tokens) -> tuple[dict, int]:
        """Call Claude with a JSON schema; return (parsed_json, latency_ms)."""
        start = time.perf_counter()
        resp = self.client.messages.create(
            model=model,
            max_tokens=max_tokens,
            system=system,
            messages=[{"role": "user", "content": content}],
            output_config={"format": {"type": "json_schema", "schema": schema}},
        )
        latency_ms = int((time.perf_counter() - start) * 1000)
        if resp.stop_reason == "refusal":
            raise RuntimeError("Claude declined to process this request")
        if resp.stop_reason == "max_tokens":
            raise RuntimeError("Claude's response was cut off; raise max_tokens")
        text = next(b.text for b in resp.content if b.type == "text")
        return json.loads(text), latency_ms

    # -- the three jobs -----------------------------------------------------

    def tag_image(self, jpeg_bytes: bytes, captured_at: str, location_label: str | None):
        """Job 1: caption, objects, tags, visible text, quality."""
        content = [
            self._image_block(jpeg_bytes),
            {"type": "text", "text": prompts.tag_user_text(captured_at, location_label)},
        ]
        return self._json_call(self.tag_model, prompts.TAG_SYSTEM, content, prompts.TAG_SCHEMA, 2048)

    def search_terms(self, question: str):
        """Job 2: question -> search keywords."""
        return self._json_call(self.query_model, prompts.QUERY_SYSTEM, question, prompts.QUERY_SCHEMA, 512)

    def answer(self, question: str, candidates: list[Candidate]):
        """Job 3: look at the candidate photos and answer, citing capture_ids."""
        content: list[dict] = []
        for c in candidates:
            content.append({
                "type": "text",
                "text": f"capture_id: {c.capture_id} | time: {c.captured_at} | location: {c.location_label or 'unknown'}",
            })
            content.append(self._image_block(c.jpeg_bytes))
        content.append({"type": "text", "text": f"Question: {question}"})
        return self._json_call(self.answer_model, prompts.ANSWER_SYSTEM, content, prompts.ANSWER_SCHEMA, 1024)
