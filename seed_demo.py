#!/usr/bin/env python3
"""Load an obviously fictional demo backlog into a board database.

Run this against an empty board to get one that already shows every state the
workflow can reach -- both approval gates, a ticket that failed QA and kept its
archived round, a shelved one, one parked on an external condition, several
closed, and a few discussion notes -- without clicking through the whole
lifecycle by hand.

    python3 seed_demo.py                      # writes ./data/board.db
    python3 seed_demo.py --db /path/board.db
    python3 seed_demo.py --force              # replace an existing demo
    python3 seed_demo.py --remove             # delete the demo, keep real work

The demo lives entirely in three project keys: MARS, GRN and CHEF. Every write
is scoped to those keys, so a board that already holds real work keeps it, and
--remove is a precise undo rather than "delete the database".

The content is deliberately silly. Demo data that looks like a plausible
backlog is a trap: somebody eventually treats it as real, or ships a screenshot
of it. A rocket aimed at the wrong planet is hard to mistake for your own work.

This script writes rows directly rather than posting to a running server, so it
can seed a board that has never been started. That puts it under an obligation:
the rows it writes must be indistinguishable from rows the server would have
written. In particular the timeline keywords in log[].what ("set-cause",
"approved-cause", ...) are identifiers the UI matches on, not prose, so they
are reproduced here exactly. If the server's vocabulary ever changes, this file
changes with it.
"""

import argparse
import json
import os
import sqlite3
import time

DEMO_KEYS = ("MARS", "GRN", "CHEF")

HOUR = 3600.0

# The author label for the automation side. Anything that is not the configured
# human name is treated as automation by the server, which is what keeps seeded
# AI writes from being counted as human approvals.
AI = "session"

# The reserved QA kind that closes a ticket by itself. Named here because the
# demo has to reproduce that closing behaviour rather than trigger it.
SELF_VERIFIED_KIND = "verified-myself"

WORKING_TTL_S = 300.0

# The server owns the schema. These statements are IF NOT EXISTS only so the
# seed can run before the server's first start (a fresh clone, no database file
# yet) without ever redefining a table the server already created.
SCHEMA = """
CREATE TABLE IF NOT EXISTS projects (
  key TEXT PRIMARY KEY, name TEXT, path TEXT, auto_run INT, notes TEXT,
  next_id INT, stage_timeout_min INT DEFAULT 45, archived INT, hidden INT,
  areas TEXT, qa_kinds TEXT, lang TEXT DEFAULT 'en', deploy_kinds TEXT,
  defer_to_interactive INT DEFAULT 1, created TEXT);
CREATE TABLE IF NOT EXISTS tickets (
  id TEXT PRIMARY KEY, project TEXT, "ord" INT, status TEXT, data TEXT);
CREATE TABLE IF NOT EXISTS notes (
  nid INTEGER PRIMARY KEY AUTOINCREMENT, t TEXT, who TEXT, text TEXT,
  ref TEXT, project TEXT);
CREATE TABLE IF NOT EXISTS events (
  seq INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, type TEXT, project TEXT,
  ticket_id TEXT, payload TEXT, actionable INT);
CREATE TABLE IF NOT EXISTS claims (
  ticket_id TEXT, stage TEXT, claim_id TEXT, expires_at REAL, renewals INT);
CREATE TABLE IF NOT EXISTS presence (
  project TEXT, session_label TEXT, ts REAL, since REAL,
  PRIMARY KEY (project, session_label));
CREATE TABLE IF NOT EXISTS knowledge (
  project TEXT PRIMARY KEY, md TEXT, synced_at REAL, path TEXT);
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
"""

# Must stay identical to DEFAULT_QA_KINDS in board.py. If they drift, a demo project
# and a real project show different tab names for the same three states, which makes
# the demo actively misleading about how the product behaves.
QA_KINDS_DEFAULT = [
    {"name": "verified-myself", "tab": "verified", "parked": False},
    {"name": "needs-your-try", "tab": "try", "parked": False},
    {"name": "needs-your-call", "tab": "call", "parked": False},
]

DEPLOY_KINDS_DEFAULT = [
    {"name": "not-deployed", "tone": "none"},
    {"name": "deployed", "tone": "doing"},
    {"name": "verified", "tone": "done"},
]


def stamp(epoch):
    """Server-local wall clock, second precision -- the same format the server
    writes into `created` and every log entry. `working_at` is the exception
    and stays epoch seconds, because the UI does arithmetic on it."""
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(epoch))


