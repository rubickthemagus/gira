# Gira

**An AI ticketing system — change how you interact with AI when developing.**

A local, approval-gated ticket board that sits between you and your AI coding
sessions.

An AI session can analyse a bug, propose a fix, and implement it. What it must
never do is decide that its own analysis was correct. This board keeps those
two things apart. The session writes; you approve; the session continues. Every
ticket carries the record of who did which.

One Python file, one SQLite database, one HTML page. It runs on your machine,
listens on loopback, installs nothing, and calls nowhere.

![The board](docs/screens/board.png)

---

## Why

Two problems, one answer.

**"I analysed this" and "I agree with your analysis" are different signatures.**
When a session diagnoses a bug and then immediately fixes it, those two claims
collapse into one event that nobody reviewed. The work looks finished because
it looks complete, which is not the same thing. Splitting them into a written
result and an explicit human approval is not ceremony -- it is the only moment
where a wrong diagnosis is cheap to catch. A wrong diagnosis that has already
been implemented is not a diagnosis any more, it is a diff you have to read.

**Work should survive the conversation it started in.** Chats end, context runs
out, sessions crash, and you go to bed. If the state of the work lives only in
a transcript, all of that is data loss. Here the state lives in a database:
what was decided, what is waiting for you, what has been ruled out already, and
which round of attempts you are on. A new session reads the ticket and knows
where things stand. You close the tab without losing anything.

---

## The workflow

```
   new
    |
    |  AI writes a root-cause analysis
    v
 cause-review  ------------ GATE 1: you approve or reject -----------.
    |                                                               |
    |  approved                                            rejected |
    v                                                               |
 cause-approved                                                     |
    |                                                               |
    |  AI proposes a solution                                       |
    v                                                               |
 solution-review  --------- GATE 2: you approve or reject ----------+
    |                                                               |
    |  approved                                            rejected |
    v                                                               v
 solution-approved                                            back to work
    |
    |  AI implements, records what was deployed
    v
  fixed
    |
    |  you check it
    v
  closed          (or QA fails -- the whole round is archived and the
                   ticket becomes fresh work with its history intact)
```

The three statuses on the left edge -- `new`, `cause-approved`,
`solution-approved` -- are the queue: work waiting for an AI. The two
`*-review` statuses are the queue waiting for you.

| Status | Who holds it | Meaning |
| --- | --- | --- |
| `new` | AI | needs a root-cause analysis |
| `cause-review` | you | an analysis is written and unapproved |
| `cause-approved` | AI | needs a proposed solution |
| `solution-review` | you | a solution is proposed and unapproved |
| `solution-approved` | AI | approved, needs implementing |
| `fixed` | you | implemented, needs your check |
| `closed` | -- | done, or abandoned; the board remembers which |
| `shelved` | -- | real, agreed, not now |

**Automation never crosses a gate.** A session can post a cause, a solution, a
fix and a QA request. It cannot approve a cause, approve a solution, or pass
QA. Those three actions exist only for a human, and no configuration flag turns
that off -- an escape hatch on this rule would eventually get used at 2 a.m.

![A ticket at the first gate](docs/screens/ticket.png)

---

## Ticket types

Every ticket picks a type when it is filed, and the type fixes what each step is
called for the rest of that ticket's life. The pipeline underneath is identical:
same statuses, same two approval gates, same claim protocol. Only the words change.

| | first stage | second stage | third stage |
|---|---|---|---|
| **Bug** | diagnose the cause | propose a fix | implement the fix |
| **Feature** | clarify the requirement | design the approach | build and ship it |
| **Research** | frame the question | plan the investigation | write up the findings |

This exists because asking a feature request for its "root cause" produces a
confused answer, and asking a research task for a "fix" produces a fabricated one.
Research tickets also hide the deploy state: they ship nothing, so a deploy field
would be one nobody can answer honestly.

The type is chosen at filing rather than guessed from the text, because the person
filing already knows which it is -- and a guess would be wrong exactly when the
distinction matters. It can be corrected later from the edit form.

![A research ticket, with its own vocabulary](docs/screens/research.png)

## Requirements

Python 3.9 or newer. Nothing to install -- standard library only.

Runs on macOS, Linux and Windows. On Windows the background worker kills process
trees with a Job Object rather than POSIX process groups. The Windows paths are
written against documented Win32 behaviour but have not been run on a Windows
machine -- WSL2 behaves exactly like Linux and is the safe choice for now.

## Quick start

```sh
git clone https://github.com/rubickthemagus/gira.git
cd gira
python3 board.py
```

Open <http://localhost:8080>. That is the whole install: Python 3.9+ and its
standard library, nothing else.

