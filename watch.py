#!/usr/bin/env python3
"""Watch one project's event feed next to an interactive AI session.

Run this in a terminal beside the session that is working on a project:

    python3 watch.py --project ABC --label desk

It does three small things:

  * long-polls the board's event feed and prints one line per event that the
    session should react to - an approval, a rejection, a new report, a QA
    failure, a comment;
  * re-posts presence every few minutes, so the board (and any background
    worker) can see that a live session is attached to this project and stay
    out of its way;
  * says nothing at all about writes the session itself made, or about the
    board's own bookkeeping.

That last point is the one that matters. If a watcher echoed the session's own
writes, the session would react to its own output and keep going round in a
circle, which costs money and never converges. The server already marks which
events are worth acting on, and this script filters again on the client side:
one mislabelled event should be a missing line, never a loop.

Nothing here can approve anything. Approvals, rejections and QA are human
actions taken on the board itself.
"""

from __future__ import annotations

import argparse
import json
import socket
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import OrderedDict

# Event types that describe the board doing housekeeping rather than a person
# asking for something. Even if one of these arrived flagged as actionable, an
# interactive session has no useful response to it.
QUIET_TYPES = {
    "working", "claim", "claim_renew", "claim_release", "presence",
    "knowledge", "ui", "sync", "qa_pass", "close", "shelve", "delete",
}

# How each event type reads as a line of prose. Anything not listed is printed
# with its raw type, which is better than dropping an event we did not expect.
HEADLINES = {
    "create": "new ticket",
    "comment": "comment",
    "note": "note",
    "poke": "poke",
    "edit": "edited",
    "approve_cause": "cause APPROVED -> write the solution next",
    "reject_cause": "cause REJECTED -> read the reason and try again",
    "approve_solution": "solution APPROVED -> implement the fix next",
    "reject_solution": "solution REJECTED -> read the reason and rework it",
    "qa_fail": "QA FAILED -> back to new, previous round archived",
    "reopen": "reopened -> back to new",
    "unshelve": "unshelved -> back in the queue",
}

# Payload keys that may carry the human's own words, in order of preference.
TEXT_KEYS = ("text", "reason", "body", "comment", "title", "message")


class Down(Exception):
    """The board did not answer."""


def is_timeout(exc: BaseException) -> bool:
    if isinstance(exc, socket.timeout):
        return True
    return isinstance(getattr(exc, "reason", None), socket.timeout)


class Board:
    """Just enough HTTP for one long poll and one presence post."""

    def __init__(self, base: str, timeout: float = 15.0):
        self.base = base.rstrip("/")
        self.timeout = timeout
        self.down_since = 0.0
        self.attempts = 0

    def call(self, method, path, body=None, timeout=None, poll=False):
        url = self.base + path
        data = None
        headers = {"Accept": "application/json"}
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.timeout) as resp:
                raw = resp.read()
            self.note_up()
            return resp.status, decode(raw)
        except urllib.error.HTTPError as exc:
            self.note_up()
            return exc.code, decode(exc.read())
        except Exception as exc:
            if poll and is_timeout(exc):
                self.note_up()
                return 0, None
            self.note_down(exc)
            raise Down(str(exc))

    def note_down(self, exc):
        self.attempts += 1
        if not self.down_since:
            self.down_since = time.time()
            say("board at %s is not answering (%s); still watching" % (self.base, exc))

    def note_up(self):
        if self.down_since:
            say("board is back after %.0fs" % (time.time() - self.down_since))
        self.down_since = 0.0
        self.attempts = 0

    def backoff(self):
        time.sleep(min(60.0, 2.0 * (2 ** max(0, self.attempts - 1))))


def decode(raw):
    if not raw:
        return None
    try:
        return json.loads(raw.decode("utf-8", "replace"))
    except ValueError:
        return None


def as_dict(value):
    """Event payloads are stored as JSON text and may arrive either way."""
    if isinstance(value, dict):
        return value
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
        except ValueError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def rows(obj, *keys):
    if isinstance(obj, list):
        return obj
    if isinstance(obj, dict):
        for key in keys:
            if isinstance(obj.get(key), list):
                return obj[key]
    return []


