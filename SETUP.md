# Setup

This document is written for an AI coding agent that a person has asked to
install this software for them. If you are a human reading it, it works fine
either way, but the tone assumes a machine that likes checkable steps.

You are installing a small local service: one Python file serving HTTP, one
SQLite database, one HTML page. It runs on the user's own machine, binds
loopback, needs no root, no package installs, and no network access.

Work through the steps in order. Each one ends with a check. If a check fails,
stop there and tell the user what failed rather than continuing.

---

## 0. What this will do to the machine

Say this to the user before you start, so nothing is a surprise:

- creates a directory for the repository wherever they want it
- writes a database and uploaded images inside that directory, nowhere else
- listens on `127.0.0.1:8080` (configurable) with **no authentication** --
  anyone who can reach that port can approve work on the board
- optionally installs one user-level background service so it survives logout

It does not install packages, modify system settings, or contact any host.

---

## 1. Requirements

```sh
python3 --version                        # 3.9 or newer
python3 -c "import sqlite3; print(sqlite3.sqlite_version)"
```

Standard library only. If both commands print a version, the requirements are
met. There is nothing to `pip install`; if you find yourself reaching for a
package manager, you are on the wrong track.

macOS, Linux and Windows are all supported. The service section below has
instructions for each. **The Windows paths have not been exercised on a Windows
machine by the author** -- they are written against documented Win32 behaviour and
reviewed, but not run. If something is wrong there, an issue with the traceback is
genuinely useful. WSL2 behaves exactly like Linux and is the safe choice today.

**Check:** both commands succeeded and Python is 3.9+.

---

## 2. Get the code

Ask the user where they want it. A sensible default is `~/gira`.

```sh
git clone https://github.com/rubickthemagus/gira.git ~/gira
cd ~/gira
ls
```

**Check:** the directory contains `board.py` (the server), `ui.html`,
`connect.md`, `seed_demo.py`, and the two optional companions `worker.py` and
`watch.py`.

---

## 3. Read the actual flags before using them

This document can lag the code. The code cannot lag itself.

```sh
python3 board.py --help
```

Use the flag names that command prints. At the time of writing they are:

| Flag | Default | What it does |
| --- | --- | --- |
| `--port` | `8080` | TCP port to listen on |
| `--host` | `127.0.0.1` | interface to bind; leave it on loopback (see step 9) |
| `--data-dir` | `./data` | where the database and runtime files live |
| `--db` | `<data-dir>/board.db` | override the database path alone |
| `--demo` | off | load a small built-in sample project on first start |
| `--quiet` | off | stop logging every request |

If a flag you expect is missing, prefer what `--help` says and mention the
difference to the user.

**Check:** `--help` printed a usage line without a traceback.

---

## 4. Start it

```sh
cd ~/gira
python3 board.py
```

It stays in the foreground and logs requests. In another shell:

```sh
curl -s http://localhost:8080/api/contract | head -40
curl -s http://localhost:8080/api/tickets  | head -5
```

`/api/contract` is the machine-readable description of every endpoint and
action. When you later drive this board from a session, read that endpoint
rather than trusting any prose -- including this file.

To use a different port, because 8080 is a popular number:

```sh
python3 board.py --port 8137
```

**Check:** `/api/contract` returned JSON. Open `http://localhost:8080/` in a
browser and confirm the board renders.

---

## 5. Load the demo (optional, recommended once)

An empty board is hard to evaluate. There are two ways to fill one, and they
are not the same thing:

- `python3 board.py --demo` adds one small built-in sample project. It only
  works on a database that has no projects yet, so it is a first-start
  convenience and nothing more.
- `seed_demo.py` is the fuller tour, and the one to use here.

The seed fills the board with three obviously fictional projects -- a rocket
aimed at the wrong planet, a balcony watering rig, a recipe bot with a
pineapple problem -- arranged so that every state the workflow can reach is
visible at once: a ticket waiting at each approval gate, one that failed QA and
kept its archived round, one shelved, one parked on the weather, several
closed, and a few discussion notes.

```sh
python3 seed_demo.py --db ./data/board.db
```

It can run while the server is up; the page picks the new data up on its next
poll.

Reload the browser page. When the user has seen enough:

```sh
python3 seed_demo.py --db ./data/board.db --remove
```

`--remove` deletes only the three demo project keys (`MARS`, `GRN`, `CHEF`) and
their tickets, notes, events and claims. Real projects on the same board are
untouched, so it is safe to run later, after the board is in use.

Every demo project has `auto_run` off, so a background worker will not start
inventing fixes for a fictional rocket.

**Check:** the board shows three projects and roughly fourteen tickets.

---

## 6. Where the data lives

Everything is inside the repository directory, under `--data-dir` (default
`./data`):