def human_name(db_path, override=None):
    """The one reserved identity on the board.

    The server treats any `who` other than this name as automation, so seeding
    human approvals under the wrong name would quietly file them as machine
    writes. The name lives in board.json next to the database, which is also
    where the server looks; if that file does not exist yet, the server's own
    default applies.
    """
    if override:
        return override
    cfg = os.path.join(os.path.dirname(os.path.abspath(db_path)), "board.json")
    try:
        with open(cfg, "r", encoding="utf-8") as fh:
            value = json.load(fh).get("human")
        if value:
            return str(value)
    except (OSError, ValueError):
        pass
    return "me"


class Ticket:
    """Builds one ticket by replaying the workflow that produced it.

    The methods mirror the API actions one for one, including their log
    keywords and their side effects. Writing the demo as a replay rather than
    as literal JSON means the status, the fields and the timeline cannot drift
    out of agreement with each other -- which is exactly the inconsistency that
    would make demo data useless for spotting a UI bug.
    """

    def __init__(self, board, project, number, title, body, area, sev, at,
                 who=None, title_auto=False, type="bug"):
        self.board = board
        self.id = "%s-%d" % (project, number)
        self.project = project
        self.ord = number
        self.status = "new"
        self.data = {
            "title": title,
            # Always present, true only when the title was derived from the
            # body because the reporter did not supply one. An explicit title
            # edit sets it back to false.
            "title_auto": bool(title_auto),
            "body": body,
            "area": area,
            "sev": sev,
            # The type fixes what every stage of this ticket is called. The demo
            # covers all three so the screenshots show each vocabulary.
            "type": type,
            "created": stamp(at),
            "log": [],
        }
        self._log(at, who or board.human, "created")
        self.board.event(at, "create", self.project, self.id,
                         {"action": "create", "who": who or board.human,
                          "to": "new", "title": title, "type": type})

    # -- primitives ---------------------------------------------------------

    def _log(self, at, who, what):
        self.data.setdefault("log", []).append(
            {"t": stamp(at), "who": who, "what": what})

    def _to(self, status, at, who, what, action):
        was = self.status
        self.status = status
        if what:
            self._log(at, who, what)
        self.board.event(at, action, self.project, self.id,
                         {"action": action, "who": who, "from": was,
                          "to": status})
        return self

    # -- stage results (automation side, never crosses a gate) --------------

    def set_cause(self, at, text, who=AI):
        self.data["cause"] = text
        return self._to("cause-review", at, who, "set-cause", "set_cause")

    def set_solution(self, at, text, who=AI):
        self.data["solution"] = text
        return self._to("solution-review", at, who, "set-solution",
                        "set_solution")

    def set_fix(self, at, text, deploy="not-deployed", who=AI):
        self.data["fix"] = text
        self.data["deploy"] = deploy
        return self._to("fixed", at, who, "set-fix (deploy: %s)" % deploy,
                        "set_fix")

    def set_qa(self, at, kind, text, self_check=None, who=AI):
        """Ask for a particular kind of human check.

        `qa_self` -- what the session checked itself -- is deliberately a
        different field from the human's verdict. Collapsing the two is how
        "I tested it" quietly becomes "it is tested".
        """
        self.data["qa"] = text
        if self_check:
            self.data["qa_self"] = self_check
        self.data["qa_by"] = kind
        if kind == SELF_VERIFIED_KIND:
            # The reserved kind: the session verified it and nothing is left
            # for the human to try, so the ticket closes here rather than
            # waiting in a review queue nobody needs to look at.
            self.data["closed_from"] = self.status
            self.data["close_kind"] = "accepted"
            return self._to("closed", at, who, "set-qa (%s)" % kind, "set_qa")
        self._log(at, who, "set-qa (%s)" % kind)
        self.board.event(at, "set_qa", self.project, self.id,
                         {"action": "set_qa", "who": who, "from": self.status,
                          "to": self.status, "qa_by": kind})
        return self

    def working(self, at, who=AI):
        # A long run refreshes this every few minutes; only a first mark, or
        # one taken after the marker went stale, is worth a log line.
        previous = self.data.get("working_at")
        fresh = (isinstance(previous, (int, float))
                 and (at - previous) < WORKING_TTL_S)
        self.data["working_at"] = float(at)
        if not fresh:
            self._log(at, who, "working")
        self.board.event(at, "working", self.project, self.id,
                         {"action": "working", "who": who,
                          "from": self.status, "to": self.status,
                          "refresh": bool(fresh)})
        return self

    def comment(self, at, text, who=None):
        who = who or self.board.human
        self._log(at, who, "comment: " + text)
        self.board.event(at, "comment", self.project, self.id,
                         {"action": "comment", "who": who,
                          "from": self.status, "to": self.status})
        return self

    # -- gates (human only) -------------------------------------------------

    def approve_cause(self, at, who=None):
        who = who or self.board.human
        # A solution already on file means the cause was revisited mid-flight,
        # so approving it lands the ticket back at the second gate rather than
        # sending a session off to write a solution that already exists.
        nxt = "solution-review" if self.data.get("solution") else "cause-approved"
        return self._to(nxt, at, who, "approved-cause", "approve_cause")

    def approve_solution(self, at, who=None):
        who = who or self.board.human
        return self._to("solution-approved", at, who, "approved-solution",
                        "approve_solution")

    def qa_pass(self, at, text=None, who=None):
        who = who or self.board.human
        # qa_pass closes the ticket itself. There is no separate close call
        # after it; adding one would double-log the close.
        self.data["closed_from"] = self.status
        self.data["close_kind"] = "accepted"
        self.data["qa_result"] = "pass"
        line = "qa-pass" + ((": " + text) if text else "")
        return self._to("closed", at, who, line, "qa_pass")

    def qa_fail(self, at, reason, who=None):
        """Archive the attempt, then hand the ticket back as fresh work.

        The archive is the point. Without it the next attempt starts blind and
        the board loses the record of what was already ruled out. This is the
        difference between qa_fail and reopen -- reopen only moves the status,
        deliberately, for when the work was fine and the ticket simply came
        back.
        """
        who = who or self.board.human
        rounds = self.data.setdefault("rounds", [])
        rounds.append({
            "n": len(rounds) + 1,
            "t": stamp(at),
            "reason": reason,
            "cause": self.data.get("cause", ""),
            "solution": self.data.get("solution", ""),
            "fix": self.data.get("fix", ""),
            "deploy": self.data.get("deploy", ""),
            "qa": self.data.get("qa", ""),
            "qa_by": self.data.get("qa_by", ""),
            "log": list(self.data.get("log", [])),
            "notes": self.board.notes_for(self.id),
        })
        # Wipe what the archive now owns, including the timeline: the next
        # round starts with a clean log and the old one stays readable in
        # rounds[]. Keeping both would duplicate every line forever.
        for field in ("cause", "solution", "fix", "deploy", "qa", "qa_self",
                      "qa_by"):
            self.data.pop(field, None)
        self.data.pop("working_at", None)
        self.data["log"] = []
        self.data["qa_result"] = "fail"
        line = "qa-fail (round %d)" % len(rounds)
        if reason:
            line += ": " + reason
        return self._to("new", at, who, line, "qa_fail")

    # -- other human actions ------------------------------------------------

    def shelve(self, at, why, who=None):
        who = who or self.board.human
        self.data["shelved_from"] = self.status
        line = "shelved" + ((": " + why) if why else "")
        return self._to("shelved", at, who, line, "shelve")

    def close(self, at, why, who=None):
        # Remember where the close came from. A ticket closed out of "fixed"
        # was accepted; one closed out of anything earlier was abandoned, and
        # counting the two together turns "how much did we actually fix" into a
        # number that only ever flatters us.
        who = who or self.board.human
        self.data["closed_from"] = self.status
        self.data["close_kind"] = ("accepted" if self.status == "fixed"
                                   else "no-fix")
        line = "closed: " + (why or self.data["close_kind"])
        return self._to("closed", at, who, line, "close")