def say(message: str) -> None:
    """Status line about the watcher itself, kept visually apart from events."""
    print("%s  ~ %s" % (time.strftime("%H:%M:%S"), message), flush=True)


def one_line(value, limit=140):
    text = " ".join(str(value or "").split())
    if len(text) > limit:
        text = text[:limit - 3] + "..."
    return text


class Dedup:
    """Suppress repeats of the same change.

    Two different things get deduplicated here. A sequence number can be seen
    twice if a poll is retried after a half-open connection, and one logical
    change can produce more than one event (an edit that also lands a comment,
    say). Announcing either twice would have the session redo work it already
    did, so both a seq set and a short-lived content signature are kept.
    """

    def __init__(self, window_s: float = 90.0, limit: int = 4096):
        self.window = window_s
        self.limit = limit
        self.seqs = OrderedDict()
        self.signatures = OrderedDict()

    def _trim(self, store):
        while len(store) > self.limit:
            store.popitem(last=False)

    def seen(self, seq, signature) -> bool:
        now = time.time()
        if seq:
            if seq in self.seqs:
                return True
            self.seqs[seq] = now
            self._trim(self.seqs)
        last = self.signatures.get(signature)
        if last is not None and now - last < self.window:
            self.signatures[signature] = now
            return True
        self.signatures[signature] = now
        self._trim(self.signatures)
        return False


def describe(event, payload) -> str:
    kind = str(event.get("type") or "event")
    head = HEADLINES.get(kind, kind)
    who = str(payload.get("who") or event.get("who") or "").strip()
    text = ""
    for key in TEXT_KEYS:
        if payload.get(key):
            text = one_line(payload[key])
            break
    line = head
    if who:
        # The author goes after the headline rather than inside it: the
        # headline often ends in an instruction, and a name wedged in front of
        # that reads as part of the instruction.
        line += "  [" + who + "]"
    if text:
        line += ": " + text
    return line


def relevant(event, payload, mine) -> bool:
    """Should this event reach the session?"""
    kind = str(event.get("type") or "")
    if kind in QUIET_TYPES:
        return False
    # The feed is requested with actionable=1, but the flag is re-checked here
    # when the server sends it: a session must never be woken by its own writes,
    # and this is the cheapest place to make that a second time true.
    if "actionable" in event and not event.get("actionable"):
        return False
    who = str(payload.get("who") or event.get("who") or "").strip().lower()
    if who and who in mine:
        return False
    return True


def max_seq(obj, current: int) -> int:
    best = current
    for event in rows(obj, "events", "rows", "items"):
        if isinstance(event, dict):
            try:
                seq = int(event.get("seq") or 0)
            except (TypeError, ValueError):
                continue
            best = max(best, seq)
    if isinstance(obj, dict):
        for key in ("seq", "_seq", "last_seq", "cursor", "until"):
            try:
                best = max(best, int(obj.get(key) or 0))
            except (TypeError, ValueError):
                pass
    return best


def head_seq(board: Board, project: str) -> int:
    """Current end of the feed, so a fresh watcher does not replay history.

    Read from the ticket snapshot, which reports the head sequence, rather than
    from the feed itself: asking the feed would either replay the backlog or
    park on a long poll before the first line is ever printed.
    """
    try:
        _, obj = board.call("GET", "/api/tickets?project=" + urllib.parse.quote(project))
    except Down:
        return 0
    return max_seq(obj, 0)


def _utf8_console():
    """Ticket titles and comments are arbitrary text and may be non-ASCII.

    Python only defaults stdout to UTF-8 on Windows when it is a real console. Piped
    or redirected -- which is how anyone runs a watcher alongside a session -- it
    falls back to the ANSI code page and the first non-ASCII title crashes the feed
    with UnicodeEncodeError.
    """
    for stream in (sys.stdout, sys.stderr):
        if stream is None:
            continue
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, OSError, ValueError):
            pass