| Path | What it is |
| --- | --- |
| `./data/board.db` | the whole board: projects, tickets, notes, events |
| `./data/board.db-wal`, `-shm` | SQLite write-ahead log; part of the database |
| `./data/img/` | uploaded images |
| `./logs/` | server output, if you set up the background service below |

Back it up by stopping the server and copying `./data/`. Copying `board.db`
alone while the server is running can miss recent writes that are still in the
WAL file, so copy all three files, or stop first.

These paths are all in `.gitignore`. Nothing the user's board contains should
ever end up in a commit.

---

## 7. Connect an AI session to the board

The server serves its own connection instructions, with its own address already
substituted in:

```sh
curl -s http://localhost:8080/connect
```

That document tells a session how to claim a ticket, post a stage result and
release the claim. Hand the URL to the user; that is what they paste into a
session when they want it working from the board.

**Check:** `/connect` returned Markdown containing the address the server is
actually reachable at.

Two optional companions ship alongside the server. Neither is needed for the
board to work, so mention them rather than installing them unasked:

- `watch.py` runs in a terminal next to an interactive session and prints the
  events that session should react to, filtering out the session's own writes.
  `python3 watch.py --project <KEY> --label desk`
- `worker.py` runs queued stages unattended for projects that have `auto_run`
  turned on. It is configured by a file of its own; read
  `python3 worker.py --help` before touching it.

Set neither of these up until the user has a real project on the board and has
said they want it. Both have their own `--help`, which is the authority on
their flags.

---

## 8. Keep it running in the background

Only do this after the foreground run has worked. Ask the user first -- some
people would rather start it by hand.

Replace `<REPO>` with the absolute path to the clone (`pwd` inside it), and
`<PYTHON>` with the output of `command -v python3`. Absolute paths matter here:
neither launchd nor systemd inherits an interactive shell's `PATH`.

### Windows (Task Scheduler)

There is no `launchd` or `systemd`. Use PowerShell rather than `schtasks.exe`:
`schtasks` cannot set a working directory (the task would run in
`C:\Windows\System32`, where the default relative paths in `worker.json` resolve
to the wrong place), cannot enable restart-on-failure, and leaves the default
72-hour execution limit in place, which would stop a long-running board every
three days. All three are settings, not commands, so they need the richer API.

```powershell
$repo = "C:\Path\To\gira"
$py   = (Get-Command pythonw).Source

$action  = New-ScheduledTaskAction -Execute $py `
             -Argument "board.py --data $repo-data" -WorkingDirectory $repo
$trigger = New-ScheduledTaskTrigger -AtLogOn
$set     = New-ScheduledTaskSettingsSet -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) `
             -ExecutionTimeLimit ([TimeSpan]::Zero) -AllowStartIfOnBatteries
Register-ScheduledTask -TaskName Gira -Action $action -Trigger $trigger -Settings $set
Start-ScheduledTask -TaskName Gira
```

`ExecutionTimeLimit` of zero means "no limit", which is what a service wants.
Repeat with `worker.py` for a second task if you want automation.

`pythonw.exe` keeps a console window from lingering. Note that Python is invoked
as `py -3` on Windows, not `python3` -- the python.org installer never creates a
`python3.exe`, and Windows ships an alias of that name that opens the Microsoft
Store instead of running anything. Commands elsewhere in this file that say
`python3` should be read as `py -3` on Windows, and `head -40` has no Windows
equivalent -- drop it, or use `Select-Object -First 40`.

**Stopping it.** `Stop-ScheduledTask` calls TerminateProcess; Windows has no way
to deliver SIGTERM between processes, so the worker's graceful shutdown does not
run and any claims it holds stay held until they lapse on their own (a few
minutes). The running AI CLI *is* killed -- see below.

**What differs on Windows.** When a stage times out or a claim is lost, the worker
has to kill the AI CLI *and everything it started* -- shells, compilers, test
runners -- or they keep writing to your project directory while the board hands
the ticket to somebody else. On POSIX that is one signal to a process group.

Windows has no process groups in that sense, and the obvious substitute is a trap:
`taskkill /T` walks the parent/child chain, but Windows records a parent's pid once
at creation and never reparents an orphan, so the moment an intermediate process
exits -- `cli -> cmd.exe /c npm test -> node.exe`, the *normal* shape of a run --
everything below it becomes unreachable and `taskkill` reports success having
killed nothing. So the worker uses a **Job Object** instead: descendants are
members whether or not their parent is still alive, and one call terminates all of
them. `taskkill` remains only as a fallback if the job cannot be created, and says
so loudly in the log when it is used.

One consequence is stricter than POSIX and worth knowing: the job is set to
kill-on-close, so if the worker itself dies, Windows tears down the whole tree
immediately rather than leaving an orphan for the next startup to clean up.

WSL2 is also a perfectly good option: everything runs there exactly as it does on
Linux, and it is the better choice if your projects already live inside WSL.

### macOS (launchd)