class Board:
    """Collects everything the seed will write, then writes it in one go."""

    def __init__(self, now, human):
        self.now = now
        self.human = human
        self.projects = []
        self.tickets = []
        self.notes = []
        self.events = []
        self.knowledge = []

    def ago(self, hours):
        return self.now - hours * HOUR

    def project(self, key, name, path, notes, areas, next_id,
                qa_kinds=None, deploy_kinds=None, created_hours_ago=240):
        self.projects.append({
            "key": key,
            "name": name,
            "path": path,
            # auto_run stays off for demo data on purpose: a background worker
            # pointed at this board should not start "fixing" a fictional
            # rocket. Turn it on per project once real work is on the board.
            "auto_run": 0,
            "notes": notes,
            "next_id": next_id,
            "stage_timeout_min": 45,
            "archived": 0,
            "hidden": 0,
            "areas": areas,
            "qa_kinds": qa_kinds or QA_KINDS_DEFAULT,
            "lang": "en",
            "deploy_kinds": deploy_kinds or DEPLOY_KINDS_DEFAULT,
            "defer_to_interactive": 1,
            "created": stamp(self.ago(created_hours_ago)),
        })

    def ticket(self, *args, **kwargs):
        t = Ticket(self, *args, **kwargs)
        self.tickets.append(t)
        return t

    def note(self, at, text, project, ref=None, who=None):
        who = who or self.human
        # nid is filled in once every note is known, so that the ids match the
        # order they are inserted in.
        self.notes.append({"nid": None, "t": stamp(at), "who": who,
                           "text": text, "ref": ref, "project": project,
                           "_at": at})
        # Only a human's note is a question waiting for an answer; a session's
        # note is the answer. Waking a session on its own note is how a session
        # ends up talking to itself.
        self.event(at, "note", project, ref,
                   {"action": "note", "who": who, "ref": ref})

    def notes_for(self, ticket_id):
        # References, not copies: an archived round holds the same dicts, so
        # the nid assigned later shows up in the archive too.
        return [n for n in self.notes if n["ref"] == ticket_id]

    def event(self, at, type_, project, ticket_id, payload):
        # Seeded history is a replay of things that already happened, so
        # nothing here is marked actionable: a session connecting for the first
        # time should not wake to a backlog of notifications about a demo. Poke
        # a ticket from the UI to watch a real actionable event go out.
        self.events.append({
            "ts": float(at),
            "type": type_,
            "project": project,
            "ticket_id": ticket_id,
            "payload": json.dumps(payload, ensure_ascii=False),
            "actionable": 0,
        })

    def knowledge_doc(self, project, md, path=None):
        self.knowledge.append({"project": project, "md": md,
                               "synced_at": self.ago(30), "path": path})

    def finalize(self):
        """Put notes in time order and give them their ids.

        Notes are written in whatever order the story below tells them, but nid
        is an autoincrementing column that the UI reads as chronological order,
        so the two have to be reconciled before anything is inserted.
        """
        self.notes.sort(key=lambda n: n["_at"])
        for i, note in enumerate(self.notes, start=1):
            note["nid"] = i
        for note in self.notes:
            note.pop("_at", None)
        self.events.sort(key=lambda e: e["ts"])
        return self


