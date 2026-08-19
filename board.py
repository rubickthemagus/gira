#!/usr/bin/env python3
"""Gira - a local, approval-gated ticket server.

One process, one SQLite file, one HTML page. You run it on your own machine and
point AI coding sessions at it. The board's whole reason to exist is the pair of
approval gates in the middle of the workflow:

    new -> (AI writes a root-cause analysis)  -> cause-review
        -> HUMAN approves or rejects                        <-- gate 1
        -> (AI proposes a solution)           -> solution-review
        -> HUMAN approves or rejects                        <-- gate 2
        -> (AI implements, records deploy state) -> fixed
        -> HUMAN QA                              -> closed

Automation never crosses a gate. A stage posts its result and stops; the server
refuses gate verdicts that come from a non-human author. That refusal is cheap
insurance: the failure it prevents (a session that analyses, approves itself and
ships) is expensive and quiet.

Design notes that are easy to get wrong and are therefore enforced here:

* Every read-modify-write runs inside one BEGIN IMMEDIATE transaction. SQLite's
  default deferred transaction only takes the write lock at the first write, so
  two threads can both read a row, both compute a new value, and the second
  commit silently discards the first. Ticket id allocation happens inside the
  same transaction as the insert for the same reason.
* The server is threaded. /api/events parks a connection for up to 25 seconds;
  on a single-threaded server one parked poll would freeze the whole board.
* Long-poll handlers never hold a write transaction. They wait on a condition
  variable and re-query with short reads.
* All timestamps come from this process's clock. Clients never send times, and
  event `seq` - not a timestamp - is the ordering authority. TTLs cross the wire
  as relative seconds so a client with a skewed clock still backs off correctly.

Standard library only. Run `python3 board.py --demo` to get a board with sample
data, then open http://localhost:8080/.
"""

import argparse
import contextlib
import hashlib
import importlib.util
import json
import os
import re
import signal
import sqlite3
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, unquote

# --------------------------------------------------------------------------
# Vocabulary that the code matches on
# --------------------------------------------------------------------------
# These eight strings are identifiers, not labels. They are compared with ==
# all over this file and in the UI, so they are never translated or renamed;
# per-project `lang` governs prose only.

STATUSES = (
    "new",
    "cause-review",
    "cause-approved",
    "solution-review",
    "solution-approved",
    "fixed",
    "closed",
    "shelved",
)

# The three statuses that mean "work is waiting for an AI", and the stage name
# a session claims for each. Anything not in this map is waiting on a human.
QUEUE_STAGE = {
    "new": "cause",
    "cause-approved": "solution",
    "solution-approved": "fix",
}
STAGE_OF_STATUS = dict(QUEUE_STAGE)

# A ticket's TYPE decides what each stage is CALLED, not what the machine does.
# The eight statuses and the three stage keys above stay identical for every type:
# they are identifiers that the worker, the claim check and the event feed match on
# exactly. Only the words shown to a person change.
#
# This matters because the original vocabulary assumed every ticket was a bug.
# Asking "what is the root cause?" of a feature request produces a confused answer,
# and asking a research task for a "fix" produces a fake one. Same pipeline, three
# vocabularies.
TICKET_TYPES = ("bug", "feature", "research")
DEFAULT_TYPE = "bug"

TYPE_LANES = {
    "bug": {
        "label": "Bug",
        "hint": "Something behaves wrong and you want it diagnosed before it is changed.",
        "stage": {"cause": "diagnose the cause",
                  "solution": "propose a fix",
                  "fix": "implement the fix"},
        "field": {"cause": "Cause", "solution": "Fix plan", "fix": "What changed"},
        "gate": {"cause": "the diagnosis", "solution": "the fix plan"},
        "queued": {"cause": "queued: needs diagnosis",
                   "solution": "queued: needs a fix plan",
                   "fix": "queued: needs implementing"},
        "deploy": True,
    },
    "feature": {
        "label": "Feature",
        "hint": "Something new to build. There is no root cause to find.",
        "stage": {"cause": "clarify the requirement",
                  "solution": "design the approach",
                  "fix": "build and ship it"},
        "field": {"cause": "Requirement", "solution": "Design", "fix": "What shipped"},
        "gate": {"cause": "the requirement", "solution": "the design"},
        "queued": {"cause": "queued: needs its requirement written",
                   "solution": "queued: needs a design",
                   "fix": "queued: needs building"},
        "deploy": True,
    },
    "research": {
        "label": "Research",
        "hint": "A question to answer. The output is a written finding, not a change.",
        "stage": {"cause": "frame the question",
                  "solution": "plan the investigation",
                  "fix": "write up the findings"},
        "field": {"cause": "Question", "solution": "Plan", "fix": "Findings"},
        "gate": {"cause": "the framing", "solution": "the plan"},
        "queued": {"cause": "queued: needs framing",
                   "solution": "queued: needs an investigation plan",
                   "fix": "queued: needs writing up"},
        # Research ships nothing, so a deploy state would be a field nobody can
        # answer honestly. Hidden rather than left blank and confusing.
        "deploy": False,
    },
}


def validate_type(value):
    v = str(value or "").strip().lower()
    if not v:
        return DEFAULT_TYPE
    if v not in TICKET_TYPES:
        raise ApiError(400, "bad_field",
                       "type must be one of %s" % (TICKET_TYPES,))
    return v

# Verdicts a human owns. The server rejects these from a non-human author.
GATE_ACTIONS = frozenset((
    "approve_cause",
    "reject_cause",
    "approve_solution",
    "reject_solution",
    "qa_pass",
    "qa_fail",
))

# Actions that should wake a session. Combined with authorship: an actionable
# event is only emitted for a human-authored write, which is what keeps a
# session from notifying itself in a loop.
ACTIONABLE_ACTIONS = frozenset((
    "create",
    "approve_cause",
    "reject_cause",
    "approve_solution",
    "reject_solution",
    "qa_fail",
    "reopen",
    "unshelve",
    "comment",
    "edit",
    "poke",
    "note",
))

ALL_ACTIONS = (
    "create", "edit", "delete", "comment", "note", "poke", "shelve", "unshelve",
    "close", "reopen", "approve_cause", "reject_cause", "approve_solution",
    "reject_solution", "set_cause", "set_solution", "set_fix", "set_qa",
    "working", "qa_pass", "qa_fail",
)

SEVERITIES = ("high", "med", "low")

# A QA kind named this one closes the ticket: the session verified the fix
# itself and there is nothing left for the human to try. It may never be
# parked, because "parked" means the human cannot check it yet.
SELF_VERIFIED_KIND = "verified-myself"

DEFAULT_QA_KINDS = [
    {"name": SELF_VERIFIED_KIND, "tab": "verified", "parked": False},
    {"name": "needs-your-try", "tab": "try", "parked": False},
    {"name": "needs-your-call", "tab": "call", "parked": False},
]

# tone drives the badge colour in the UI: none / doing / done.
DEFAULT_DEPLOY_KINDS = [
    {"name": "not-deployed", "tone": "none"},
    {"name": "deployed", "tone": "doing"},
    {"name": "verified", "tone": "done"},
]

DEFAULT_AREAS = []
DEFAULT_LANG = "en"

PLACEHOLDER_TITLE = "(untitled)"
TITLE_MAX = 40
NOTE_LIMIT = 500          # notes returned by /api/tickets
ROUND_NOTE_LIMIT = 50     # notes copied into an archived round
EVENT_BATCH = 500         # maximum events returned by one poll
EVENT_KEEP = 20000        # events retained on startup; older rows are pruned

UPLOAD_MAX = 20 * 1024 * 1024
JSON_MAX = 4 * 1024 * 1024
DRAIN_MAX = 64 * 1024 * 1024   # how much of an over-sized body to read before
                               # giving up and closing the connection

# Content-addressed uploads: the declared type must match the magic bytes, so a
# mislabelled file cannot be stored and later served under a lying MIME type.
UPLOAD_TYPES = {
    "image/png": (".png", (b"\x89PNG\r\n\x1a\n",)),
    "image/jpeg": (".jpg", (b"\xff\xd8\xff",)),
    "image/gif": (".gif", (b"GIF87a", b"GIF89a")),
    "image/webp": (".webp", (b"RIFF",)),
}
IMG_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}\.(png|jpg|jpeg|gif|webp)$")
PROJECT_KEY_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,15}$")

SCHEMA_VERSION = 1


def _env_int(name, default):
    """Read a positive integer from the environment, else the default.

    Exposed so tests can shrink the TTLs and watch expiry behaviour in seconds
    instead of minutes. Production runs set none of these.
    """
    raw = os.environ.get(name)
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if value > 0 else default


CLAIM_TTL_S = _env_int("BOARD_CLAIM_TTL_S", 300)
PRESENCE_TTL_S = _env_int("BOARD_PRESENCE_TTL_S", 600)
WORKING_TTL_S = _env_int("BOARD_WORKING_TTL_S", 300)
LONGPOLL_S = _env_int("BOARD_LONGPOLL_S", 25)

CFG = {
    "human": "me",
    "board_title": "Gira",
}

STATE = {
    "db": "",
    "img_dir": "",
    "ui_path": "",
    "connect_path": "",
    "config_path": "",
    "host": "127.0.0.1",
    "port": 8080,
}


# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------

def now():
    return time.time()


