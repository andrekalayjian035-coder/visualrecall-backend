"""MySQL tables and queries for the AI features.

The existing `captures` table is never altered. AI results live in a separate
`capture_ai` table (one row per capture, joined on capture_id), and every
question asked is logged in `ai_query_log` so latency and accuracy can be
reported. Both tables are created automatically on startup.
"""
import json
import os
import re

import mysql.connector

TABLES = [
    """
    CREATE TABLE IF NOT EXISTS capture_ai (
        capture_id      BIGINT       NOT NULL PRIMARY KEY,
        status          VARCHAR(20)  NOT NULL,      -- processing | ready | failed | skipped
        error           TEXT,
        beacon_id       VARCHAR(100),
        beacon_rssi     INT,
        location_label  VARCHAR(200),
        caption         TEXT,
        scene_type      VARCHAR(100),
        objects_json    TEXT,
        objects_text    TEXT,
        tags            TEXT,
        visible_text    TEXT,
        usable          TINYINT(1),
        issues_json     TEXT,
        tag_model       VARCHAR(100),
        tag_latency_ms  INT,
        created_at      DATETIME(3)  NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
        indexed_at      DATETIME(3),
        FULLTEXT KEY ft_capture_ai (caption, objects_text, tags, visible_text, location_label)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    """
    CREATE TABLE IF NOT EXISTS ai_query_log (
        id                   BIGINT AUTO_INCREMENT PRIMARY KEY,
        asked_at             DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
        question             TEXT NOT NULL,
        keywords_json        TEXT,
        candidate_ids        TEXT,
        status               VARCHAR(20),
        answer               TEXT,
        confidence           VARCHAR(10),
        evidence_ids         TEXT,
        terms_ms             INT,
        search_ms            INT,
        answer_ms            INT,
        total_ms             INT,
        expected_capture_id  BIGINT,
        correct              TINYINT(1)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
]

FT_COLUMNS = "a.caption, a.objects_text, a.tags, a.visible_text, a.location_label"


def get_connection():
    return mysql.connector.connect(
        host=os.environ["MYSQLHOST"],
        port=int(os.environ["MYSQLPORT"]),
        user=os.environ["MYSQLUSER"],
        password=os.environ["MYSQLPASSWORD"],
        database=os.environ["MYSQLDATABASE"],
    )


def _run(sql, args=(), fetch=None, dictionary=True):
    """Open a connection, run one statement, commit, close."""
    conn = get_connection()
    try:
        cur = conn.cursor(dictionary=dictionary)
        cur.execute(sql, args)
        if fetch == "one":
            result = cur.fetchone()
        elif fetch == "all":
            result = cur.fetchall()
        else:
            result = cur.lastrowid
        conn.commit()
        cur.close()
        return result
    finally:
        conn.close()


def ensure_tables():
    for sql in TABLES:
        _run(sql)


# -- per-capture AI rows ------------------------------------------------------

def start(capture_id, beacon_id, beacon_rssi, location_label):
    _run(
        """INSERT INTO capture_ai (capture_id, status, beacon_id, beacon_rssi, location_label)
           VALUES (%s, 'processing', %s, %s, %s)
           ON DUPLICATE KEY UPDATE status='processing', error=NULL""",
        (capture_id, beacon_id, beacon_rssi, location_label),
    )


def save_tags(capture_id, tags, model, latency_ms):
    objects_text = " ".join(
        f"{o['name']} {o['position']} {' '.join(o['near'])}" for o in tags["objects"]
    )
    _run(
        """UPDATE capture_ai SET status='ready', error=NULL, caption=%s, scene_type=%s,
           objects_json=%s, objects_text=%s, tags=%s, visible_text=%s, usable=%s,
           issues_json=%s, tag_model=%s, tag_latency_ms=%s, indexed_at=NOW(3)
           WHERE capture_id=%s""",
        (
            tags["caption"], tags["scene_type"], json.dumps(tags["objects"]), objects_text,
            " ".join(tags["tags"]), tags["visible_text"], int(tags["image_quality"]["usable"]),
            json.dumps(tags["image_quality"]["issues"]), model, latency_ms, capture_id,
        ),
    )


def mark(capture_id, status, error):
    _run("UPDATE capture_ai SET status=%s, error=%s WHERE capture_id=%s", (status, error, capture_id))


def get(capture_id):
    row = _run(
        """SELECT c.capture_id, c.job_id, c.media_url, c.captured_at, c.device_source,
                  a.status, a.error, a.beacon_id, a.location_label, a.caption, a.scene_type,
                  a.objects_json, a.tags, a.visible_text, a.usable, a.issues_json,
                  a.tag_model, a.tag_latency_ms, a.indexed_at
           FROM captures c LEFT JOIN capture_ai a ON a.capture_id = c.capture_id
           WHERE c.capture_id=%s""",
        (capture_id,), fetch="one",
    )
    return _decode(row) if row else None


def untagged_captures():
    """Captures with no successful AI tags yet (for backfilling)."""
    return _run(
        """SELECT c.capture_id, c.media_url, c.captured_at, a.beacon_id, a.beacon_rssi, a.location_label
           FROM captures c LEFT JOIN capture_ai a ON a.capture_id = c.capture_id
           WHERE a.capture_id IS NULL OR a.status <> 'ready'
           ORDER BY c.capture_id""",
        fetch="all",
    )


def clear_all(cursor):
    """Called inside DELETE /captures so AI rows go with their captures."""
    cursor.execute("DELETE FROM capture_ai")


# -- search -------------------------------------------------------------------

def _filters(location, job_id, since, until):
    sql, args = "", []
    if location:
        sql += " AND a.location_label = %s"
        args.append(location)
    if job_id is not None:
        sql += " AND c.job_id = %s"
        args.append(job_id)
    if since:
        sql += " AND c.captured_at >= %s"
        args.append(since)
    if until:
        sql += " AND c.captured_at <= %s"
        args.append(until)
    return sql, args


def boolean_query(keywords):
    """Keywords -> MySQL boolean-mode query: any word matches, prefixes allowed.
    Words under 3 letters are dropped (MySQL doesn't index them by default)."""
    words = []
    for kw in keywords:
        for w in re.findall(r"[A-Za-z0-9]+", kw.lower()):
            if len(w) >= 3 and w not in words:
                words.append(w)
    return " ".join(f"{w}*" for w in words)


SELECT_CANDIDATE = """SELECT c.capture_id, c.media_url, c.captured_at, a.location_label
                      FROM capture_ai a JOIN captures c ON c.capture_id = a.capture_id
                      WHERE a.status = 'ready'"""


def search(keywords, location, job_id, since, until, limit):
    """Full-text search first; if it finds nothing, a plain LIKE search.
    (MySQL's full-text index skips short/common words and can lag behind
    after a database restart; LIKE is slower but fine at project scale.)"""
    return (_fulltext_search(keywords, location, job_id, since, until, limit)
            or _like_search(keywords, location, job_id, since, until, limit))


def _fulltext_search(keywords, location, job_id, since, until, limit):
    q = boolean_query(keywords)
    if not q:
        return []
    where, args = _filters(location, job_id, since, until)
    sql = f"""SELECT c.capture_id, c.media_url, c.captured_at, a.location_label,
                     MATCH({FT_COLUMNS}) AGAINST (%s IN BOOLEAN MODE) AS score
              FROM capture_ai a JOIN captures c ON c.capture_id = a.capture_id
              WHERE a.status = 'ready'
                AND MATCH({FT_COLUMNS}) AGAINST (%s IN BOOLEAN MODE){where}
              ORDER BY score DESC, c.captured_at DESC LIMIT %s"""
    return _run(sql, [q, q, *args, limit], fetch="all")


def _like_search(keywords, location, job_id, since, until, limit):
    words = boolean_query(keywords).replace("*", "").split()
    if not words:
        return []
    text = "LOWER(CONCAT_WS(' ', a.caption, a.objects_text, a.tags, a.visible_text, a.location_label))"
    score = " + ".join(f"({text} LIKE %s)" for _ in words)  # 1 point per matching word
    where, args = _filters(location, job_id, since, until)
    sql = f"""SELECT c.capture_id, c.media_url, c.captured_at, a.location_label, ({score}) AS score
              FROM capture_ai a JOIN captures c ON c.capture_id = a.capture_id
              WHERE a.status = 'ready'{where}
              HAVING score > 0
              ORDER BY score DESC, c.captured_at DESC LIMIT %s"""
    return _run(sql, [*(f"%{w}%" for w in words), *args, limit], fetch="all")


def recent_ready(location, job_id, since, until, limit):
    where, args = _filters(location, job_id, since, until)
    sql = SELECT_CANDIDATE + where + " ORDER BY c.captured_at DESC LIMIT %s"
    return _run(sql, [*args, limit], fetch="all")


# -- query log & metrics ------------------------------------------------------

def log_query(row: dict) -> int:
    cols = ", ".join(row)
    marks = ", ".join(["%s"] * len(row))
    return _run(f"INSERT INTO ai_query_log ({cols}) VALUES ({marks})", list(row.values()))


def grade(query_id, expected_capture_id):
    row = _run("SELECT evidence_ids FROM ai_query_log WHERE id=%s", (query_id,), fetch="one")
    if not row:
        return None
    correct = int(expected_capture_id in json.loads(row["evidence_ids"] or "[]"))
    _run("UPDATE ai_query_log SET expected_capture_id=%s, correct=%s WHERE id=%s",
         (expected_capture_id, correct, query_id))
    return {"query_id": query_id, "expected_capture_id": expected_capture_id, "correct": bool(correct)}


def query_log():
    return _run("SELECT * FROM ai_query_log ORDER BY id", fetch="all")


def capture_stats():
    return _run(
        """SELECT status, usable, tag_latency_ms,
                  TIMESTAMPDIFF(MICROSECOND, created_at, indexed_at) / 1000 AS to_searchable_ms
           FROM capture_ai""",
        fetch="all",
    )


def _decode(row):
    d = dict(row)
    for key in ("objects_json", "issues_json"):
        val = d.pop(key, None)
        d[key.removesuffix("_json")] = json.loads(val) if val else None
    d["tags"] = d["tags"].split() if d.get("tags") else None
    if d.get("usable") is not None:
        d["usable"] = bool(d["usable"])
    return d