# ---------------------------------------------------------------------------
# The demo content itself.
# ---------------------------------------------------------------------------

def build(now, human):
    b = Board(now, human)
    ago = b.ago

    # -- projects -----------------------------------------------------------

    b.project(
        "MARS", "Mars Rocket", "./demo/mars-rocket",
        "Send a rocket to Mars. Ideally to Mars specifically.",
        ["guidance", "fuel", "telemetry", "launch-pad"],
        next_id=7,
    )
    b.project(
        "GRN", "Greenhouse", "./demo/greenhouse",
        "Automated balcony watering. Two pots, one pump, strong opinions.",
        ["pump", "sensors", "scheduler", "enclosure"],
        next_id=6,
        # A fourth QA kind the human cannot check on demand: the weather does
        # not care about anyone's queue. Parked kinds drop out of the
        # needs-review filter so they stop nagging, and get their own tab.
        qa_kinds=QA_KINDS_DEFAULT + [
            {"name": "wait-for-rain", "tab": "Waiting on weather",
             "parked": True},
        ],
    )
    b.project(
        "CHEF", "Recipe Bot", "./demo/recipe-bot",
        "Suggests dinner from whatever is in the fridge.",
        ["parser", "suggester", "pantry", "web"],
        next_id=4,
    )

    # -- MARS ---------------------------------------------------------------

    # Gate 1: the analysis is written and nobody has agreed with it yet.
    m1 = b.ticket("MARS", 1, "Rocket aims at the Moon instead of Mars",
                  "Ran the simulator with target=Mars. The trajectory preview "
                  "draws a lovely arc to the Moon. The Moon is a fine "
                  "destination but it is not the one on the mission patch.",
                  "guidance", "high", ago(30))
    m1.set_cause(ago(26),
                 "The destination lookup uses a row index into a table that is "
                 "sorted by name. Mars used to be row 2. Adding Jupiter pushed "
                 "it to row 3, and row 2 is now the Moon. Nothing checks that "
                 "the body we resolved is the body that was asked for.")

    # Filed without a title, so one was derived from the first line of the body
    # and title_auto is set.
    b.ticket("MARS", 2, "Countdown skips the number two",
             "Countdown skips the number two.\n\n"
             "It reads ten, nine, eight ... three, one, liftoff. Cosmetic, but "
             "the flight director flinches every time.",
             "launch-pad", "low", ago(21), title_auto=True)

    # In the queue for the solution stage.
    m3 = b.ticket("MARS", 3, "Fuel gauge reads in bananas",
                  "The gauge says 412 bananas remaining. The crew would prefer "
                  "litres, or at least a unit with a defined mass.",
                  "fuel", "med", ago(50))
    m3.set_cause(ago(46),
                 "The units module falls back to the first entry of the UNITS "
                 "mapping when the configured unit is missing. Iteration order "
                 "put a joke unit from an old demo first.")
    m3.approve_cause(ago(44))

    # Failed QA once, so it carries an archived round and is fresh work again.
    m4 = b.ticket("MARS", 4, "Telemetry drops out every 90 seconds",
                  "Ground station loses the stream for about two seconds, "
                  "every ninety seconds, like clockwork.",
                  "telemetry", "high", ago(96))
    m4.set_cause(ago(92),
                 "The send buffer is flushed on a 90-second timer while the "
                 "socket is still draining, so a partial frame goes out and "
                 "the decoder resynchronises.")
    m4.approve_cause(ago(90))
    m4.set_solution(ago(88),
                    "Flush on drain completion instead of on the timer, and "
                    "drop the timer entirely.")
    m4.approve_solution(ago(86))
    m4.set_fix(ago(84), "Moved the flush into the drain callback and removed "
                        "the periodic flush.", deploy="deployed")
    m4.set_qa(ago(83), "needs-your-try",
              "Watch the ground station for five minutes and see if it still "
              "drops.")
    b.note(ago(80),
           "Ninety-one seconds is suspiciously close to ninety. Check the "
           "retry backoff before you touch the buffer again.", "MARS", "MARS-4")
    m4.qa_fail(ago(78),
               "Still drops out, now every 91 seconds. The timer was not the "
               "cause, or not the only one.")

    # Closed by the reserved QA kind: the session verified it, so there was
    # nothing left for a human to try.
    m5 = b.ticket("MARS", 5, "Add a large red button that does nothing",
                  "Morale request. It must click satisfyingly. It must not be "
                  "wired to anything that moves.",
                  "launch-pad", "low", ago(140), type="feature")
    m5.set_cause(ago(138), "There is no button.")
    m5.approve_cause(ago(137))
    m5.set_solution(ago(136),
                    "Add a button to the console panel. Wire it to a counter "
                    "so pressing it is recorded and nothing else happens.")
    m5.approve_solution(ago(135))
    m5.set_fix(ago(133), "Button added. Press count exposed on the telemetry "
                         "page next to the real numbers.", deploy="verified")
    m5.set_qa(ago(132), "verified-myself",
              "Pressed it forty times in the simulator. Nothing launched. "
              "Counter reads forty.")

    # Shelved: real, agreed, and not now.
    m6 = b.ticket("MARS", 6, "Paint racing stripes on the first stage",
                  "Purely aerodynamic, obviously.",
                  "launch-pad", "low", ago(120), type="feature")
    m6.shelve(ago(118), "after the first successful launch")

    # -- GRN ----------------------------------------------------------------

    # Gate 2: a solution is on the table, waiting for a human to agree.
    g1 = b.ticket("GRN", 1, "Pump runs at 3 a.m. and wakes the neighbours",
                  "Watering at 3 a.m. was meant to be the quiet hour. It is "
                  "not a quiet hour for anyone within two floors.",
                  "pump", "med", ago(34))
    g1.set_cause(ago(31),
                 "The schedule is stored in UTC but rendered in local time, so "
                 "the quiet-hours window is checked against a different clock "
                 "than the one that fires the pump.")
    g1.approve_cause(ago(30))
    g1.set_solution(ago(28),
                    "Store the schedule with an explicit zone, compare in one "
                    "zone only, and add a curfew the scheduler cannot cross "
                    "even if the schedule says otherwise. The curfew is the "
                    "part that survives the next timezone mistake.")
    b.note(ago(27),
           "Two options were on the table: move the window, or add the curfew. "
           "The curfew is the smaller change and fails safe.",
           "GRN", "GRN-1", who=AI)

    # Approved and being worked on right now: the marker is fresh.
    g2 = b.ticket("GRN", 2, "Moisture sensor reports desert during monsoon",
                  "Sensor 2 reads bone dry while water is visibly running out "
                  "of the pot. Sensor 1 agrees with reality.",
                  "sensors", "med", ago(12))
    g2.set_cause(ago(9),
                 "Sensor 2 shares an analogue reference with the pump relay. "
                 "When the relay coil energises the reading collapses, and the "
                 "scheduler happens to sample inside the pump window.")
    g2.approve_cause(ago(8))
    g2.set_solution(ago(7),
                    "Sample only while the relay is open, take the median of "
                    "five reads, and flag any sensor that moves more than 30 "
                    "points between consecutive samples.")
    g2.approve_solution(ago(6))
    g2.working(now - 90)  # inside the freshness window: shows as in progress

    # Fixed, but the human cannot check it until the weather cooperates.
    g3 = b.ticket("GRN", 3, "Skip watering when rain is forecast",
                  "Watering the pots an hour before a thunderstorm wastes a "
                  "tank, and the basil hates it.",
                  "scheduler", "low", ago(200), type="feature")
    g3.set_cause(ago(196), "The scheduler has no weather input at all.")
    g3.approve_cause(ago(195))
    g3.set_solution(ago(193),
                    "Read the forecast from the weather service already "
                    "running on this machine; skip a cycle when rain "
                    "probability for the next six hours is above 60 percent, "
                    "and log the skip so a dry pot has an explanation.")
    g3.approve_solution(ago(192))
    g3.set_fix(ago(188), "Scheduler consults the forecast and logs every skip "
                         "with the probability that caused it.",
               deploy="deployed")
    g3.set_qa(ago(186), "wait-for-rain",
              "Nothing to check until it rains. Forecast says Thursday.",
              self_check="Replayed last month's forecasts against the "
                         "scheduler: 6 skips, all on days it actually rained.")

    # Closed after a human actually tried it.
    g4 = b.ticket("GRN", 4, "Basil pot gets watered twice",
                  "One cycle, two pours, one very smug basil plant.",
                  "pump", "med", ago(300))
    g4.set_cause(ago(297),
                 "The pot list is read once per zone and the basil pot is in "
                 "two zones, so it is visited twice per cycle.")
    g4.approve_cause(ago(296))
    g4.set_solution(ago(294), "De-duplicate pots per cycle by id, not by zone.")
    g4.approve_solution(ago(293))
    g4.set_fix(ago(290), "Cycle now builds a set of pot ids before pouring.",
               deploy="verified")
    g4.set_qa(ago(289), "needs-your-try",
              "Watch one full cycle and count the pours.")
    g4.qa_pass(ago(280), "Watched a cycle. One pour per pot.")

    # Closed without a fix: it stopped being a software problem.
    g5 = b.ticket("GRN", 5, "Enclosure lid squeaks",
                  "Every time the lid opens the whole balcony hears about it.",
                  "enclosure", "low", ago(260), type="research")
    g5.close(ago(250), "a drop of oil solved it in the physical world")

    # -- CHEF ---------------------------------------------------------------

    b.ticket("CHEF", 1, "Every recipe suggests pineapple",
             "Asked for beef stew, got pineapple. Asked for porridge, got "
             "pineapple. Asked for pineapple, got two pineapples.",
             "suggester", "med", ago(5), type="research")
    b.note(ago(4),
           "Please do not fix this by deleting pineapple from the database. It "
           "is a legitimate fruit and I want it back one day.",
           "CHEF", "CHEF-1")
    b.note(ago(3.5),
           "Understood. Looking at the ranking weights rather than the "
           "ingredient list.", "CHEF", "CHEF-1", who=AI)

    # Fixed and waiting on a decision only the human can make.
    c2 = b.ticket("CHEF", 2, "One clove of garlic parsed as one kilogram",
                  "The shopping list came back with 1 kg of garlic. "
                  "Flattering, but wrong.",
                  "parser", "high", ago(60))
    c2.set_cause(ago(57),
                 "Quantities are parsed as number plus unit, and an unknown "
                 "unit falls back to kilograms. Clove is not in the unit "
                 "table, so it silently becomes the heaviest possible "
                 "reading.")
    c2.approve_cause(ago(56))
    c2.set_solution(ago(54),
                    "Add a piece-count unit class, put clove, sprig and knob "
                    "in it, and make an unknown unit an explicit parse failure "
                    "rather than a default. A wrong answer is worse than a "
                    "question.")
    c2.approve_solution(ago(53))
    c2.set_fix(ago(50), "Piece-count units added; unknown units now surface as "
                        "a parse warning on the shopping list.",
               deploy="deployed")
    c2.set_qa(ago(48), "needs-your-call",
              "Your call whether a knob of butter should be 15 g or stay "
              "unparsed and ask.",
              self_check="Parsed 200 lines of recipe text: no quantity off by "
                         "more than a rounding step, 3 unknown units surfaced "
                         "as warnings.")
    c2.comment(ago(20),
               "Leaning towards 15 g with a warning. Will decide at the "
               "weekend.")

    c3 = b.ticket("CHEF", 3, "Convert cups to grams for dry ingredients",
                  "A cup of flour and a cup of sugar are not the same amount "
                  "of anything except cup.",
                  "parser", "low", ago(400), type="feature")
    c3.set_cause(ago(396), "Volume units are converted with one density for "
                           "every ingredient.")
    c3.approve_cause(ago(395))
    c3.set_solution(ago(393),
                    "Keep a small density table for the dry ingredients we see "
                    "most, and fall back to volume with a note when the "
                    "ingredient is unknown.")
    c3.approve_solution(ago(392))
    c3.set_fix(ago(388), "Density table added for 24 dry ingredients.",
               deploy="verified")
    c3.set_qa(ago(387), "needs-your-call",
              "Flour is the one worth checking on a kitchen scale.")
    c3.qa_pass(ago(380), "Weighed a cup of flour. Within four grams.")

    # -- project-level discussion, not attached to any ticket ---------------

    b.note(ago(64),
           "The balcony has no power outlet on the left side, so anything new "
           "has to run off the existing rail.", "GRN")
    b.note(ago(150),
           "The mission patch is already printed. The destination is not "
           "negotiable.", "MARS")

    # -- knowledge ----------------------------------------------------------

    b.knowledge_doc("MARS", MARS_KNOWLEDGE)
    b.knowledge_doc("GRN", GRN_KNOWLEDGE)

    return b.finalize()