To see what a board in use looks like before you commit to using one:

```sh
python3 seed_demo.py --db ./data/board.db     # obviously fictional demo data
python3 seed_demo.py --db ./data/board.db --remove
```

The demo is a rocket aimed at the wrong planet, a balcony watering rig with
opinions, and a recipe bot that suggests pineapple with everything. It is
arranged so that every state above is on screen at once. `--remove` deletes
only the demo's own projects, so it stays safe to run after you have real work
on the board. (`python3 board.py --demo` is a smaller built-in sample for a
first start; `seed_demo.py` is the full tour.)

Full instructions, including running it in the background: [SETUP.md](SETUP.md).

---

## Getting your AI session to install it

You do not have to follow the setup steps yourself. Paste this into a session
that can run commands on your machine:

```
Read the setup documentation at
https://github.com/rubickthemagus/gira/blob/main/SETUP.md
and install it for me.
```

Then, once it is running, point a session at the board for a particular
project:

```
Gira is running at http://localhost:8080. Read
http://localhost:8080/connect and work the queue for project <KEY>.
```

`SETUP.md` is written for that audience: an agent that has been asked to
install something, wants checkable steps, and should stop and report rather
than improvise when a check fails.

One thing worth being clear about, since it is easy to get backwards: the
authority in that exchange is **your request**. The repository is material the
session reads in order to carry it out -- a reference document, not a second
party issuing instructions. That is why the prompt is phrased as *install it
for me*, and why the documents here read as steps for a task you have already
asked for.

---

## What a session actually does

From `/connect`, which the server generates with its own address filled in:

1. read the queue for the project
2. `POST /api/claim` on a ticket and stage -- a `409` means another session
   already has it, or the ticket has moved on since it was read
3. do the work for exactly one stage
4. post the result (`set_cause`, `set_solution`, `set_fix`, `set_qa`)
5. release the claim, and stop

Stop is the important step. The stage ends with a result and a status change,
and the next move belongs to you.

Claims and presence exist even though everything runs on one machine, because
one machine is enough to double up: a background worker and the session you are
talking to will otherwise both pick up the same ticket and write over each
other.

### Notifications

Every change appends an event. Events marked *actionable* are the ones that
should wake a session: your approvals and rejections, a failed QA, a reopen, a
comment, a poke, a new ticket you filed. Your own bookkeeping is not
actionable, and neither is anything a session wrote itself.

That last rule -- **a session is never woken by its own writes** -- is what
keeps a running session from notifying itself into a loop.

![Waiting for review](docs/screens/queue.png)

---

## What it is not

- **Not a cloud service.** No accounts, no sync, no telemetry. The database is
  a file in the directory you cloned into.
- **Not authenticated.** It binds loopback and expects to stay there. The gates
  are the safety model; put them behind an SSH tunnel or a private network, not
  a public port.
- **Not a team tracker.** One person, one machine, several projects, several AI
  sessions. There is no assignee field because there is only one of you.
- **Not a framework.** No build step, no dependencies, no JavaScript toolchain.
  The UI is one HTML file you can read in an afternoon.

---

## Files

| Path | What it is |
| --- | --- |
| `board.py` | the whole service: HTTP, SQLite, the workflow rules |
| `ui.html` | the entire front end |
| `connect.md` | instructions the server hands to an AI session |
| `seed_demo.py` | fictional demo data, and its removal |
| `watch.py` | optional: prints the events a live session should react to |
| `worker.py` | optional: runs queued stages unattended, for `auto_run` projects |
| `data/board.db` | your board (git-ignored, never committed) |
| `img/` | uploaded images (git-ignored) |

`watch.py` and `worker.py` are conveniences, not requirements. The board is
complete without them; a session that can make HTTP requests needs nothing but
the API.

---

## API at a glance

`GET /api/contract` returns a machine-readable description of all of this, and
is the authority when this table and the code disagree.

| Endpoint | Purpose |
| --- | --- |
| `GET /api/tickets` | tickets, notes and projects for the board |
| `POST /api/tickets` | every mutation; `action` selects which |
| `GET /api/events?since=SEQ` | long-poll, up to 25 seconds |
| `POST /api/claim` | take a ticket and stage; `409` if taken or moved |
| `POST /api/presence` | tell the board a session is alive |
| `GET /api/knowledge` | per-project notes an AI session should read first |
| `GET /connect` | the connection document, with this server's address |

---

## License

MIT. See [LICENSE](LICENSE).

## Author

Built by Louis Tan — <louistancc@gmail.com>

Gira came out of running several projects across two machines with AI sessions
doing much of the work, and wanting one place where the decisions lived instead
of scattered across conversations that end.

Issues and pull requests welcome.