def main(argv=None) -> int:
    _utf8_console()
    parser = argparse.ArgumentParser(
        description="Print board events for one project, for an interactive session")
    parser.add_argument("--project", required=True, help="project key to watch")
    parser.add_argument("--server", default="http://localhost:8080")
    parser.add_argument("--label", default="session",
                        help="presence label for this session (default: session)")
    parser.add_argument("--mine", action="append", default=[],
                        help="an author name whose writes should stay silent; "
                             "repeatable. The label is always included.")
    parser.add_argument("--since", type=int, default=-1,
                        help="start from this event seq; default is the current "
                             "end of the feed, 0 replays everything")
    parser.add_argument("--presence-s", type=float, default=240.0,
                        help="how often to re-post presence (TTL is 600s)")
    parser.add_argument("--poll-timeout-s", type=float, default=30.0)
    parser.add_argument("--no-presence", action="store_true",
                        help="watch without announcing this session")
    parser.add_argument("--bell", action="store_true",
                        help="ring the terminal bell on each printed event")
    parser.add_argument("--once", action="store_true",
                        help="print whatever is pending and exit")
    parser.add_argument("--all", action="store_true",
                        help="print every event, including your own writes and "
                             "the board's bookkeeping (for debugging)")
    args = parser.parse_args(argv)

    board = Board(args.server, timeout=15.0)
    mine = {args.label.strip().lower()}
    mine.update(m.strip().lower() for m in args.mine if m.strip())
    dedup = Dedup()

    cursor = args.since
    if cursor < 0:
        cursor = head_seq(board, args.project)

    say("watching project %s on %s from seq %d" % (args.project, board.base, cursor))
    say("approvals, rejections and QA stay with you; nothing here can cross a gate")

    presence_due = 0.0
    try:
        while True:
            if not args.no_presence and time.time() >= presence_due:
                try:
                    board.call("POST", "/api/presence",
                               {"project": args.project, "session_label": args.label})
                    presence_due = time.time() + args.presence_s
                except Down:
                    pass

            # The project filter is applied by the server as well as below:
            # without it the long poll wakes for every other project's traffic
            # and this loop spins for nothing.
            query = "/api/events?since=%d&project=%s" % (
                cursor, urllib.parse.quote(args.project))
            if not args.all:
                query += "&actionable=1"
            try:
                status, obj = board.call("GET", query,
                                         timeout=args.poll_timeout_s, poll=True)
            except Down:
                if args.once:
                    break
                board.backoff()
                continue
            if status == 0:
                if args.once:
                    break
                continue
            if status >= 300:
                say("event feed returned HTTP %s" % status)
                time.sleep(5)
                if args.once:
                    break
                continue

            events = rows(obj, "events", "rows", "items")
            cursor = max_seq(obj, cursor)
            for event in events:
                if not isinstance(event, dict):
                    continue
                project = event.get("project")
                if project and project != args.project:
                    continue
                payload = as_dict(event.get("payload"))
                if not args.all and not relevant(event, payload, mine):
                    continue
                try:
                    seq = int(event.get("seq") or 0)
                except (TypeError, ValueError):
                    seq = 0
                ticket = str(event.get("ticket_id") or "-")
                kind = str(event.get("type") or "event")
                signature = "|".join([kind, ticket,
                                      one_line(payload.get("who"), 40),
                                      one_line(_first_text(payload), 80)])
                if dedup.seen(seq, signature):
                    continue
                stamp = time.strftime("%H:%M:%S")
                bell = "\a" if args.bell else ""
                print("%s%s  %-10s %s" % (bell, stamp, ticket, describe(event, payload)),
                      flush=True)
            if args.once:
                break
    except KeyboardInterrupt:
        say("stopped")
    return 0


def _first_text(payload):
    for key in TEXT_KEYS:
        if payload.get(key):
            return payload[key]
    return ""


if __name__ == "__main__":
    sys.exit(main())