MARS_KNOWLEDGE = """# Mars Rocket

## What it is
A simulator for a rocket that goes to Mars. It has never been to Mars.

## Layout
- guidance: destination lookup and trajectory planning
- fuel: tank model and the gauge
- telemetry: the downlink and the ground-station decoder
- launch-pad: everything the crew touches before liftoff

## Things already learned
- Destinations are looked up by name, never by row index. The table is sorted
  for display and that sort order has changed twice.
- The telemetry decoder resynchronises silently on a bad frame, so a framing
  bug looks like a network problem for as long as you let it.
"""

GRN_KNOWLEDGE = """# Greenhouse

## What it is
Two pots, one pump, one small board on the balcony.

## Layout
- pump: relay control and the pour cycle
- sensors: moisture reads and their calibration
- scheduler: when to water, and when not to
- enclosure: the physical box

## Things already learned
- Schedules are compared in exactly one timezone. Mixing stored UTC with
  rendered local time is what put the pump on the 3 a.m. shift.
- The analogue reference is shared with the relay, so never trust a sensor
  read taken while the pump is running.
"""


# ---------------------------------------------------------------------------
# Writing it out.
# ---------------------------------------------------------------------------

def connect(path):
    # isolation_level=None turns off the driver's implicit transaction
    # handling, so the BEGIN IMMEDIATE below is the only transaction in play
    # and its boundaries are exactly where the code says they are.
    con = sqlite3.connect(path, timeout=15, isolation_level=None)
    # WAL so a reader (the server, a browser poll) is not blocked by this
    # write, and a busy timeout so a concurrent writer waits instead of
    # failing instantly.
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA busy_timeout=15000")
    return con