def now_iso():
    """Server-local wall clock, second precision, for human-facing timelines."""
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime())


def jdump(obj):
    return json.dumps(obj, ensure_ascii=False)


def jload(text, fallback=None):
    if not text:
        return fallback
    try:
        return json.loads(text)
    except (ValueError, TypeError):
        return fallback


class ApiError(Exception):
    """An error with a machine-readable code.

    Callers branch on `code`, so the string matters more than the message: a
    session that cannot tell "someone else holds this" from "the ticket moved
    on" will either spin or abandon work that is still its own.
    """

    # status/code/message are positional-only so that **extra is free to carry
    # a key of any name. Several call sites want to report extra={"status": ...}
    # - the ticket's workflow status, which has nothing to do with the HTTP
    # status - and with ordinary parameters that is a silent argument clash.
    def __init__(self, status, code, message="", /, **extra):
        Exception.__init__(self, message or code)
        self.status = status
        self.code = code
        self.message = message or code
        self.extra = extra

    def payload(self):
        out = {"error": self.code, "message": self.message}
        out.update(self.extra)
        return out


# --------------------------------------------------------------------------
# Database
# --------------------------------------------------------------------------

_local = threading.local()

SCHEMA = """
CREATE TABLE IF NOT EXISTS projects(
  key TEXT PRIMARY KEY,
  name TEXT,
  path TEXT,
  auto_run INT DEFAULT 0,
  notes TEXT,
  next_id INT DEFAULT 1,
  stage_timeout_min INT DEFAULT 45,
  archived INT DEFAULT 0,
  hidden INT DEFAULT 0,
  areas TEXT,
  qa_kinds TEXT,
  lang TEXT DEFAULT 'en',
  deploy_kinds TEXT,
  defer_to_interactive INT DEFAULT 1,
  created TEXT
);
CREATE TABLE IF NOT EXISTS tickets(
  id TEXT PRIMARY KEY,
  project TEXT,
  "ord" INT,
  status TEXT,
  data TEXT
);
CREATE TABLE IF NOT EXISTS notes(
  nid INTEGER PRIMARY KEY AUTOINCREMENT,
  t TEXT, who TEXT, text TEXT, ref TEXT, project TEXT
);
CREATE TABLE IF NOT EXISTS events(
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  ts REAL, type TEXT, project TEXT, ticket_id TEXT,
  payload TEXT, actionable INT
);
-- One live claim per ticket, so the uniqueness is a table constraint rather
-- than a convention every call site has to remember.
CREATE TABLE IF NOT EXISTS claims(
  ticket_id TEXT PRIMARY KEY,
  stage TEXT,
  claim_id TEXT,
  expires_at REAL,
  renewals INT DEFAULT 0
);
CREATE TABLE IF NOT EXISTS presence(
  project TEXT, session_label TEXT, ts REAL, since REAL,
  PRIMARY KEY(project, session_label)
);
CREATE TABLE IF NOT EXISTS knowledge(
  project TEXT PRIMARY KEY, md TEXT, synced_at REAL, path TEXT
);
CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);
CREATE INDEX IF NOT EXISTS ix_tickets_project ON tickets(project, "ord");
CREATE INDEX IF NOT EXISTS ix_notes_ref ON notes(ref);
CREATE INDEX IF NOT EXISTS ix_notes_project ON notes(project, nid);
CREATE INDEX IF NOT EXISTS ix_events_actionable ON events(actionable, seq);
CREATE UNIQUE INDEX IF NOT EXISTS ix_claims_claim_id ON claims(claim_id);
"""


def conn():
    """One connection per thread.

    sqlite3 connections are not safe to share across threads, and the server is
    threaded on purpose (see the module docstring). isolation_level=None turns
    off the driver's implicit transaction handling so that BEGIN IMMEDIATE
    below means exactly what it says.
    """
    c = getattr(_local, "conn", None)
    if c is None:
        c = sqlite3.connect(STATE["db"], timeout=30.0, isolation_level=None,
                            check_same_thread=False)
        c.row_factory = sqlite3.Row
        # WAL lets the long-poll readers run while a writer holds the lock.
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("PRAGMA synchronous=NORMAL")
        # Without a busy timeout a concurrent writer fails instantly instead of
        # waiting the few milliseconds the other transaction needs.
        c.execute("PRAGMA busy_timeout=15000")
        _local.conn = c
    return c


@contextlib.contextmanager
def write_tx():
    """A single BEGIN IMMEDIATE transaction around a read-modify-write.

    IMMEDIATE takes the write lock up front. With the default deferred mode two
    threads can read the same row before either writes, and the loser's update
    disappears with no error anywhere.
    """
    c = conn()
    c.execute("BEGIN IMMEDIATE")
    try:
        yield c
    except BaseException:
        c.execute("ROLLBACK")
        raise
    c.execute("COMMIT")


def init_db():
    c = conn()
    c.executescript(SCHEMA)
    c.execute("INSERT OR IGNORE INTO meta(k, v) VALUES('schema_version', ?)",
              (str(SCHEMA_VERSION),))
    c.execute("INSERT OR IGNORE INTO meta(k, v) VALUES('created', ?)", (now_iso(),))
    # Trim ancient history. Cursors are "seq greater than N", so dropping old
    # rows never breaks a client that is polling forward.
    row = c.execute("SELECT MAX(seq) AS m FROM events").fetchone()
    if row and row["m"] and row["m"] > EVENT_KEEP:
        c.execute("DELETE FROM events WHERE seq <= ?", (row["m"] - EVENT_KEEP,))


# --------------------------------------------------------------------------
# Event stream
# --------------------------------------------------------------------------

_ev_cv = threading.Condition()
_ev_head = 0


def ev_head():
    with _ev_cv:
        return _ev_head


def ev_publish(seq):
    """Wake parked pollers. Called after COMMIT, never while holding the lock."""
    global _ev_head
    if not seq:
        return
    with _ev_cv:
        if seq > _ev_head:
            _ev_head = seq
        _ev_cv.notify_all()


def ev_init():
    global _ev_head
    row = conn().execute("SELECT MAX(seq) AS m FROM events").fetchone()
    _ev_head = int(row["m"] or 0)


def add_event(c, etype, project, ticket_id, payload, actionable):
    """Append one event inside the caller's transaction; return its seq."""
    cur = c.execute(
        "INSERT INTO events(ts, type, project, ticket_id, payload, actionable)"
        " VALUES(?,?,?,?,?,?)",
        (now(), etype, project, ticket_id, jdump(payload), 1 if actionable else 0))
    return cur.lastrowid


def event_json(row):
    return {
        "seq": row["seq"],
        "ts": row["ts"],
        "type": row["type"],
        "project": row["project"],
        "ticket_id": row["ticket_id"],
        "payload": jload(row["payload"], {}),
        "actionable": bool(row["actionable"]),
    }


def fetch_events(since, actionable_only, project):
    sql = "SELECT * FROM events WHERE seq > ?"
    args = [since]
    if actionable_only:
        sql += " AND actionable = 1"
    if project:
        sql += " AND project = ?"
        args.append(project)
    sql += " ORDER BY seq LIMIT ?"
    args.append(EVENT_BATCH)
    return [event_json(r) for r in conn().execute(sql, args).fetchall()]


def wait_events(since, actionable_only, project, seconds):
    """Long-poll: return as soon as a matching event exists, else park.

    Reads the head sequence *before* querying so that an event landing between
    the query and the wait cannot be missed - it would bump the head past the
    value we are waiting on, and the loop re-queries immediately.
    """
    deadline = now() + seconds
    cursor = since
    while True:
        head = ev_head()
        rows = fetch_events(cursor, actionable_only, project)
        if rows:
            return rows, rows[-1]["seq"]
        remaining = deadline - now()
        if remaining <= 0:
            return [], head
        with _ev_cv:
            if _ev_head <= head:
                _ev_cv.wait(remaining)
        # Everything up to `head` was fetched and filtered out; skipping it
        # keeps the next query from re-reading rows this client will never want.
        cursor = max(cursor, head)


# --------------------------------------------------------------------------
# Projects
# --------------------------------------------------------------------------

def project_json(row):
    return {
        "key": row["key"],
        "name": row["name"] or row["key"],
        "path": row["path"] or "",
        "auto_run": int(row["auto_run"] or 0),
        "notes": row["notes"] or "",
        "next_id": int(row["next_id"] or 1),
        "stage_timeout_min": int(row["stage_timeout_min"] or 45),
        "archived": int(row["archived"] or 0),
        "hidden": int(row["hidden"] or 0),
        "areas": jload(row["areas"], []) or [],
        "qa_kinds": jload(row["qa_kinds"], None) or list(DEFAULT_QA_KINDS),
        "lang": row["lang"] or DEFAULT_LANG,
        "deploy_kinds": jload(row["deploy_kinds"], None) or list(DEFAULT_DEPLOY_KINDS),
        "defer_to_interactive": int(row["defer_to_interactive"] or 0),
        "created": row["created"] or "",
    }


def get_project(c, key):
    if not key:
        return None
    return c.execute("SELECT * FROM projects WHERE key = ?", (key,)).fetchone()


def require_project(c, key):
    row = get_project(c, key)
    if row is None:
        raise ApiError(400, "unknown_project", "no project with key %r" % (key,))
    return row