```sh
mkdir -p <REPO>/logs
cat > ~/Library/LaunchAgents/local.gira.plist <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN"
  "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>            <string>local.gira</string>
  <key>ProgramArguments</key>
  <array>
    <string><PYTHON></string>
    <string><REPO>/board.py</string>
  </array>
  <key>WorkingDirectory</key> <string><REPO></string>
  <key>RunAtLoad</key>        <true/>
  <key>KeepAlive</key>        <true/>
  <key>StandardOutPath</key>  <string><REPO>/logs/board.log</string>
  <key>StandardErrorPath</key><string><REPO>/logs/board.err</string>
</dict>
</plist>
PLIST

launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/local.gira.plist
launchctl print gui/$(id -u)/local.gira | head -20
```

The heredoc is quoted (`<<'PLIST'`), so edit the two placeholders in the file
after writing it, or build the file with the values already substituted. On
older macOS versions `launchctl bootstrap` may not exist; use
`launchctl load -w ~/Library/LaunchAgents/local.gira.plist`.

Stop and remove:

```sh
launchctl bootout gui/$(id -u)/local.gira
rm ~/Library/LaunchAgents/local.gira.plist
```

### Linux (systemd user unit)

```sh
mkdir -p <REPO>/logs ~/.config/systemd/user
cat > ~/.config/systemd/user/gira.service <<'UNIT'
[Unit]
Description=Gira
After=default.target

[Service]
Type=simple
WorkingDirectory=<REPO>
ExecStart=<PYTHON> <REPO>/board.py
Restart=on-failure
RestartSec=3

[Install]
WantedBy=default.target
UNIT

systemctl --user daemon-reload
systemctl --user enable --now gira
systemctl --user status gira --no-pager
```

A user unit stops when the user logs out unless lingering is enabled. If the
board should survive logout (a machine the user reaches over SSH, for example):

```sh
loginctl enable-linger "$USER"
```

Logs go to the journal:

```sh
journalctl --user -u gira -f
```

Stop and remove:

```sh
systemctl --user disable --now gira
rm ~/.config/systemd/user/gira.service && systemctl --user daemon-reload
```

**Check:** after installing the service, `curl -s http://localhost:8080/api/contract`
still answers, and it still answers after a reboot.

---

## 9. Do not expose it to the internet

There is no login. The gates are the whole safety model, and a gate that anyone
on the network can click is not a gate. Keep the default loopback bind: the
`--host` flag exists, and `--host 0.0.0.0` is the wrong answer to every
question the user is likely to ask.

If the user wants the board from their phone or another machine, the right
answers are an SSH tunnel:

```sh
ssh -N -L 8080:localhost:8080 user@that-machine
```

or a private overlay network between their own devices. Port forwarding it from
a router is not an option worth discussing.

---

## 10. Updating

```sh
cd ~/gira
git pull
# restart: launchctl kickstart -k gui/$(id -u)/local.gira
#     or:  systemctl --user restart gira
```

The database is not replaced by a pull; it lives in an ignored directory. An
open browser page notices when the UI file changes and reloads itself, so the
user does not need to be told to hard-refresh.

---

## 11. Troubleshooting

| Symptom | Cause and fix |
| --- | --- |
| `Address already in use` | Something else has the port. `lsof -i :8080` to see what, then use `--port`. |
| `database is locked` | Another process is writing. It should be rare -- the server sets WAL mode and a busy timeout. Persisting means a second server instance is running on the same file; find it with `lsof ./data/board.db`. |
| Page loads but is empty | Normal for a fresh board. Add a project, or run the demo seed. |
| `no such table` | The database file was created by something other than the server. Stop, move it aside, start the server so it builds its own schema. |
| Service will not start, works by hand | Almost always a relative path or a missing `PATH` in the unit or plist. Use absolute paths for both the interpreter and the script. |
| Page does not update | Check the browser can reach the server at all; the worker long-polls `/api/events`, so a proxy that buffers responses will stall it (the browser UI does not long-poll -- it re-fetches every few seconds). |

---

## 12. Report back

Tell the user, in plain terms:

1. the URL the board is on, and that it is reachable only from this machine
2. whether the demo data is loaded, and the exact command to remove it
3. whether it starts automatically, and how to stop it
4. where the database file is, and that a backup is a copy of `./data/`
5. that there is no password, so the port must stay local

Then, if they want a session working from the board, point them at
`http://localhost:8080/connect`.


## Ticket types

Tickets are `bug`, `feature` or `research`. The type is chosen when the ticket is
filed and decides the wording of every stage; the statuses and stage keys are the
same for all three, so nothing about the worker or the claim protocol changes.

An agent posting results does not need to do anything differently -- the field
names in the API (`cause`, `solution`, `fix`) are identifiers and stay the same.
Read the `types` map returned by `GET /api/tickets` to see what the person filing
will actually see those fields called.