def demo_rows_present(con):
    q = ",".join("?" * len(DEMO_KEYS))
    projects = con.execute(
        "SELECT COUNT(*) FROM projects WHERE key IN (%s)" % q, DEMO_KEYS
    ).fetchone()[0]
    tickets = con.execute(
        "SELECT COUNT(*) FROM tickets WHERE project IN (%s)" % q, DEMO_KEYS
    ).fetchone()[0]
    return projects, tickets


def wipe_demo(con):
    """Remove only the demo's own rows. Anything under another project key is
    somebody's real work and is never touched here."""
    q = ",".join("?" * len(DEMO_KEYS))
    ids = [r[0] for r in con.execute(
        "SELECT id FROM tickets WHERE project IN (%s)" % q, DEMO_KEYS)]
    for table, col in (("tickets", "project"), ("notes", "project"),
                       ("events", "project"), ("presence", "project"),
                       ("knowledge", "project"), ("projects", "key")):
        con.execute("DELETE FROM %s WHERE %s IN (%s)" % (table, col, q),
                    DEMO_KEYS)
    for tid in ids:
        con.execute("DELETE FROM claims WHERE ticket_id = ?", (tid,))
    return len(ids)


def write(con, board):
    # One BEGIN IMMEDIATE for the whole seed. The lock is taken up front, so a
    # server that starts mid-seed either waits or fails cleanly -- it can never
    # read a half-populated board, and no other writer can interleave between
    # the project rows and the tickets that reference them.
    con.execute("BEGIN IMMEDIATE")
    try:
        for p in board.projects:
            con.execute(
                "INSERT INTO projects (key, name, path, auto_run, notes, "
                "next_id, stage_timeout_min, archived, hidden, areas, "
                "qa_kinds, lang, deploy_kinds, defer_to_interactive, created) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (p["key"], p["name"], p["path"], p["auto_run"], p["notes"],
                 p["next_id"], p["stage_timeout_min"], p["archived"],
                 p["hidden"],
                 json.dumps(p["areas"], ensure_ascii=False),
                 json.dumps(p["qa_kinds"], ensure_ascii=False),
                 p["lang"],
                 json.dumps(p["deploy_kinds"], ensure_ascii=False),
                 p["defer_to_interactive"], p["created"]))

        for t in board.tickets:
            con.execute(
                'INSERT INTO tickets (id, project, "ord", status, data) '
                "VALUES (?,?,?,?,?)",
                (t.id, t.project, t.ord, t.status,
                 json.dumps(t.data, ensure_ascii=False)))

        # nid and seq are written explicitly or in time order: seq is the
        # ordering authority for the event feed, and a feed whose sequence
        # disagrees with its own timestamps is worse than no feed at all.
        for n in board.notes:
            con.execute(
                "INSERT INTO notes (nid, t, who, text, ref, project) "
                "VALUES (?,?,?,?,?,?)",
                (n["nid"], n["t"], n["who"], n["text"], n["ref"],
                 n["project"]))

        for e in board.events:
            con.execute(
                "INSERT INTO events (ts, type, project, ticket_id, payload, "
                "actionable) VALUES (?,?,?,?,?,?)",
                (e["ts"], e["type"], e["project"], e["ticket_id"],
                 e["payload"], e["actionable"]))

        for k in board.knowledge:
            con.execute(
                "INSERT OR REPLACE INTO knowledge (project, md, synced_at, "
                "path) VALUES (?,?,?,?)",
                (k["project"], k["md"], k["synced_at"], k["path"]))

        con.execute("INSERT OR REPLACE INTO meta (k, v) VALUES (?,?)",
                    ("demo_seeded_at", str(int(board.now))))
        con.execute("COMMIT")
    except Exception:
        con.execute("ROLLBACK")
        raise