def clean_qa_kinds(value):
    """Normalise the qa_kinds list and enforce the one rule that has teeth.

    parked means "the human cannot check this yet", so the self-verified kind -
    which closes the ticket outright - can never be parked; allowing it would
    hide closed tickets behind a waiting-on-the-world tab.
    """
    if not isinstance(value, list) or not value:
        return list(DEFAULT_QA_KINDS)
    out = []
    seen = set()
    for item in value:
        if isinstance(item, str):
            item = {"name": item}
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        if not name or name in seen:
            continue
        seen.add(name)
        parked = bool(item.get("parked"))
        if name == SELF_VERIFIED_KIND:
            parked = False
        out.append({
            "name": name,
            "tab": str(item.get("tab") or name),
            "parked": parked,
        })
    return out or list(DEFAULT_QA_KINDS)


def clean_deploy_kinds(value):
    if not isinstance(value, list) or not value:
        return list(DEFAULT_DEPLOY_KINDS)
    out = []
    seen = set()
    for item in value:
        if isinstance(item, str):
            item = {"name": item}
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        if not name or name in seen:
            continue
        seen.add(name)
        tone = str(item.get("tone") or "none")
        if tone not in ("none", "doing", "done"):
            tone = "none"
        out.append({"name": name, "tone": tone})
    return out or list(DEFAULT_DEPLOY_KINDS)


def clean_areas(value):
    if not isinstance(value, list):
        return []
    out = []
    for item in value:
        name = str(item).strip()
        if name and name not in out:
            out.append(name)
    return out


def upsert_project(body):
    key = str(body.get("key") or "").strip()
    if not PROJECT_KEY_RE.match(key):
        raise ApiError(400, "bad_key",
                       "project key must match %s" % PROJECT_KEY_RE.pattern)
    with write_tx() as c:
        row = get_project(c, key)
        if row is None:
            merged = {
                "key": key,
                "name": key,
                "path": "",
                "auto_run": 0,
                "notes": "",
                "next_id": 1,
                "stage_timeout_min": 45,
                "archived": 0,
                "hidden": 0,
                "areas": list(DEFAULT_AREAS),
                "qa_kinds": list(DEFAULT_QA_KINDS),
                "lang": DEFAULT_LANG,
                "deploy_kinds": list(DEFAULT_DEPLOY_KINDS),
                "defer_to_interactive": 1,
                "created": now_iso(),
            }
        else:
            merged = project_json(row)

        for field in ("name", "path", "notes", "lang"):
            if field in body and body[field] is not None:
                merged[field] = str(body[field])
        for field in ("auto_run", "archived", "hidden", "defer_to_interactive"):
            if field in body and body[field] is not None:
                merged[field] = 1 if body[field] else 0
        if body.get("stage_timeout_min") is not None:
            try:
                merged["stage_timeout_min"] = max(1, int(body["stage_timeout_min"]))
            except (TypeError, ValueError):
                raise ApiError(400, "bad_field", "stage_timeout_min must be an integer")
        if "areas" in body:
            merged["areas"] = clean_areas(body["areas"])
        if "qa_kinds" in body:
            merged["qa_kinds"] = clean_qa_kinds(body["qa_kinds"])
        if "deploy_kinds" in body:
            merged["deploy_kinds"] = clean_deploy_kinds(body["deploy_kinds"])
        # next_id is owned by the server: letting a client set it backwards
        # would hand out an id that already exists.
        c.execute(
            "INSERT INTO projects(key, name, path, auto_run, notes, next_id,"
            " stage_timeout_min, archived, hidden, areas, qa_kinds, lang,"
            " deploy_kinds, defer_to_interactive, created)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
            " ON CONFLICT(key) DO UPDATE SET name=excluded.name, path=excluded.path,"
            " auto_run=excluded.auto_run, notes=excluded.notes,"
            " stage_timeout_min=excluded.stage_timeout_min,"
            " archived=excluded.archived, hidden=excluded.hidden,"
            " areas=excluded.areas, qa_kinds=excluded.qa_kinds, lang=excluded.lang,"
            " deploy_kinds=excluded.deploy_kinds,"
            " defer_to_interactive=excluded.defer_to_interactive",
            (merged["key"], merged["name"], merged["path"], merged["auto_run"],
             merged["notes"], merged["next_id"], merged["stage_timeout_min"],
             merged["archived"], merged["hidden"], jdump(merged["areas"]),
             jdump(merged["qa_kinds"]), merged["lang"],
             jdump(merged["deploy_kinds"]), merged["defer_to_interactive"],
             merged["created"]))
        seq = add_event(c, "project", key, None,
                        {"action": "project", "key": key}, False)
        out = project_json(get_project(c, key))
    ev_publish(seq)
    return out


def list_projects():
    rows = conn().execute("SELECT * FROM projects ORDER BY key").fetchall()
    return [project_json(r) for r in rows]


# --------------------------------------------------------------------------
# Tickets
# --------------------------------------------------------------------------

def ticket_json(row):
    """Flatten the data blob onto the row columns.

    Clients treat a ticket as one object; keeping `data` nested would make
    every consumer unwrap it, and the unwrapping is where fields get dropped.
    """
    data = jload(row["data"], {}) or {}
    out = dict(data)
    out["id"] = row["id"]
    out["project"] = row["project"]
    out["ord"] = row["ord"]
    out["status"] = row["status"]
    return out


def get_ticket(c, tid):
    if not tid:
        raise ApiError(400, "bad_field", "id is required")
    row = c.execute("SELECT * FROM tickets WHERE id = ?", (tid,)).fetchone()
    if row is None:
        raise ApiError(404, "no_such_ticket", "no ticket %r" % (tid,))
    return row


def save_ticket(c, tid, status, data):
    c.execute("UPDATE tickets SET status = ?, data = ? WHERE id = ?",
              (status, jdump(data), tid))


def log_add(data, who, what):
    """Append one timeline entry.

    `what` starts with a fixed keyword ("approved-cause", "set-fix", ...) which
    the UI matches on; any free prose follows after a colon. Keywords are
    identifiers and are never translated, whatever the project's lang is.
    """
    entry = {"t": now_iso(), "who": who, "what": what}
    data.setdefault("log", []).append(entry)
    return entry


IMG_MARK_RE = re.compile(r"!\[[^\]]*\]\([^)]*\)|<img[^>]*>|\[\[img:[^\]\n]*\]\]")
LINK_RE = re.compile(r"\[([^\]]*)\]\([^)]*\)")
LIST_MARK_RE = re.compile(r"^(?:[>\s]*)(?:#{1,6}\s+|[-*+]\s+|\d+[.)]\s+)?")
# Sentence-ending punctuation. The non-ASCII code points are written as escapes
# so that this source file stays pure ASCII while still cutting titles sensibly
# for projects whose prose is not English.
SENTENCE_END_RE = re.compile(
    "[.!?;:"
    "\u3001\u3002"      # ideographic comma and full stop
    "\uff01\uff1f"      # fullwidth exclamation and question mark
    "\uff1b\uff1a]")   # fullwidth semicolon and colon


def derive_title(body):
    """Provisional title from the body: first real line, trimmed to a phrase.

    Image marks go first - a ticket that opens with a screenshot would
    otherwise be titled after the alt text or the file name.
    """
    text = IMG_MARK_RE.sub(" ", body or "")
    text = LINK_RE.sub(r"\1", text)
    line = ""
    for raw in text.splitlines():
        candidate = LIST_MARK_RE.sub("", raw.strip(), count=1)
        candidate = candidate.replace("`", "").replace("**", "").replace("__", "")
        candidate = candidate.strip(" \t*_~-")
        if candidate:
            line = candidate
            break
    if not line:
        return PLACEHOLDER_TITLE
    match = SENTENCE_END_RE.search(line)
    if match and match.start() > 0:
        line = line[:match.start()]
    line = line.strip()
    if len(line) > TITLE_MAX:
        line = line[:TITLE_MAX].rstrip() + "..."
    return line or PLACEHOLDER_TITLE


def author_is_ai(who):
    """The configured human name is the one reserved identity on the board.

    Anything else - a session label, a worker name - is automation. The UI
    sends no `who` at all and therefore always writes as the human.
    """
    return bool(who) and who != CFG["human"]


def text_of(body, *names):
    for name in names:
        value = body.get(name)
        if value is not None:
            return str(value)
    return ""


def require_open(row, action):
    if row["status"] in ("closed", "shelved"):
        raise ApiError(409, "stage_mismatch",
                       "%s needs an open ticket, this one is %s"
                       % (action, row["status"]),
                       status=row["status"])


def require_status(row, action, allowed):
    if row["status"] not in allowed:
        raise ApiError(409, "stage_mismatch",
                       "%s needs status in %s, this one is %s"
                       % (action, "/".join(allowed), row["status"]),
                       status=row["status"], expected=list(allowed))


def notes_for(c, tid, limit):
    rows = c.execute(
        "SELECT nid, t, who, text, ref, project FROM notes WHERE ref = ?"
        " ORDER BY nid DESC LIMIT ?", (tid, limit)).fetchall()
    return [dict(r) for r in reversed(rows)]


def do_action(body):
    """Every ticket mutation, in one BEGIN IMMEDIATE transaction.

    Returns (response_dict, event_seq). The caller publishes the sequence after
    the commit so pollers never wake on a write that later rolls back.
    """
    action = str(body.get("action") or "")
    if action not in ALL_ACTIONS:
        raise ApiError(400, "unknown_action", "no action %r" % (action,))

    who = str(body.get("who") or CFG["human"])
    is_ai = author_is_ai(who)

    # The gates. A session that could approve its own analysis would turn the
    # whole review workflow into a formality, so this is a hard refusal rather
    # than a convention documented somewhere.
    if action in GATE_ACTIONS and is_ai:
        raise ApiError(403, "human_gate",
                       "%s is a human verdict; %r is not the board owner"
                       % (action, who), gate=action)

    actionable = (action in ACTIONABLE_ACTIONS) and not is_ai
    text = text_of(body, "text", "reason", "comment")

    with write_tx() as c:
        if action == "create":
            return _act_create(c, body, who, actionable)
        if action == "note":
            return _act_note(c, body, who, actionable, text)

        row = get_ticket(c, body.get("id"))
        tid = row["id"]
        project = row["project"]
        data = jload(row["data"], {}) or {}
        status = row["status"]
        new_status = status
        payload = {"action": action, "who": who, "from": status}
        log_line = None
        response = None

        if action == "edit":
            proj = require_project(c, project)
            if "title" in body and body["title"] is not None:
                title = str(body["title"]).strip()
                if title:
                    data["title"] = title
                    # An explicit title is a human decision; the provisional
                    # one must stop being treated as disposable.
                    data["title_auto"] = False
            for field in ("body", "cause", "solution", "fix"):
                if field in body and body[field] is not None:
                    data[field] = str(body[field])
            if "area" in body and body["area"] is not None:
                data["area"] = str(body["area"])
            if "type" in body and body["type"] is not None:
                # Correctable after the fact: people mis-file, and a bug that
                # turns out to be a feature request should not have to be
                # deleted and retyped to get the right vocabulary.
                data["type"] = validate_type(body["type"])
            if "sev" in body and body["sev"] is not None:
                sev = str(body["sev"])
                if sev not in SEVERITIES:
                    raise ApiError(400, "bad_field",
                                   "sev must be one of %s" % (SEVERITIES,))
                data["sev"] = sev
            if "deploy" in body and body["deploy"] is not None:
                data["deploy"] = validate_deploy(proj, str(body["deploy"]))
            log_line = "edited"

        elif action == "delete":
            # Permanent, with no tombstone. next_id never rewinds, so the id of
            # a deleted ticket is retired rather than reused - old references in
            # logs and commit messages stay unambiguous.
            c.execute("DELETE FROM tickets WHERE id = ?", (tid,))
            c.execute("DELETE FROM claims WHERE ticket_id = ?", (tid,))
            c.execute("DELETE FROM notes WHERE ref = ?", (tid,))
            payload["title"] = data.get("title", "")
            seq = add_event(c, "delete", project, tid, payload, False)
            return {"deleted": tid, "_seq": seq}, seq

        elif action == "comment":
            if not text:
                raise ApiError(400, "bad_field", "comment needs text")
            log_line = "comment: " + text

        elif action == "poke":
            log_line = "poke" + ((": " + text) if text else "")

        elif action == "shelve":
            require_open(row, action)
            data["shelved_from"] = status
            new_status = "shelved"
            log_line = "shelved" + ((": " + text) if text else "")

        elif action == "unshelve":
            require_status(row, action, ("shelved",))
            new_status = data.pop("shelved_from", None) or "new"
            if new_status not in STATUSES:
                new_status = "new"
            log_line = "unshelved"

        elif action == "close":
            if status == "closed":
                raise ApiError(409, "stage_mismatch", "already closed",
                               status=status)
            # Remember whether this close accepted a fix. Without the
            # distinction a later count of "how many did we actually fix"
            # quietly includes the ones that were abandoned.
            data["closed_from"] = status
            data["close_kind"] = "accepted" if status == "fixed" else "no-fix"
            new_status = "closed"
            log_line = "closed: " + (text or data["close_kind"])

        elif action == "reopen":
            # Deliberately only a status change. qa_fail is the one that
            # archives a round and wipes the work; swapping the two would
            # destroy the history a reopen is supposed to preserve.
            new_status = "new"
            log_line = "reopened" + ((": " + text) if text else "")

        elif action == "approve_cause":
            require_status(row, action, ("cause-review",))
            # If a solution is already written (a rejected solution sent the
            # ticket back for a better cause, say), re-queueing the solution
            # stage would ask for work that already exists.
            if str(data.get("solution") or "").strip():
                new_status = "solution-review"
            else:
                new_status = "cause-approved"
            log_line = "approved-cause" + ((": " + text) if text else "")

        elif action == "reject_cause":
            require_status(row, action, ("cause-review",))
            new_status = "new"
            log_line = "rejected-cause" + ((": " + text) if text else "")

        elif action == "approve_solution":
            require_status(row, action, ("solution-review",))
            new_status = "solution-approved"
            log_line = "approved-solution" + ((": " + text) if text else "")

        elif action == "reject_solution":
            require_status(row, action, ("solution-review",))
            new_status = "cause-approved"
            log_line = "rejected-solution" + ((": " + text) if text else "")

        elif action == "set_cause":
            require_open(row, action)
            if not text:
                raise ApiError(400, "bad_field", "set_cause needs text")
            data["cause"] = text
            new_status = "cause-review"
            log_line = "set-cause"

        elif action == "set_solution":
            require_open(row, action)
            if not text:
                raise ApiError(400, "bad_field", "set_solution needs text")
            data["solution"] = text
            new_status = "solution-review"
            log_line = "set-solution"

        elif action == "set_fix":
            require_open(row, action)
            if not text:
                raise ApiError(400, "bad_field", "set_fix needs text")
            proj = require_project(c, project)
            data["fix"] = text
            if body.get("deploy") is not None:
                data["deploy"] = validate_deploy(proj, str(body["deploy"]))
            elif not data.get("deploy"):
                kinds = project_json(proj)["deploy_kinds"]
                data["deploy"] = kinds[0]["name"] if kinds else "not-deployed"
            new_status = "fixed"
            log_line = "set-fix (deploy: %s)" % data.get("deploy", "")

        elif action == "set_qa":
            require_open(row, action)
            proj = project_json(require_project(c, project))
            if body.get("qa") is not None:
                data["qa"] = str(body["qa"])
            elif text:
                data["qa"] = text
            if body.get("qa_self") is not None:
                data["qa_self"] = str(body["qa_self"])
            qa_by = body.get("qa_by")
            if qa_by is not None:
                qa_by = str(qa_by)
                names = [k["name"] for k in proj["qa_kinds"]]
                if qa_by not in names:
                    raise ApiError(400, "bad_field",
                                   "qa_by must be one of %s" % (names,))
                data["qa_by"] = qa_by
            log_line = "set-qa" + ((" (%s)" % data.get("qa_by")) if data.get("qa_by") else "")
            if data.get("qa_by") == SELF_VERIFIED_KIND:
                # The reserved kind: the session verified it, nothing is left
                # for the human to try, so the ticket closes here.
                data["closed_from"] = status
                data["close_kind"] = "accepted"
                new_status = "closed"

        elif action == "working":
            # A long run refreshes this every few minutes. Appending a log line
            # each time would bury the real timeline under heartbeat noise, so
            # only a first mark (or one after the marker went stale) is logged.
            previous = data.get("working_at")
            fresh = isinstance(previous, (int, float)) and (now() - previous) < WORKING_TTL_S
            data["working_at"] = now()
            if not fresh:
                log_line = "working" + ((": " + text) if text else "")
            payload["refresh"] = bool(fresh)

        elif action == "qa_pass":
            require_status(row, action, ("fixed",))
            # qa_pass closes the ticket itself. There is no separate close call
            # after it; adding one would double-log the close.
            data["closed_from"] = status
            data["close_kind"] = "accepted"
            data["qa_result"] = "pass"
            new_status = "closed"
            log_line = "qa-pass" + ((": " + text) if text else "")

        elif action == "qa_fail":
            require_status(row, action, ("fixed", "closed"))
            rounds = data.setdefault("rounds", [])
            rounds.append({
                "n": len(rounds) + 1,
                "t": now_iso(),
                "reason": text,
                "cause": data.get("cause", ""),
                "solution": data.get("solution", ""),
                "fix": data.get("fix", ""),
                "deploy": data.get("deploy", ""),
                "qa": data.get("qa", ""),
                "qa_by": data.get("qa_by", ""),
                "log": list(data.get("log", [])),
                "notes": notes_for(c, tid, ROUND_NOTE_LIMIT),
            })
            # Wipe what the archive now owns, including the timeline: the next
            # round starts with a clean log, and the old one is readable in
            # rounds[]. Keeping both would duplicate every line forever.
            for field in ("cause", "solution", "fix", "deploy", "qa", "qa_self", "qa_by"):
                data.pop(field, None)
            data.pop("working_at", None)
            data["log"] = []
            data["qa_result"] = "fail"
            new_status = "new"
            log_line = "qa-fail (round %d)" % len(rounds)
            if text:
                log_line += ": " + text

        else:  # pragma: no cover - ALL_ACTIONS and the branches agree
            raise ApiError(400, "unknown_action", action)

        if log_line:
            log_add(data, who, log_line)
        # Moving a ticket to another status ends the current stage; a stale
        # claim left behind would block the session that picks the work up next.
        if new_status != status:
            c.execute("DELETE FROM claims WHERE ticket_id = ?", (tid,))
            data.pop("working_at", None)
        save_ticket(c, tid, new_status, data)

        payload["to"] = new_status
        payload["title"] = data.get("title", "")
        if text:
            payload["text"] = text[:400]
        seq = add_event(c, action, project, tid, payload, actionable)
        response = ticket_json(c.execute(
            "SELECT * FROM tickets WHERE id = ?", (tid,)).fetchone())
        response["_seq"] = seq
        return response, seq