def main():
    ap = argparse.ArgumentParser(
        description="Load fictional demo data into a Gira database (Gira ships this for the --demo flag).")
    ap.add_argument("--db", default=os.path.join("data", "board.db"),
                    help="database file (default: ./data/board.db)")
    ap.add_argument("--human",
                    help="name to file human actions under (default: read "
                         "from board.json next to the database)")
    ap.add_argument("--force", action="store_true",
                    help="replace demo data that is already there")
    ap.add_argument("--remove", action="store_true",
                    help="delete the demo projects and exit")
    args = ap.parse_args()

    parent = os.path.dirname(os.path.abspath(args.db))
    if not os.path.isdir(parent):
        os.makedirs(parent, exist_ok=True)

    con = connect(args.db)
    board = None
    try:
        con.executescript(SCHEMA)
        projects, tickets = demo_rows_present(con)

        if args.remove:
            con.execute("BEGIN IMMEDIATE")
            removed = wipe_demo(con)
            con.execute("COMMIT")
            print("Removed the demo: %d projects, %d tickets."
                  % (projects, removed))
            return 0

        if projects or tickets:
            if not args.force:
                print("This database already holds demo data "
                      "(%d projects, %d tickets)." % (projects, tickets))
                print("Re-seed with --force, or take it out with --remove.")
                return 1
            con.execute("BEGIN IMMEDIATE")
            wipe_demo(con)
            con.execute("COMMIT")

        board = build(time.time(), human_name(args.db, args.human))
        write(con, board)
    finally:
        con.close()

    print("Seeded %s" % os.path.abspath(args.db))
    print("  %d projects: %s" % (len(board.projects),
                                 ", ".join(p["key"] for p in board.projects)))
    print("  %d tickets, %d notes, %d events"
          % (len(board.tickets), len(board.notes), len(board.events)))
    print("  human actions filed under %r" % board.human)
    print("")
    print("Start the board and open it in a browser to see the demo.")
    print("Everything in it is fictional. Remove it with:")
    print("  python3 seed_demo.py --db %s --remove" % args.db)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