def validate_deploy(proj_row, value):
    kinds = [k["name"] for k in project_json(proj_row)["deploy_kinds"]]
    if value not in kinds:
        raise ApiError(400, "bad_field", "deploy must be one of %s" % (kinds,))
    return value


def _act_create(c, body, who, actionable):
    proj = require_project(c, body.get("project"))
    key = proj["key"]
    text_body = str(body.get("body") or "")

    title = str(body.get("title") or "").strip()
    title_auto = False
    if not title:
        # Title is optional on purpose: a person dumping a paragraph and a
        # screenshot should not have to name the thing before it exists.
        title = derive_title(text_body)
        title_auto = True

    sev = str(body.get("sev") or "med")
    if sev not in SEVERITIES:
        raise ApiError(400, "bad_field", "sev must be one of %s" % (SEVERITIES,))

    # The type is chosen when the ticket is created and fixes its vocabulary for
    # the rest of its life. It is not derived later: the person filing knows
    # whether they are reporting a bug or asking for something new, and guessing
    # it from the text would be wrong exactly when it matters.
    ttype = validate_type(body.get("type"))

    # Id allocation lives in this transaction. Read next_id in one transaction
    # and insert in another and two concurrent creates collide on the same id.
    n = int(proj["next_id"] or 1)
    tid = "%s-%d" % (key, n)
    c.execute("UPDATE projects SET next_id = ? WHERE key = ?", (n + 1, key))

    data = {
        "title": title,
        "title_auto": title_auto,
        "body": text_body,
        "area": str(body.get("area") or ""),
        "sev": sev,
        "type": ttype,
        "created": now_iso(),
        "log": [],
    }
    if body.get("deploy") is not None:
        data["deploy"] = validate_deploy(proj, str(body["deploy"]))
    log_add(data, who, "created")
    c.execute('INSERT INTO tickets(id, project, "ord", status, data) VALUES(?,?,?,?,?)',
              (tid, key, n, "new", jdump(data)))
    payload = {"action": "create", "who": who, "to": "new", "title": title,
               "type": ttype}
    seq = add_event(c, "create", key, tid, payload, actionable)
    out = ticket_json(c.execute("SELECT * FROM tickets WHERE id = ?", (tid,)).fetchone())
    out["_seq"] = seq
    return out, seq


def _act_note(c, body, who, actionable, text):
    """A discussion note: project-scoped, optionally pinned to a ticket."""
    if not text:
        raise ApiError(400, "bad_field", "note needs text")
    ref = body.get("ref") or body.get("id")
    project = body.get("project")
    if ref:
        row = get_ticket(c, ref)
        project = row["project"]
    if not project:
        raise ApiError(400, "bad_field", "note needs a project or a ref")
    require_project(c, project)
    cur = c.execute(
        "INSERT INTO notes(t, who, text, ref, project) VALUES(?,?,?,?,?)",
        (now_iso(), who, text, ref, project))
    nid = cur.lastrowid
    seq = add_event(c, "note", project, ref,
                    {"action": "note", "who": who, "nid": nid, "text": text[:400]},
                    actionable)
    note = dict(c.execute("SELECT * FROM notes WHERE nid = ?", (nid,)).fetchone())
    if ref:
        out = ticket_json(c.execute("SELECT * FROM tickets WHERE id = ?", (ref,)).fetchone())
        out["_note"] = note
        out["_seq"] = seq
        return out, seq
    return {"note": note, "_seq": seq}, seq


# --------------------------------------------------------------------------
# Claims and presence
# --------------------------------------------------------------------------

def claim_take(body):
    tid = str(body.get("ticket_id") or "")
    stage = str(body.get("stage") or "")
    if not tid or not stage:
        raise ApiError(400, "bad_field", "ticket_id and stage are required")
    with write_tx() as c:
        row = get_ticket(c, tid)
        expected = QUEUE_STAGE.get(row["status"])
        if expected != stage:
            # Distinct from held_by_other on purpose. "Someone else has it" means
            # back off and retry later; "the ticket is not at this stage" means
            # re-read the ticket, because the work may have moved on or be done.
            raise ApiError(409, "stage_mismatch",
                           "ticket %s is %s (stage %s), not stage %s"
                           % (tid, row["status"], expected or "none", stage),
                           ticket_id=tid, status=row["status"],
                           expected_stage=expected)
        held = c.execute("SELECT * FROM claims WHERE ticket_id = ?", (tid,)).fetchone()
        if held is not None:
            if float(held["expires_at"] or 0) > now():
                raise ApiError(409, "held_by_other",
                               "another session holds %s" % tid,
                               ticket_id=tid, stage=held["stage"],
                               retry_after_s=int(max(1, held["expires_at"] - now())))
            c.execute("DELETE FROM claims WHERE ticket_id = ?", (tid,))
        claim_id = uuid.uuid4().hex
        c.execute("INSERT INTO claims(ticket_id, stage, claim_id, expires_at, renewals)"
                  " VALUES(?,?,?,?,0)", (tid, stage, claim_id, now() + CLAIM_TTL_S))
        seq = add_event(c, "claim", row["project"], tid,
                        {"action": "claim", "stage": stage}, False)
    ev_publish(seq)
    # TTL is relative seconds: a client with a skewed clock still backs off right.
    return {"claim_id": claim_id, "ttl_s": CLAIM_TTL_S, "ticket_id": tid, "stage": stage}


def claim_renew(body):
    claim_id = str(body.get("claim_id") or "")
    if not claim_id:
        raise ApiError(400, "bad_field", "claim_id is required")
    with write_tx() as c:
        row = c.execute("SELECT * FROM claims WHERE claim_id = ?", (claim_id,)).fetchone()
        if row is None or float(row["expires_at"] or 0) <= now():
            if row is not None:
                c.execute("DELETE FROM claims WHERE claim_id = ?", (claim_id,))
            # Losing a claim is not the same as never having had one, but from
            # the caller's side both mean the same thing: stop, re-read, re-claim.
            raise ApiError(409, "claim_lost", "claim %s is gone or expired" % claim_id)
        c.execute("UPDATE claims SET expires_at = ?, renewals = renewals + 1"
                  " WHERE claim_id = ?", (now() + CLAIM_TTL_S, claim_id))
        out = {"claim_id": claim_id, "ttl_s": CLAIM_TTL_S,
               "ticket_id": row["ticket_id"], "stage": row["stage"],
               "renewals": int(row["renewals"] or 0) + 1}
    return out


def claim_release(body):
    claim_id = str(body.get("claim_id") or "")
    outcome = str(body.get("outcome") or "done")
    if not claim_id:
        raise ApiError(400, "bad_field", "claim_id is required")
    seq = 0
    with write_tx() as c:
        row = c.execute("SELECT * FROM claims WHERE claim_id = ?", (claim_id,)).fetchone()
        if row is None:
            # Releasing an already-expired claim is normal, not an error: the
            # session did the right thing, it was just slow.
            return {"released": False, "outcome": outcome}
        ticket = c.execute("SELECT project FROM tickets WHERE id = ?",
                           (row["ticket_id"],)).fetchone()
        c.execute("DELETE FROM claims WHERE claim_id = ?", (claim_id,))
        seq = add_event(c, "claim_release", ticket["project"] if ticket else None,
                        row["ticket_id"],
                        {"action": "claim_release", "outcome": outcome,
                         "stage": row["stage"]}, False)
    ev_publish(seq)
    return {"released": True, "outcome": outcome, "ticket_id": row["ticket_id"]}


def live_claims():
    rows = conn().execute("SELECT * FROM claims WHERE expires_at > ?", (now(),)).fetchall()
    return [{"ticket_id": r["ticket_id"], "stage": r["stage"],
             "expires_in_s": int(max(0, r["expires_at"] - now())),
             "renewals": int(r["renewals"] or 0)} for r in rows]


def presence_ping(body):
    project = str(body.get("project") or "")
    label = str(body.get("session_label") or "")
    if not project or not label:
        raise ApiError(400, "bad_field", "project and session_label are required")
    seq = 0
    with write_tx() as c:
        require_project(c, project)
        row = c.execute("SELECT * FROM presence WHERE project = ? AND session_label = ?",
                        (project, label)).fetchone()
        fresh = row is not None and float(row["ts"] or 0) > now() - PRESENCE_TTL_S
        since = float(row["since"]) if (row is not None and fresh) else now()
        c.execute("INSERT INTO presence(project, session_label, ts, since)"
                  " VALUES(?,?,?,?) ON CONFLICT(project, session_label)"
                  " DO UPDATE SET ts = excluded.ts, since = excluded.since",
                  (project, label, now(), since))
        if not fresh:
            # Only a session appearing is worth an event. A heartbeat every
            # minute for every session would swamp the stream with rows that
            # say nothing changed.
            seq = add_event(c, "presence", project, None,
                            {"action": "presence", "session_label": label}, False)
    if seq:
        ev_publish(seq)
    return {"project": project, "session_label": label, "ttl_s": PRESENCE_TTL_S}


def live_presence():
    rows = conn().execute("SELECT * FROM presence WHERE ts > ?",
                          (now() - PRESENCE_TTL_S,)).fetchall()
    return [{"project": r["project"], "session_label": r["session_label"],
             "age_s": int(max(0, now() - r["ts"])),
             "since_s": int(max(0, now() - r["since"]))} for r in rows]


# --------------------------------------------------------------------------
# Knowledge
# --------------------------------------------------------------------------

def knowledge_get(project):
    if not project:
        rows = conn().execute("SELECT * FROM knowledge ORDER BY project").fetchall()
        return {"knowledge": [dict(r) for r in rows]}
    row = conn().execute("SELECT * FROM knowledge WHERE project = ?", (project,)).fetchone()
    if row is None:
        return {"project": project, "md": "", "synced_at": 0, "path": ""}
    return dict(row)


def knowledge_put(body):
    project = str(body.get("project") or "")
    if not project:
        raise ApiError(400, "bad_field", "project is required")
    md = str(body.get("md") or "")
    path = str(body.get("path") or "")
    with write_tx() as c:
        require_project(c, project)
        c.execute("INSERT INTO knowledge(project, md, synced_at, path) VALUES(?,?,?,?)"
                  " ON CONFLICT(project) DO UPDATE SET md = excluded.md,"
                  " synced_at = excluded.synced_at, path = excluded.path",
                  (project, md, now(), path))
        seq = add_event(c, "knowledge", project, None,
                        {"action": "knowledge", "bytes": len(md)}, False)
    ev_publish(seq)
    return {"project": project, "bytes": len(md), "synced_at": now()}


# --------------------------------------------------------------------------
# Read model
# --------------------------------------------------------------------------

def tickets_payload(project):
    c = conn()
    if project:
        trows = c.execute('SELECT * FROM tickets WHERE project = ? ORDER BY "ord"',
                          (project,)).fetchall()
        nrows = c.execute("SELECT * FROM notes WHERE project = ? ORDER BY nid DESC"
                          " LIMIT ?", (project, NOTE_LIMIT)).fetchall()
    else:
        trows = c.execute('SELECT * FROM tickets ORDER BY project, "ord"').fetchall()
        nrows = c.execute("SELECT * FROM notes ORDER BY nid DESC LIMIT ?",
                          (NOTE_LIMIT,)).fetchall()
    return {
        "tickets": [ticket_json(r) for r in trows],
        "notes": [dict(r) for r in reversed(nrows)],
        "projects": list_projects(),
        # mtime of the UI file, so a page that is already open can notice the
        # file changed on disk and reload itself instead of serving stale code.
        # Sent so the UI never hardcodes stage wording of its own: one source of
        # truth for what each type calls each step.
        "types": TYPE_LANES,
        "_ui": ui_mtime(),
        "_seq": ev_head(),
        "_now": now(),
        "presence": live_presence(),
        "claims": live_claims(),
        "_ttl": {"claim_s": CLAIM_TTL_S, "presence_s": PRESENCE_TTL_S,
                 "working_s": WORKING_TTL_S, "longpoll_s": LONGPOLL_S},
        "_config": {"human": CFG["human"], "board_title": CFG["board_title"]},
    }


def ui_mtime():
    try:
        return int(os.path.getmtime(STATE["ui_path"]))
    except OSError:
        return 0


def contract():
    """Machine-readable description of this API.

    A session can read this instead of guessing: it lists the statuses, which
    actions a human owns, and what the error codes mean.
    """
    return {
        "name": "gira",
        "version": 1,
        "schema_version": SCHEMA_VERSION,
        "human": CFG["human"],
        "doc": "/connect",
        "statuses": list(STATUSES),
        "queue_stages": dict(QUEUE_STAGE),
        "gates": {
            "human_only_actions": sorted(GATE_ACTIONS),
            "rule": "automation never crosses a gate; a stage posts its result "
                    "and stops. Gate actions are refused with 403 human_gate "
                    "when the author is not the board owner.",
        },
        "identifiers_are_never_translated": [
            "status values", "action names", "qa_by values", "deploy values",
            "timeline keywords in log[].what",
        ],
        "authorship": {
            "field": "who",
            "human_name": CFG["human"],
            "rule": "any who other than the human name is treated as automation; "
                    "automation writes never produce actionable events.",
        },
        "ttl_s": {
            "claim": CLAIM_TTL_S,
            "presence": PRESENCE_TTL_S,
            "working": WORKING_TTL_S,
            "longpoll": LONGPOLL_S,
        },
        "endpoints": [
            {"method": "GET", "path": "/api/tickets",
             "query": ["project"],
             "types": list(TICKET_TYPES),
            "returns": ["tickets", "notes", "projects", "types", "_ui", "presence",
                         "claims", "_ttl", "_config", "_seq"]},
            {"method": "GET", "path": "/api/projects"},
            {"method": "POST", "path": "/api/projects", "body": "project fields, upsert by key"},
            {"method": "GET", "path": "/api/contract"},
            {"method": "GET", "path": "/api/events",
             "query": ["since", "actionable", "project"],
             "note": "long-poll up to %d s; returns {events, seq}" % LONGPOLL_S},
            {"method": "POST", "path": "/api/claim", "body": ["ticket_id", "stage"]},
            {"method": "POST", "path": "/api/claim/renew", "body": ["claim_id"]},
            {"method": "POST", "path": "/api/claim/release", "body": ["claim_id", "outcome"]},
            {"method": "POST", "path": "/api/presence", "body": ["project", "session_label"]},
            {"method": "GET", "path": "/api/knowledge", "query": ["project"]},
            {"method": "POST", "path": "/api/knowledge", "body": ["project", "md", "path"]},
            {"method": "POST", "path": "/api/upload",
             "body": "raw image bytes with an image Content-Type",
             "limits": {"max_bytes": UPLOAD_MAX, "types": sorted(UPLOAD_TYPES)}},
            {"method": "GET", "path": "/img/<name>"},
            {"method": "POST", "path": "/api/tickets", "body": "action + fields"},
        ],
        "actions": {
            "create": {"fields": ["project", "body", "type?", "title?", "area?",
                                  "sev?", "who"],
                       "note": "title is optional; when absent it is derived from "
                               "the body and title_auto is set. type is one of "
                               "bug/feature/research (default bug) and fixes the "
                               "wording of every stage for this ticket; the "
                               "statuses and stage keys are identical for all "
                               "types. See the `types` map in /api/tickets for "
                               "what each type calls each step."},
            "edit": {"fields": ["id", "title?", "body?", "area?", "sev?", "deploy?", "who"],
                     "note": "an explicit title clears title_auto."},
            "delete": {"fields": ["id"], "note": "permanent; ids are never reused."},
            "comment": {"fields": ["id", "text", "who"]},
            "note": {"fields": ["project|ref", "text", "who"]},
            "poke": {"fields": ["id", "text?", "who"]},
            "shelve": {"fields": ["id", "text?"]},
            "unshelve": {"fields": ["id"]},
            "close": {"fields": ["id", "text?"],
                      "note": "records close_kind accepted vs no-fix."},
            "reopen": {"fields": ["id"], "note": "status only; keeps cause/solution/fix."},
            "approve_cause": {"human_only": True,
                              "note": "goes straight to solution-review when a "
                                      "solution already exists."},
            "reject_cause": {"human_only": True, "fields": ["id", "text?"]},
            "approve_solution": {"human_only": True},
            "reject_solution": {"human_only": True, "fields": ["id", "text?"]},
            "set_cause": {"fields": ["id", "text", "who"], "to": "cause-review"},
            "set_solution": {"fields": ["id", "text", "who"], "to": "solution-review"},
            "set_fix": {"fields": ["id", "text", "deploy?", "who"], "to": "fixed"},
            "set_qa": {"fields": ["id", "qa?", "qa_self?", "qa_by?", "who"],
                       "note": "qa_by %r closes the ticket." % SELF_VERIFIED_KIND},
            "working": {"fields": ["id", "who"],
                        "note": "heartbeat; refresh within the TTL does not log."},
            "qa_pass": {"human_only": True, "note": "closes the ticket itself."},
            "qa_fail": {"human_only": True,
                        "note": "archives the round into rounds[], wipes "
                                "cause/solution/fix/deploy/qa and the log, "
                                "resets status to new."},
        },
        "notifications": {
            "actionable_actions": sorted(ACTIONABLE_ACTIONS),
            "rule": "actionable = action is in the list AND the author is the "
                    "human. An AI is never woken by its own writes.",
        },
        "errors": {
            "held_by_other": "another session holds the claim; back off and retry",
            "stage_mismatch": "the ticket is not at that stage; re-read it",
            "claim_lost": "the claim expired or was released; re-claim",
            "human_gate": "that verdict belongs to the person running the board",
            "unknown_project": "no project with that key",
            "no_such_ticket": "no ticket with that id",
            "bad_field": "a field was missing or outside its allowed set",
        },
        "vocabularies": {
            "sev": list(SEVERITIES),
            "qa_kinds_default": DEFAULT_QA_KINDS,
            "deploy_kinds_default": DEFAULT_DEPLOY_KINDS,
            "reserved_qa_kind": SELF_VERIFIED_KIND,
            "lang": "mixed | en | other - governs prose only",
        },
    }


# --------------------------------------------------------------------------
# Uploads
# --------------------------------------------------------------------------

def store_upload(ctype, raw):
    ctype = (ctype or "").split(";")[0].strip().lower()
    if ctype not in UPLOAD_TYPES:
        raise ApiError(415, "bad_type",
                       "content-type must be one of %s" % sorted(UPLOAD_TYPES))
    if not raw:
        raise ApiError(400, "empty_body", "no bytes received")
    if len(raw) > UPLOAD_MAX:
        raise ApiError(413, "too_large", "limit is %d bytes" % UPLOAD_MAX)
    ext, magics = UPLOAD_TYPES[ctype]
    # Believe the bytes, not the header. Storing a file whose real format does
    # not match its declared type means serving it later under a lying type.
    if not any(raw.startswith(m) for m in magics):
        raise ApiError(400, "bad_image", "bytes do not match the declared type")
    # Content-addressed: the same image uploaded twice is stored once, and the
    # name can be cached forever because it can never mean different bytes.
    name = hashlib.sha256(raw).hexdigest()[:24] + ext
    path = os.path.join(STATE["img_dir"], name)
    if not os.path.exists(path):
        tmp = path + ".part"
        with open(tmp, "wb") as fh:
            fh.write(raw)
        os.replace(tmp, path)
    return {"name": name, "url": "/img/" + name, "bytes": len(raw)}


def read_image(name):
    if not IMG_NAME_RE.match(name or ""):
        raise ApiError(404, "no_such_image", "bad image name")
    path = os.path.join(STATE["img_dir"], name)
    # Names are validated above, but resolve anyway: one regex change away,
    # this is the difference between an image server and a file server.
    if os.path.dirname(os.path.abspath(path)) != os.path.abspath(STATE["img_dir"]):
        raise ApiError(404, "no_such_image", "bad image name")
    try:
        with open(path, "rb") as fh:
            raw = fh.read()
    except OSError:
        raise ApiError(404, "no_such_image", "no image %r" % name)
    ext = os.path.splitext(name)[1].lower()
    ctype = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
             ".gif": "image/gif", ".webp": "image/webp"}.get(ext, "application/octet-stream")
    return raw, ctype


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------

def _utf8_console():
    """Keep non-ASCII ticket text printable when output is redirected.

    Python only defaults stdout to UTF-8 on Windows when it is a real console; the
    moment output goes to a file or a pipe -- a scheduled task, a log capture -- it
    falls back to the ANSI code page and any non-ASCII title raises UnicodeEncodeError.
    """
    for stream in (sys.stdout, sys.stderr):
        if stream is None:
            continue
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, OSError, ValueError):
            pass


class Server(ThreadingHTTPServer):
    # SO_REUSEADDR does not mean the same thing on both platforms. On POSIX it lets
    # a restart rebind a port still in TIME_WAIT, which is what we want. On Windows
    # it permits binding a port another socket is actively LISTENING on: a second
    # board would start silently, share the database, and keep its own in-memory
    # event head -- so long-poll wake-ups published by one process would be invisible
    # to clients parked on the other, at random, depending on which socket won the
    # connection. Fail loudly there instead.
    allow_reuse_address = os.name != "nt"


class Handler(BaseHTTPRequestHandler):
    server_version = "TicketBoard/1.0"
    sys_version = ""
    protocol_version = "HTTP/1.1"

    # -- plumbing ---------------------------------------------------------

    def log_message(self, fmt, *args):
        if STATE.get("quiet"):
            return
        # send_response() calls this before writing a single response byte, so an
        # exception here kills every request. Under pythonw.exe -- which is how the
        # Windows setup runs the board so no console window lingers -- a GUI process
        # has no console and sys.stderr is None: writing to it would raise
        # AttributeError on every request and the board would look unreachable
        # while appearing to run fine.
        stream = sys.stderr
        if stream is None:
            return
        try:
            stream.write("%s %s\n" % (time.strftime("%H:%M:%S"), fmt % args))
        except (OSError, ValueError, UnicodeError):
            pass

    def _send(self, status, ctype, body, extra_headers=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for key, value in (extra_headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, obj, status=200):
        # ensure_ascii=False keeps non-English prose readable on the wire, and
        # no-store keeps a browser from showing a stale board after an action.
        self._send(status, "application/json; charset=utf-8",
                   jdump(obj), {"Cache-Control": "no-store"})

    def _error(self, err):
        self._json(err.payload(), err.status)

    def _body_bytes(self, limit):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            raise ApiError(400, "bad_length", "unreadable Content-Length")
        if length <= 0:
            return b""
        if length > limit:
            # Answering before the client has finished sending gives it a
            # broken pipe instead of the error message, so read the body off
            # the socket first. Past a sane bound that is not worth the wall
            # clock, and the connection is closed instead.
            self._drain(length)
            raise ApiError(413, "too_large", "limit is %d bytes" % limit)
        return self.rfile.read(length)

    def _drain(self, length):
        remaining = min(length, DRAIN_MAX)
        if remaining < length:
            self.close_connection = True
        while remaining > 0:
            chunk = self.rfile.read(min(65536, remaining))
            if not chunk:
                break
            remaining -= len(chunk)

    def _json_body(self):
        raw = self._body_bytes(JSON_MAX)
        if not raw:
            return {}
        try:
            data = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise ApiError(400, "bad_json", "body is not valid JSON")
        if not isinstance(data, dict):
            raise ApiError(400, "bad_json", "body must be a JSON object")
        return data

    def _origin(self):
        host = self.headers.get("Host") or "%s:%d" % (STATE["host"], STATE["port"])
        return "http://" + host

    # -- routes -----------------------------------------------------------

    def do_GET(self):
        try:
            self._route_get()
        except ApiError as err:
            self._error(err)
        except Exception as exc:  # pragma: no cover - last-resort guard
            self.log_message("error: %s", exc)
            self._json({"error": "server_error", "message": str(exc)}, 500)

    def do_HEAD(self):
        self.do_GET()

    def do_POST(self):
        try:
            self._route_post()
        except ApiError as err:
            self._error(err)
        except Exception as exc:  # pragma: no cover - last-resort guard
            self.log_message("error: %s", exc)
            self._json({"error": "server_error", "message": str(exc)}, 500)

    def _route_get(self):
        parsed = urlparse(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)

        def one(name, default=None):
            values = query.get(name)
            return values[0] if values else default

        if path in ("/", "/index.html", "/ui.html"):
            return self._serve_ui()
        if path == "/connect":
            return self._serve_connect()
        if path == "/api/tickets":
            return self._json(tickets_payload(one("project")))
        if path == "/api/projects":
            return self._json(list_projects())
        if path == "/api/contract":
            return self._json(contract())
        if path == "/api/knowledge":
            return self._json(knowledge_get(one("project")))
        if path == "/api/events":
            since_raw = one("since")
            # No cursor means "start from now": replaying the whole history to
            # a client that just connected is never what it wanted.
            since = ev_head() if since_raw is None else int_or(since_raw, 0)
            actionable_only = one("actionable") in ("1", "true", "yes")
            events, seq = wait_events(since, actionable_only, one("project"), LONGPOLL_S)
            return self._json({"events": events, "seq": seq})
        if path.startswith("/img/"):
            raw, ctype = read_image(unquote(path[len("/img/"):]))
            # Names are content hashes, so a cached copy can never go stale.
            return self._send(200, ctype, raw,
                              {"Cache-Control": "public, max-age=31536000, immutable"})
        if path == "/healthz":
            return self._json({"ok": True, "seq": ev_head()})
        raise ApiError(404, "not_found", "no route for %s" % path)

    def _route_post(self):
        path = urlparse(self.path).path
        if path == "/api/tickets":
            result, seq = do_action(self._json_body())
            # Publish after the commit: a poller woken by a write that later
            # rolls back would read state that never existed.
            ev_publish(seq)
            return self._json(result)
        if path == "/api/projects":
            return self._json(upsert_project(self._json_body()))
        if path == "/api/claim":
            return self._json(claim_take(self._json_body()))
        if path == "/api/claim/renew":
            return self._json(claim_renew(self._json_body()))
        if path == "/api/claim/release":
            return self._json(claim_release(self._json_body()))
        if path == "/api/presence":
            return self._json(presence_ping(self._json_body()))
        if path == "/api/knowledge":
            return self._json(knowledge_put(self._json_body()))
        if path == "/api/upload":
            raw = self._body_bytes(UPLOAD_MAX)
            return self._json(store_upload(self.headers.get("Content-Type"), raw))
        raise ApiError(404, "not_found", "no route for %s" % path)

    def _serve_ui(self):
        try:
            with open(STATE["ui_path"], "rb") as fh:
                raw = fh.read()
        except OSError:
            raise ApiError(404, "no_ui",
                           "ui.html not found next to board.py")
        return self._send(200, "text/html; charset=utf-8", raw,
                          {"Cache-Control": "no-store"})

    def _serve_connect(self):
        try:
            with open(STATE["connect_path"], "r", encoding="utf-8") as fh:
                text = fh.read()
        except OSError:
            raise ApiError(404, "no_connect_doc", "connect.md not found")
        # The document is written against the default origin; substituting the
        # one this request actually arrived on means the examples can be pasted
        # as-is whatever port the board was started on.
        text = text.replace("http://localhost:8080", self._origin())
        return self._send(200, "text/markdown; charset=utf-8", text,
                          {"Cache-Control": "no-store"})


def int_or(value, default):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


# --------------------------------------------------------------------------
# Config, demo data, startup
# --------------------------------------------------------------------------

def load_config(path):
    if os.path.exists(path):
        data = jload(open(path, "r", encoding="utf-8").read(), {}) or {}
        for key in ("human", "board_title"):
            if data.get(key):
                CFG[key] = str(data[key])
    else:
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(jdump(CFG) + "\n")


DEMO_KEY = "DEMO"


def load_sibling(name):
    """Import a module sitting next to board.py, by path rather than by name.

    Importing by path keeps the result independent of the working directory
    and of whatever else happens to be on sys.path under that name.
    """
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), name + ".py")
    if not os.path.exists(path):
        return None
    try:
        spec = importlib.util.spec_from_file_location(name, path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    except Exception as exc:
        print("could not load %s.py (%s)" % (name, exc))
        return None


def load_demo_data():
    """Seed sample data, but only into an empty database.

    Refusing to touch a database that already holds anything means --demo can
    sit in a shell alias with no risk of it stamping over real work.

    The repository ships a fuller demo in seed_demo.py; use it when it is
    there, and fall back to the small board below so that board.py on its own
    is still worth running. Returns a description of what was loaded, or None
    when nothing was.
    """
    c = conn()
    if c.execute("SELECT COUNT(*) AS n FROM projects").fetchone()["n"]:
        return None
    if c.execute("SELECT COUNT(*) AS n FROM tickets").fetchone()["n"]:
        return None
    module = load_sibling("seed_demo")
    if module is not None and all(hasattr(module, fn)
                                  for fn in ("connect", "build", "write")):
        # The seeder opens its own connection and wraps the whole load in one
        # transaction, so it is left to do that rather than being fed this
        # module's connection mid-flight.
        other = module.connect(STATE["db"])
        try:
            module.write(other, module.build(time.time(), CFG["human"]))
        finally:
            other.close()
        return "seed_demo.py"
    seed_demo_builtin()
    return "the built-in sample project %s" % DEMO_KEY


def seed_demo_builtin():
    """A small board that shows every status at least once."""
    upsert_project({
        "key": DEMO_KEY,
        "name": "Demo Project",
        "path": "./demo",
        "areas": ["api", "ui", "storage"],
        "notes": "Sample data loaded with --demo. Delete this project when done.",
        "lang": "en",
    })

    human = CFG["human"]
    agent = "demo-session"

    def create(body_text, area, sev, title=None):
        payload = {"action": "create", "project": DEMO_KEY, "body": body_text,
                   "area": area, "sev": sev, "who": human}
        if title:
            payload["title"] = title
        ticket, seq = do_action(payload)
        ev_publish(seq)
        return ticket["id"]

    def act(**kwargs):
        _, seq = do_action(kwargs)
        ev_publish(seq)

    # 1. Fresh report, no title given: the provisional title comes from the body.
    create("Upload fails silently when the file is larger than the limit. "
           "No error is shown, the dialog just closes.", "api", "high")

    # 2. Waiting at gate 1.
    t2 = create("Board does not refresh after another session posts a cause.",
                "ui", "med", title="Board misses live updates")
    act(action="working", id=t2, who=agent)
    act(action="set_cause", id=t2,
        text="The page polls once on load and never re-subscribes after the "
             "first response, so later events are dropped.", who=agent)

    # 3. Waiting at gate 2, with the cause already approved.
    t3 = create("Ticket ids skip numbers after two sessions create at once.",
                "storage", "high", title="Ticket ids skip numbers")
    act(action="set_cause", id=t3,
        text="Id allocation read next_id in one transaction and inserted in "
             "another, so concurrent creates raced.", who=agent)
    act(action="approve_cause", id=t3, who=human, text="Matches what I saw.")
    act(action="set_solution", id=t3,
        text="Allocate the id and insert the row inside one BEGIN IMMEDIATE "
             "transaction.", who=agent)

    # 4. Fixed and waiting for QA.
    t4 = create("Long polls block every other request while one is parked.",
                "api", "high", title="One poll blocks the server")
    act(action="set_cause", id=t4, text="The server was single-threaded.", who=agent)
    act(action="approve_cause", id=t4, who=human)
    act(action="set_solution", id=t4, text="Serve on a threading HTTP server.",
        who=agent)
    act(action="approve_solution", id=t4, who=human)
    act(action="set_fix", id=t4,
        text="Switched to ThreadingHTTPServer and gave each thread its own "
             "database connection.", deploy="deployed", who=agent)
    act(action="set_qa", id=t4, qa="Open two tabs and confirm both stay live.",
        qa_by="needs-your-try", who=agent)

    # 5. Closed after QA.
    t5 = create("Timestamps drift when a client sends its own clock value.",
                "storage", "low", title="Client clocks drift the timeline")
    act(action="set_cause", id=t5, text="Times were taken from the request body.",
        who=agent)
    act(action="approve_cause", id=t5, who=human)
    act(action="set_solution", id=t5, text="Stamp every write on the server.",
        who=agent)
    act(action="approve_solution", id=t5, who=human)
    act(action="set_fix", id=t5, text="Server clock only; clients send no times.",
        deploy="verified", who=agent)
    act(action="qa_pass", id=t5, who=human, text="Timeline reads correctly now.")

    # 6. Parked.
    t6 = create("Consider an export button for the closed list.", "ui", "low",
                title="Export the closed list")
    act(action="shelve", id=t6, who=human, text="Not now, revisit later.")

    # 7 and 8 sit in the two queue statuses that are not covered above, so a
    # connected session has something to claim at the solution and fix stages.
    t7 = create("Deleted tickets still show in the sidebar count.", "ui", "med",
                title="Sidebar count includes deleted tickets")
    act(action="set_cause", id=t7,
        text="The count is computed from a cached list that delete never "
             "invalidates.", who=agent)
    act(action="approve_cause", id=t7, who=human)

    t8 = create("Uploading the same screenshot twice stores it twice.",
                "storage", "low", title="Duplicate uploads stored twice")
    act(action="set_cause", id=t8, text="File names were random, not derived "
        "from the bytes.", who=agent)
    act(action="approve_cause", id=t8, who=human)
    act(action="set_solution", id=t8, text="Name each upload after a hash of "
        "its contents.", who=agent)
    act(action="approve_solution", id=t8, who=human)

    act(action="note", project=DEMO_KEY, text="Sample discussion note. Notes can "
        "hang off a ticket or off the project.", who=human)
    knowledge_put({"project": DEMO_KEY, "path": "./demo/KNOWLEDGE.md", "md":
                   "# Demo project knowledge\n\n"
                   "Sections a session should keep current after a deployment:\n\n"
                   "1. What the product is\n2. How it is built\n"
                   "3. What it does today\n4. Traps someone already hit\n"
                   "5. Anything else worth knowing\n"})


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Local, approval-gated Gira.")
    parser.add_argument("--port", type=int, default=8080,
                        help="TCP port to listen on (default 8080)")
    parser.add_argument("--host", default="127.0.0.1",
                        help="interface to bind (default 127.0.0.1, this machine "
                             "only; the board has no authentication, so binding "
                             "it wider exposes every ticket to the network)")
    parser.add_argument("--data-dir", default="./data",
                        help="where the database, images and config live")
    parser.add_argument("--db", default=None, help="database file (default <data-dir>/board.db)")
    parser.add_argument("--demo", action="store_true",
                        help="load sample data if the database is empty")
    parser.add_argument("--quiet", action="store_true", help="suppress request logs")
    args = parser.parse_args(argv)

    here = os.path.dirname(os.path.abspath(__file__))
    data_dir = os.path.abspath(args.data_dir)
    os.makedirs(data_dir, exist_ok=True)
    STATE["db"] = args.db or os.path.join(data_dir, "board.db")
    STATE["img_dir"] = os.path.join(data_dir, "img")
    os.makedirs(STATE["img_dir"], exist_ok=True)
    STATE["ui_path"] = os.path.join(here, "ui.html")
    STATE["connect_path"] = os.path.join(here, "connect.md")
    STATE["config_path"] = os.path.join(data_dir, "board.json")
    STATE["host"] = args.host
    STATE["port"] = args.port
    STATE["quiet"] = args.quiet

    load_config(STATE["config_path"])
    init_db()
    if args.demo:
        source = load_demo_data()
        if source:
            print("demo data loaded from %s" % source)
        else:
            print("database already has data - demo seed skipped")
    # After seeding, so the in-memory event head matches what is on disk. A
    # stale head would make the first poll replay the whole seeded history.
    ev_init()

    _utf8_console()
    httpd = Server((args.host, args.port), Handler)
    httpd.daemon_threads = True

    def shutdown(_signum, _frame):
        # Stop from a signal handler thread, not from inside serve_forever.
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    signal.signal(signal.SIGINT, shutdown)
    signal.signal(signal.SIGTERM, shutdown)

    print("Gira on http://%s:%d/  (db: %s)" % (args.host, args.port, STATE["db"]))
    print("connect doc: http://%s:%d/connect" % (args.host, args.port))
    try:
        httpd.serve_forever(poll_interval=0.5)
    finally:
        httpd.server_close()
        print("stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
