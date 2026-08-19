#!/usr/bin/env python3
"""Background worker for Gira.

It watches one board server and, for projects that have auto_run enabled, runs
the AI CLI of your choice once per queued stage:

    status "new"               -> stage "cause"
    status "cause-approved"    -> stage "solution"
    status "solution-approved" -> stage "fix"

Three ideas hold the design together.

1. Events are wake-ups; state is the truth.
   The long poll on /api/events only shortens the delay between "a human
   approved something" and "work starts". Everything that actually gets
   started is derived by re-reading ticket state on a timer. A worker that was
   switched off for a day therefore catches up on its first reconcile instead
   of silently losing whatever it slept through, and a dropped or duplicated
   event cannot leave the queue stuck.

2. A stage run is a subprocess, and subprocesses fail.
   The exit code is checked, and a run that exits non-zero - or that exits 0
   without writing its result to the board - counts as a failure. Treating
   every run as a success would make a broken stage indistinguishable from a
   good one, and because the reconcile loop re-derives work from state, the
   same broken stage would be started again every cycle forever. Failures get
   exponential backoff and a per ticket+stage attempt cap; when the cap is
   reached the worker says so on the ticket and stops.

3. The worker must survive the server, not the other way round.
   Every request failure is a pause, never an exit. Backoff is capped, and the
   reachable/unreachable transition is logged once rather than once per
   attempt, so an overnight outage costs a couple of log lines.

The worker never crosses an approval gate. It only ever runs the three stages
above; approve_cause, approve_solution and qa_pass are human-only and are not
called from here under any circumstance.

Usage:
    python3 worker.py --config worker.json

Run with --print-config to get a starting configuration file.
"""

from __future__ import annotations

import argparse
import copy
import dataclasses
import json
import logging
import os
import random
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

LOG = logging.getLogger("worker")

# The three queue statuses and the stage each one asks for. These strings are
# identifiers the whole system matches on; they are never translated.
STATUS_TO_STAGE = {
    "new": "cause",
    "cause-approved": "solution",
    "solution-approved": "fix",
}

# The ticket field a finished stage is expected to have filled in. Used to tell
# "the CLI exited 0 and posted its result" apart from "the CLI exited 0 and did
# nothing", which otherwise look identical and retry forever.
STAGE_FIELD = {"cause": "cause", "solution": "solution", "fix": "fix"}

# Severity ordering for the dispatch queue. Unknown values sort last.
SEV_ORDER = {"high": 0, "med": 1, "low": 2}

# Claim release outcomes. The server only needs to distinguish "the stage
# finished" from "it did not"; anything that is not DONE is an unfinished stage.
OUTCOME_DONE = "done"
OUTCOME_FAILED = "failed"

# Kill reason for "the operator stopped us", which finish() treats differently
# from a stage that genuinely failed.
SHUTDOWN_REASON = "worker shutting down"

# Presence entries older than this are stale (the server uses the same TTL).
PRESENCE_TTL_S = 600.0

# A working marker younger than this means somebody is actively on the ticket.
WORKING_TTL_S = 300.0

DEFAULT_CONFIG = {
    # Where the board is. Localhost by default: this is a single-machine tool.
    "server": "http://localhost:8080",

    # The AI CLI to run for a stage. Required - there is no sensible default,
    # since the command depends entirely on which assistant you use.
    "command": "",
    # Flags passed on every run, e.g. a non-interactive/print flag.
    "flags": [],
    # How the stage prompt reaches the CLI: as the last argument, or on stdin.
    # Long prompts are safer on stdin; argv has a hard size limit.
    "prompt_mode": "arg",
    # Optional per-stage model override. Empty string means "do not pass one".
    "model_flag": "--model",
    "models": {"cause": "", "solution": "", "fix": ""},
    # Extra environment variables for the child process.
    "env": {},

    # How many stage runs may be in flight at once. One is the honest default:
    # two runs in the same working tree would fight over the same files.
    "max_concurrent": 1,

    # Author name recorded for anything the worker writes to the board.
    "who": "worker",
    # Presence label, so the board can show that a worker is attached and an
    # interactive session can tell the worker's presence from a human's.
    "session_label": "worker",

    # Timers, all in seconds.
    "poll_timeout_s": 30.0,      # long poll socket timeout (server holds 25s)
    "reconcile_s": 300.0,        # full state re-derivation
    "renew_s": 240.0,            # claim renewal while a child runs
    "presence_s": 240.0,
    "request_timeout_s": 15.0,

    # Failure handling.
    "max_attempts": 3,
    "backoff_base_s": 120.0,
    "backoff_cap_s": 3600.0,

    # Used when the project does not set stage_timeout_min.
    "default_stage_timeout_min": 45,

    # Runtime files. Both are per-machine state, not something to commit.
    "state_path": "./data/worker-state.json",
    "log_dir": "./logs",
    "log_file": "",
}


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------

class ServerDown(Exception):
    """The board did not answer at all (connection refused, DNS, timeout)."""


def _is_timeout(exc: BaseException) -> bool:
    """True if this exception is a socket timeout rather than a real failure.

    A long poll that returns nothing after its timeout is the normal case, not
    an outage, and must not be counted as one.
    """
    if isinstance(exc, socket.timeout):
        return True
    reason = getattr(exc, "reason", None)
    return isinstance(reason, socket.timeout)


class Board:
    """Small JSON client for the board API.

    Deliberately has no automatic retry for POSTs. Re-sending a claim after a
    connection error can win a claim whose id we never saw, and the reply we
    would then act on is not the reply to our request. GET requests are safe to
    repeat, but even those are left to the caller's own loop so that all
    waiting happens in one place.
    """

    def __init__(self, base_url: str, timeout: float = 15.0):
        self.base = base_url.rstrip("/")
        self.timeout = timeout
        self._lock = threading.Lock()
        self._down_since = 0.0
        self._down_attempts = 0

    # -- transport ---------------------------------------------------------

    def request(self, method, path, body=None, timeout=None, poll=False):
        """Return (http_status, decoded_body). Raises ServerDown if no answer.

        `poll=True` marks a request whose timeout is expected and harmless.
        """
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
            self._note_up()
            return resp.status, _decode_json(raw)
        except urllib.error.HTTPError as exc:
            # The server answered, it just said no. That is not an outage, and
            # the body usually carries the reason we need (see claim 409).
            raw = exc.read()
            self._note_up()
            return exc.code, _decode_json(raw)
        except Exception as exc:  # URLError, socket errors, malformed replies
            if poll and _is_timeout(exc):
                self._note_up()
                return 0, None
            self._note_down(exc)
            raise ServerDown(str(exc))

    def get(self, path, timeout=None, poll=False):
        return self.request("GET", path, None, timeout, poll)

    def post(self, path, body, timeout=None):
        return self.request("POST", path, body, timeout)

    # -- reachability ------------------------------------------------------

    def _note_down(self, exc):
        with self._lock:
            self._down_attempts += 1
            if not self._down_since:
                self._down_since = time.time()
                LOG.warning("board unreachable at %s (%s); pausing, will keep retrying",
                            self.base, exc)

    def _note_up(self):
        with self._lock:
            if self._down_since:
                LOG.info("board reachable again after %.0fs and %d attempts",
                         time.time() - self._down_since, self._down_attempts)
            self._down_since = 0.0
            self._down_attempts = 0

    @property
    def down(self) -> bool:
        return bool(self._down_since)

    def backoff_wait(self, stop: threading.Event, base=5.0, cap=300.0):
        """Sleep between reconnection attempts, capped, with jitter.

        Jitter matters even for a single worker: without it a worker and a
        watcher started by the same script retry in lockstep forever.
        """
        with self._lock:
            n = max(1, self._down_attempts)
        delay = min(cap, base * (2 ** (n - 1)))
        delay = delay * (0.7 + 0.6 * random.random())
        stop.wait(delay)


def _decode_json(raw: bytes):
    if not raw:
        return None
    try:
        return json.loads(raw.decode("utf-8", "replace"))
    except ValueError:
        return None


# --------------------------------------------------------------------------
# Payload shapes
# --------------------------------------------------------------------------

def _as_dict(value):
    """The board stores JSON blobs as TEXT; some endpoints parse them, some
    may not. Accept either rather than depending on which."""
    if isinstance(value, dict):
        return value
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
        except ValueError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _as_list(value):
    if isinstance(value, list):
        return value
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
        except ValueError:
            return []
        return parsed if isinstance(parsed, list) else []
    return []


def norm_ticket(row):
    """Flatten a ticket row into one dict: columns first, data blob merged in."""
    out = dict(_as_dict(row.get("data")))
    for key in ("id", "project", "ord", "status"):
        if key in row:
            out[key] = row[key]
    for key, value in row.items():
        if key not in out and key != "data":
            out[key] = value
    return out


def norm_project(row):
    out = dict(row)
    out["key"] = row.get("key") or row.get("project") or ""
    out["name"] = row.get("name") or out["key"]
    out["path"] = row.get("path") or ""
    out["auto_run"] = bool(row.get("auto_run"))
    out["archived"] = bool(row.get("archived"))
    out["defer_to_interactive"] = bool(row.get("defer_to_interactive", 1))
    out["lang"] = row.get("lang") or "mixed"
    try:
        out["stage_timeout_min"] = int(row.get("stage_timeout_min") or 0)
    except (TypeError, ValueError):
        out["stage_timeout_min"] = 0
    out["areas"] = _as_list(row.get("areas"))
    return out


def _rows(obj, *keys):
    if isinstance(obj, list):
        return obj
    if isinstance(obj, dict):
        for key in keys:
            if isinstance(obj.get(key), list):
                return obj[key]
    return []


# --------------------------------------------------------------------------
# Persistent state
# --------------------------------------------------------------------------

@dataclasses.dataclass
class ChildRecord:
    """What must survive a worker crash so an orphan can be cleaned up."""
    key: str
    ticket_id: str
    stage: str
    pid: int
    pgid: int
    started: float
    command: str
    claim_id: str
    log_path: str


class State:
    """Worker state on disk.

    Written atomically because it is read at startup to decide whether to send
    a kill signal, and a truncated file there would either kill nothing or -
    worse - be unparseable and leave an orphan editing a working tree.
    """

    def __init__(self, path):
        self.path = path
        self.lock = threading.RLock()
        self.cursor = 0
        self.children = {}     # key -> ChildRecord
        self.failures = {}     # key -> {attempts, next_at, given_up, status, reason}
        self.dirty_noted = {}  # key -> timestamp of the "tree is dirty" comment
        self.load()

    def load(self):
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                blob = json.load(fh)
        except FileNotFoundError:
            return
        except (ValueError, OSError) as exc:
            LOG.warning("state file %s unreadable (%s); starting from scratch",
                        self.path, exc)
            return
        self.cursor = int(blob.get("cursor") or 0)
        for rec in blob.get("children") or []:
            try:
                child = ChildRecord(**rec)
            except TypeError:
                continue
            self.children[child.key] = child
        failures = blob.get("failures")
        if isinstance(failures, dict):
            self.failures = failures
        dirty = blob.get("dirty_noted")
        if isinstance(dirty, dict):
            self.dirty_noted = dirty

    def save(self):
        with self.lock:
            blob = {
                "cursor": self.cursor,
                "children": [dataclasses.asdict(c) for c in self.children.values()],
                "failures": self.failures,
                "dirty_noted": self.dirty_noted,
            }
            directory = os.path.dirname(os.path.abspath(self.path))
            try:
                os.makedirs(directory, exist_ok=True)
                tmp = self.path + ".tmp"
                with open(tmp, "w", encoding="utf-8") as fh:
                    json.dump(blob, fh, ensure_ascii=False, indent=1)
                    fh.flush()
                    os.fsync(fh.fileno())
                os.replace(tmp, self.path)
            except OSError as exc:
                LOG.warning("cannot write state file %s: %s", self.path, exc)


# --------------------------------------------------------------------------
# Process helpers
# --------------------------------------------------------------------------

IS_WINDOWS = os.name == "nt"


def process_command(pid: int) -> str:
    """The command line of a running pid, or "" if it is not running.

    Used before signalling a process group recorded by an earlier run: pids are
    recycled, and killing a recycled pid would take out an unrelated program.
    """
    if IS_WINDOWS:
        return _process_command_windows(pid)
    try:
        proc = subprocess.run(["ps", "-p", str(pid), "-o", "command="],
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              timeout=10)
    except (OSError, subprocess.SubprocessError):
        return ""
    if proc.returncode != 0:
        return ""
    return proc.stdout.decode("utf-8", "replace").strip()


def _process_command_windows(pid):
    """Command line of a pid on Windows, or "" if it is not running.

    PowerShell first because it returns the full command line, which is what makes
    the recycled-pid check meaningful. wmic would do the same but has been removed
    from recent Windows builds. tasklist is the fallback and only yields the image
    name -- a weaker check, but "claude.exe" still distinguishes our CLI from an
    unrelated program that inherited the pid.
    """
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command",
             "(Get-CimInstance Win32_Process -Filter 'ProcessId=%d').CommandLine" % pid],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=15,
            **quiet_child())
        if proc.returncode == 0:
            out = proc.stdout.decode("utf-8", "replace").strip()
            if out:
                return out
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        proc = subprocess.run(["tasklist", "/FI", "PID eq %d" % pid, "/NH"],
                              **quiet_child(),
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              timeout=10)
    except (OSError, subprocess.SubprocessError):
        return ""
    out = proc.stdout.decode("utf-8", "replace")
    if str(pid) not in out:
        return ""
    return out.strip().split()[0] if out.strip() else ""


def child_spawn_kwargs():
    """Extra Popen arguments so the child can later be killed with its whole tree.

    The requirement is identical on both platforms and it is not optional: an AI CLI
    starts shells, compilers and test runners, and killing only the process we
    launched leaves those alive with a half-edited working tree. The mechanism
    differs completely.

    POSIX puts the child in a new session, giving it a process group that a single
    signal reaches no matter how the tree is shaped.

    Windows has nothing equivalent at spawn time; the grouping is applied straight
    after, by putting the child in a Job Object (see attach_job). CREATE_NEW_PROCESS_GROUP
    is set only so console control events do not travel back to the worker.
    """
    if IS_WINDOWS:
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    return {"start_new_session": True}


def quiet_child():
    """Keep helper subprocesses from flashing console windows.

    The Windows setup runs the worker under pythonw.exe, which has no console -- so
    Windows allocates and shows a *new* console window for every console-mode child.
    Without this, one kill can pop a window per liveness poll, stealing focus each
    time. It reads as malware. No effect on POSIX.
    """
    if IS_WINDOWS:
        return {"creationflags": subprocess.CREATE_NO_WINDOW}
    return {}


def resolve_argv(argv, prompt_mode):
    """Make argv[0] something the OS can actually start.

    On POSIX, execvp searches PATH and this is a no-op. Windows is different in a way
    that breaks the normal install: CreateProcess appends only `.exe` to an
    extension-less name and never consults PATHEXT (that is a shell feature, not a
    kernel one). Every mainstream AI CLI installs from npm as a `claude.cmd` shim with
    no .exe beside it, so a perfectly ordinary "command": "claude" fails with
    WinError 2 and the worker just reports the stage broken, three times, per ticket.

    shutil.which does consult PATHEXT, so it finds the shim. A .cmd/.bat cannot be
    executed directly either -- it needs cmd.exe -- and cmd.exe re-parses the whole
    command line, so a ticket body containing " & | > or %% would be interpreted
    rather than passed through. Rather than quote around that, refuse: with the
    prompt on stdin there is nothing dangerous left on the command line.
    """
    if not IS_WINDOWS or not argv:
        return argv
    found = shutil.which(argv[0])
    if not found:
        return argv          # let Popen raise; the error names the command
    if os.path.splitext(found)[1].lower() in (".cmd", ".bat"):
        if prompt_mode != "stdin":
            raise ValueError(
                "%s is a .cmd shim, which Windows can only run through cmd.exe; "
                "cmd.exe re-parses the command line, so a ticket containing \" & "
                "| > or %% would be corrupted or partly executed. Set "
                "\"prompt_mode\": \"stdin\" in worker.json and the prompt never "
                "touches the command line." % found)
        return ["cmd.exe", "/d", "/s", "/c", found] + list(argv[1:])
    return [found] + list(argv[1:])


# --- Windows Job Objects -------------------------------------------------------
#
# The obvious Windows approach -- `taskkill /T` -- does not actually deliver the
# guarantee above, and the way it fails is silent.
#
# taskkill builds its tree from each process's recorded ParentProcessId. Windows
# stamps that field once, at creation, and never reparents an orphan. So as soon as
# an intermediate process exits, everything below it is unreachable from the root
# pid and taskkill walks straight past it, reporting success. The commonest shape of
# an AI CLI run is exactly that case: cli -> cmd.exe /c npm test -> node.exe. The
# moment cmd.exe returns, node is invisible to the walk and keeps writing to the
# project directory while the worker frees the ticket for a replacement run.
#
# A Job Object has no such assumption: descendants are members whether or not their
# parent is still alive, and TerminateJobObject kills all of them at once.
# JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE additionally means that if the worker dies, the
# job handle closes and Windows kills the whole tree itself -- so an orphaned run
# cannot outlive the worker at all. That is stricter than POSIX, where recovery on
# the next start is what cleans up; the difference is documented in SETUP.md.
_JOBS = {}                      # pid -> job handle, kept open for the run's lifetime
_JOB_OBJECT_EXTENDED_LIMIT = 9
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000


def _kernel32():
    import ctypes
    return ctypes.WinDLL("kernel32", use_last_error=True)


def attach_job(proc):
    """Put a freshly spawned child in a kill-on-close Job Object. Windows only.

    Returns True if the child is now covered. On failure the caller keeps running --
    a degraded kill is better than refusing to work -- but it is logged loudly,
    because it silently weakens the guarantee everything else here depends on.
    """
    if not IS_WINDOWS:
        return False
    import ctypes
    from ctypes import wintypes
    try:
        k32 = _kernel32()
        k32.CreateJobObjectW.restype = wintypes.HANDLE
        job = k32.CreateJobObjectW(None, None)
        if not job:
            raise ctypes.WinError(ctypes.get_last_error())

        class IO_COUNTERS(ctypes.Structure):
            _fields_ = [("ReadOperationCount", ctypes.c_ulonglong),
                        ("WriteOperationCount", ctypes.c_ulonglong),
                        ("OtherOperationCount", ctypes.c_ulonglong),
                        ("ReadTransferCount", ctypes.c_ulonglong),
                        ("WriteTransferCount", ctypes.c_ulonglong),
                        ("OtherTransferCount", ctypes.c_ulonglong)]

        class BASIC_LIMIT(ctypes.Structure):
            _fields_ = [("PerProcessUserTimeLimit", wintypes.LARGE_INTEGER),
                        ("PerJobUserTimeLimit", wintypes.LARGE_INTEGER),
                        ("LimitFlags", wintypes.DWORD),
                        ("MinimumWorkingSetSize", ctypes.c_size_t),
                        ("MaximumWorkingSetSize", ctypes.c_size_t),
                        ("ActiveProcessLimit", wintypes.DWORD),
                        ("Affinity", ctypes.POINTER(ctypes.c_ulong)),
                        ("PriorityClass", wintypes.DWORD),
                        ("SchedulingClass", wintypes.DWORD)]

        class EXTENDED_LIMIT(ctypes.Structure):
            _fields_ = [("BasicLimitInformation", BASIC_LIMIT),
                        ("IoInfo", IO_COUNTERS),
                        ("ProcessMemoryLimit", ctypes.c_size_t),
                        ("JobMemoryLimit", ctypes.c_size_t),
                        ("PeakProcessMemoryUsed", ctypes.c_size_t),
                        ("PeakJobMemoryUsed", ctypes.c_size_t)]

        info = EXTENDED_LIMIT()
        info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not k32.SetInformationJobObject(job, _JOB_OBJECT_EXTENDED_LIMIT,
                                           ctypes.byref(info), ctypes.sizeof(info)):
            raise ctypes.WinError(ctypes.get_last_error())
        # proc._handle is the process HANDLE subprocess already owns; assigning by
        # handle avoids reopening the pid and the recycling race that comes with it.
        if not k32.AssignProcessToJobObject(job, int(proc._handle)):
            raise ctypes.WinError(ctypes.get_last_error())
        _JOBS[proc.pid] = job
        return True
    except Exception as exc:                          # noqa: BLE001 - see below
        # Deliberately broad: ctypes surfaces several unrelated exception types and
        # none of them should stop the run. What matters is that the operator learns
        # the strong guarantee is not in force for this run.
        LOG.warning("could not place pid %s in a job object (%s); falling back to "
                    "taskkill, which cannot reach processes whose parent already "
                    "exited", getattr(proc, "pid", "?"), exc)
        return False


def _terminate_job(pid):
    """Kill the whole job for a pid. Returns True if a job was found and terminated."""
    job = _JOBS.pop(pid, None)
    if not job:
        return False
    import ctypes
    try:
        k32 = _kernel32()
        ok = bool(k32.TerminateJobObject(job, 1))
        if not ok:
            LOG.warning("TerminateJobObject failed for pid %s: %s",
                        pid, ctypes.WinError(ctypes.get_last_error()))
        k32.CloseHandle(job)
        return ok
    except Exception as exc:                          # noqa: BLE001
        LOG.warning("TerminateJobObject raised for pid %s: %s", pid, exc)
        return False


def release_job(pid):
    """Drop our handle on a finished run's job.

    JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE means the last handle closing kills whatever
    is still in the job, so this doubles as the cleanup for a CLI that exited while
    leaving a build or test runner behind. It is also why a worker crash cannot
    strand a tree on Windows: the handle dies with the process.
    """
    if not IS_WINDOWS:
        return
    job = _JOBS.pop(pid, None)
    if not job:
        return
    try:
        _kernel32().CloseHandle(job)
    except Exception as exc:                          # noqa: BLE001
        LOG.warning("could not close job handle for pid %s: %s", pid, exc)


def child_group_id(proc):
    """The handle used later to kill the child and its descendants."""
    if IS_WINDOWS:
        # No process groups. The pid identifies the job we opened for it, and is
        # also what the taskkill fallback needs.
        return proc.pid
    try:
        return os.getpgid(proc.pid)
    except OSError:
        return proc.pid


def _kill_tree_windows(pid, grace):
    """Kill a process and everything it started, on Windows.

    Job Object first, because it is the only mechanism that reaches descendants
    whose intermediate parent has already exited. taskkill is the fallback for when
    the job could not be created, and it is explicitly a weaker guarantee.
    """
    if _terminate_job(pid):
        deadline = time.time() + min(grace, 5.0)
        while time.time() < deadline:
            if not _pid_alive_windows(pid):
                return
            time.sleep(0.2)
        LOG.warning("pid %s still present after TerminateJobObject", pid)
        return

    LOG.warning("no job object for pid %s; using taskkill, which cannot reach "
                "orphaned descendants", pid)
    for args in (["taskkill", "/T", "/PID", str(pid)],
                 ["taskkill", "/F", "/T", "/PID", str(pid)]):
        try:
            done = subprocess.run(args, **quiet_child(), stdout=subprocess.PIPE,
                                  stderr=subprocess.STDOUT, timeout=15)
        except (OSError, subprocess.SubprocessError) as exc:
            LOG.warning("%s failed: %s", " ".join(args), exc)
            continue
        # Exit codes carry the only signal there is: 128 means "no such process",
        # 1 means it refused (access denied, or needs /F). Swallowing them makes a
        # total failure look identical to a clean kill.
        if done.returncode not in (0, 128):
            LOG.warning("%s exited %d: %s", " ".join(args), done.returncode,
                        (done.stdout or b"").decode("utf-8", "replace").strip()[:200])
        deadline = time.time() + max(grace / 2.0, 1.0)
        while time.time() < deadline:
            if not _pid_alive_windows(pid):
                return
            time.sleep(0.2)
    if _pid_alive_windows(pid):
        LOG.error("pid %s survived taskkill /F /T; descendants may still be running "
                  "in the project directory", pid)


def _pid_alive_windows(pid):
    """Whether a pid is running. Errs towards "alive", which makes callers escalate."""
    try:
        out = subprocess.run(["tasklist", "/FI", "PID eq %d" % pid, "/FO", "CSV", "/NH"],
                             **quiet_child(),
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                             timeout=15)
    except (OSError, subprocess.SubprocessError):
        return True
    text = (out.stdout or b"").decode("utf-8", "replace")
    # CSV so the pid is its own quoted field. A substring test over the plain
    # format can match a memory figure or another column and report a dead process
    # as alive -- and on a localised Windows the "no tasks" message is translated,
    # so absence of a known English string is not a usable test either.
    for line in text.splitlines():
        fields = [f.strip().strip('"') for f in line.split('","')]
        if len(fields) >= 2 and fields[1] == str(pid):
            return True
    return False


def kill_group(pgid: int, grace: float = 10.0) -> None:
    """Terminate a whole process group, politely and then not.

    The group, not the pid: an AI CLI usually spawns shells, compilers and test
    runners, and killing only the parent leaves those running with the working
    tree half-edited.
    """
    if pgid <= 1:
        return
    if IS_WINDOWS:
        _kill_tree_windows(pgid, grace)
        return
    try:
        own = os.getpgid(0)
    except OSError:
        own = -1
    if pgid == own:
        # Refuse to signal our own group; that would kill the worker itself.
        LOG.error("refusing to kill process group %d: it is the worker's own", pgid)
        return
    for sig, wait in ((signal.SIGTERM, grace), (signal.SIGKILL, 2.0)):
        try:
            os.killpg(pgid, sig)
        except ProcessLookupError:
            return
        except PermissionError as exc:
            LOG.warning("cannot signal process group %d: %s", pgid, exc)
            return
        deadline = time.time() + wait
        while time.time() < deadline:
            try:
                os.killpg(pgid, 0)
            except ProcessLookupError:
                return
            except PermissionError:
                return
            time.sleep(0.2)
    LOG.warning("process group %d survived SIGKILL", pgid)


def git_worktree_state(path: str) -> str:
    """One of: missing, not-git, clean, dirty, unknown."""
    if not path or not os.path.isdir(path):
        return "missing"
    try:
        inside = subprocess.run(["git", "-C", path, "rev-parse", "--is-inside-work-tree"],
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                timeout=30)
        if inside.returncode != 0 or inside.stdout.strip() != b"true":
            return "not-git"
        status = subprocess.run(["git", "-C", path, "status", "--porcelain"],
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                timeout=60)
        if status.returncode != 0:
            return "unknown"
        return "dirty" if status.stdout.strip() else "clean"
    except FileNotFoundError:
        return "not-git"          # no git installed: nothing to check
    except (OSError, subprocess.SubprocessError) as exc:
        LOG.warning("git check failed in %s: %s", path, exc)
        return "unknown"


# Separates the prompt header of a run log from the child's own output. The
# prompt is worth keeping for debugging, but it must not end up in the tail
# quoted back onto the ticket - the useful part is what the CLI said.
RUN_OUTPUT_MARKER = "--- output ---"


def tail_text(path: str, max_lines: int = 20, max_chars: int = 1500) -> str:
    """Last few lines of a run log, for pasting into a give-up comment."""
    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - 64 * 1024))
            raw = fh.read()
    except OSError:
        return ""
    text = raw.decode("utf-8", "replace")
    if RUN_OUTPUT_MARKER in text:
        text = text.rsplit(RUN_OUTPUT_MARKER, 1)[1]
    lines = [ln.rstrip() for ln in text.splitlines() if ln.strip()]
    out = "\n".join(lines[-max_lines:])
    if len(out) > max_chars:
        out = "..." + out[-max_chars:]
    return out


# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

def config_template() -> str:
    example = copy.deepcopy(DEFAULT_CONFIG)
    example["command"] = "your-ai-cli"
    example["flags"] = ["--print"]
    return json.dumps(example, indent=2)


def load_config(path: str) -> dict:
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    with open(path, "r", encoding="utf-8") as fh:
        user = json.load(fh)
    if not isinstance(user, dict):
        raise ValueError("config must be a JSON object")
    unknown = sorted(set(user) - set(DEFAULT_CONFIG))
    if unknown:
        # A typo in a config key is otherwise invisible: the worker runs with
        # the default and the operator swears the setting does nothing.
        LOG.warning("ignoring unknown config keys: %s", ", ".join(unknown))
    for key, value in user.items():
        if key in cfg:
            cfg[key] = value
    if not isinstance(cfg["flags"], list):
        raise ValueError("config 'flags' must be a list of strings")
    cfg["flags"] = [str(f) for f in cfg["flags"]]
    if not isinstance(cfg["models"], dict):
        raise ValueError("config 'models' must be an object keyed by stage")
    if not isinstance(cfg["env"], dict):
        raise ValueError("config 'env' must be an object of environment vars")
    if cfg["prompt_mode"] not in ("arg", "stdin"):
        raise ValueError("config 'prompt_mode' must be 'arg' or 'stdin'")
    cfg["max_concurrent"] = max(1, int(cfg["max_concurrent"]))
    cfg["max_attempts"] = max(1, int(cfg["max_attempts"]))
    return cfg


# --------------------------------------------------------------------------
# The worker
# --------------------------------------------------------------------------

@dataclasses.dataclass
class RunHandle:
    key: str
    ticket_id: str
    stage: str
    project_key: str
    claim_id: str
    claim_deadline: float
    started: float
    hard_deadline: float
    log_path: str
    proc: object = None
    pgid: int = 0
    kill_reason: str = ""


class Worker:

    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.board = Board(cfg["server"], cfg["request_timeout_s"])
        self.stop = threading.Event()
        self.lock = threading.RLock()
        self.running = {}          # key -> RunHandle
        self.state = State(cfg["state_path"])
        self._presence_due = 0.0
        self._presence_projects = []
        self._no_presence_data_logged = False

    # -- small helpers -----------------------------------------------------

    @staticmethod
    def key_of(ticket_id: str, stage: str) -> str:
        return ticket_id + "|" + stage

    def stage_model(self, stage: str) -> str:
        value = self.cfg["models"].get(stage) or ""
        return str(value).strip()

    def run_log_path(self, ticket_id: str, stage: str) -> str:
        directory = os.path.abspath(self.cfg["log_dir"])
        os.makedirs(directory, exist_ok=True)
        safe = re.sub(r"[^A-Za-z0-9._-]", "_", ticket_id)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        return os.path.join(directory, "%s-%s-%s.log" % (safe, stage, stamp))

    # -- board actions -----------------------------------------------------

    def comment(self, ticket_id: str, text: str) -> None:
        """Post a comment as the worker. Best effort: if the board is down the
        message is lost, which is preferable to blocking the run loop on it."""
        body = {"action": "comment", "id": ticket_id, "text": text,
                "who": self.cfg["who"]}
        try:
            status, _ = self.board.post("/api/tickets", body)
        except ServerDown:
            LOG.warning("could not post comment on %s: board unreachable", ticket_id)
            return
        if status >= 300:
            LOG.warning("comment on %s rejected with HTTP %s", ticket_id, status)

    def release(self, claim_id: str, outcome: str) -> None:
        if not claim_id:
            return
        try:
            self.board.post("/api/claim/release", {"claim_id": claim_id,
                                                   "outcome": outcome})
        except ServerDown:
            # The claim expires on its own; losing this call costs a TTL of
            # waiting, not correctness.
            LOG.warning("could not release claim %s (%s): board unreachable",
                        claim_id, outcome)

    def post_presence(self, project_keys) -> None:
        for key in project_keys:
            try:
                self.board.post("/api/presence", {"project": key,
                                                  "session_label": self.cfg["session_label"]})
            except ServerDown:
                return

    # -- startup recovery --------------------------------------------------

    def recover_from_state(self) -> None:
        """Kill anything a previous worker left behind, before doing anything else.

        An orphaned CLI keeps editing the project directory. If a fresh worker
        started a second run for the same ticket, two processes would write the
        same files with no idea the other exists, so this has to happen before
        the first claim is taken.
        """
        leftovers = list(self.state.children.values())
        if not leftovers:
            return
        for child in leftovers:
            command = process_command(child.pid)
            if command and _same_command(command, child.command):
                LOG.warning("killing leftover run for %s (%s), pgid %d",
                            child.ticket_id, child.stage, child.pgid)
                kill_group(child.pgid)
            elif command:
                # The pid exists but is somebody else's program now.
                LOG.info("leftover pid %d for %s belongs to another process now; "
                         "not signalling it", child.pid, child.ticket_id)
            else:
                LOG.info("leftover run for %s (%s) is already gone",
                         child.ticket_id, child.stage)
            # Whatever happened to the process, the claim it held is ours to
            # give back, and the stage did not finish.
            self.release(child.claim_id, OUTCOME_FAILED)
        self.state.children.clear()
        self.state.save()

    def prime_cursor(self) -> None:
        """Start the event cursor at the current head when we have no cursor.

        The backlog is deliberately discarded: the startup reconcile derives the
        same work from ticket state, so replaying old events would only produce
        duplicate wake-ups for work that is already accounted for.

        The head comes from the ticket snapshot, which reports it, rather than
        from a poll: asking the event feed for the head means either replaying
        history to find it or parking on a long poll before the first pass.
        """
        if self.state.cursor:
            return
        try:
            _, obj = self.board.get("/api/tickets")
        except ServerDown:
            return
        self.state.cursor = _max_seq(obj, self.state.cursor)
        self.state.save()

    # -- event polling -----------------------------------------------------

    def poll_events(self) -> bool:
        """One long poll. Returns True if something worth reconciling arrived."""
        path = "/api/events?since=%d&actionable=1" % self.state.cursor
        status, obj = self.board.get(path, timeout=self.cfg["poll_timeout_s"], poll=True)
        if status == 0:
            return False           # our own socket timeout, nothing to do
        if status >= 300:
            LOG.warning("event poll returned HTTP %s", status)
            self.stop.wait(5)
            return False
        events = _rows(obj, "events", "rows", "items")
        new_cursor = _max_seq(obj, self.state.cursor)
        if new_cursor != self.state.cursor:
            self.state.cursor = new_cursor
            self.state.save()
        if not events:
            return False
        # A human touching a ticket is the signal that whatever made the worker
        # give up may have been addressed, so the attempt counter is cleared and
        # the ticket becomes eligible again.
        #
        # Writes by the worker itself are excluded, and that exclusion is the
        # whole point: the worker comments on a ticket when it gives up. If its
        # own comment came back as a wake-up, it would clear the very record
        # that stopped the retries and start the loop again, once per failure,
        # forever. The server should not mark our writes actionable, but this
        # does not need the server to be right about it.
        ours = {str(self.cfg["who"]).lower(), str(self.cfg["session_label"]).lower()}
        touched = set()
        for event in events:
            ticket_id = event.get("ticket_id")
            if not ticket_id:
                continue
            payload = _as_dict(event.get("payload"))
            who = str(payload.get("who") or event.get("who") or "").strip().lower()
            if who and who in ours:
                continue
            touched.add(ticket_id)
        if touched:
            self.clear_failures(touched)
        return True

    def clear_failures(self, ticket_ids) -> None:
        with self.state.lock:
            changed = False
            for key in list(self.state.failures):
                if key.split("|", 1)[0] in ticket_ids:
                    del self.state.failures[key]
                    changed = True
            for key in list(self.state.dirty_noted):
                if key.split("|", 1)[0] in ticket_ids:
                    del self.state.dirty_noted[key]
                    changed = True
            if changed:
                self.state.save()

    # -- reconcile ---------------------------------------------------------

    def reconcile(self) -> bool:
        """Re-derive startable work from current state. Returns True if our view
        turned out to be stale and an immediate second pass is worthwhile."""
        _, projects_obj = self.board.get("/api/projects")
        _, tickets_obj = self.board.get("/api/tickets")
        projects = {}
        for row in _rows(projects_obj, "projects"):
            project = norm_project(row)
            if project["key"]:
                projects[project["key"]] = project
        if not projects:
            for row in _rows(tickets_obj, "projects"):
                project = norm_project(row)
                if project["key"]:
                    projects[project["key"]] = project

        auto_keys = [k for k, p in projects.items() if p["auto_run"] and not p["archived"]]
        self._presence_projects = auto_keys

        presence = self.presence_index(tickets_obj, projects_obj)
        # The board reports its own clock with the snapshot. Using it for the
        # working-marker comparison keeps the check correct even if this
        # process's clock drifts away from the server's.
        try:
            server_now = float((tickets_obj or {}).get("_now") or 0) or time.time()
        except (TypeError, ValueError, AttributeError):
            server_now = time.time()
        candidates = []
        for row in _rows(tickets_obj, "tickets"):
            ticket = norm_ticket(row)
            stage = STATUS_TO_STAGE.get(ticket.get("status"))
            if not stage:
                continue
            project = projects.get(ticket.get("project"))
            if not project or not project["auto_run"] or project["archived"]:
                continue
            candidates.append((project, ticket, stage))

        candidates.sort(key=lambda item: (
            SEV_ORDER.get(str(item[1].get("sev") or "").lower(), 3),
            _int_or(item[1].get("ord"), 1 << 30),
            str(item[1].get("id") or ""),
        ))

        stale = False
        deferred = set()
        for project, ticket, stage in candidates:
            with self.lock:
                if len(self.running) >= self.cfg["max_concurrent"]:
                    break
            ticket_id = str(ticket.get("id") or "")
            if not ticket_id:
                continue
            key = self.key_of(ticket_id, stage)
            with self.lock:
                if key in self.running:
                    continue
            if not self.eligible(key, ticket, server_now):
                continue
            if (project["defer_to_interactive"]
                    and self.human_session_on(project["key"], presence)):
                if project["key"] not in deferred:
                    deferred.add(project["key"])
                    LOG.info("project %s has an interactive session attached; "
                             "leaving its queue alone", project["key"])
                continue
            if not self.directory_ready(project, ticket, stage, key):
                continue
            claim = self.try_claim(ticket_id, stage)
            if claim == "stale":
                stale = True
                continue
            if not claim:
                continue
            self.start_run(project, ticket, stage, claim[0], claim[1])
        return stale

    def eligible(self, key, ticket, server_now) -> bool:
        """False if the ticket is being worked on, in backoff, or given up on."""
        # A fresh working marker means some session is on this ticket right now.
        # A claim should already prevent a collision, but the marker is set by
        # sessions that never claim anything, and honouring it costs one
        # comparison. The clock is the server's on both sides of the subtraction.
        try:
            working_at = float(ticket.get("working_at") or 0)
        except (TypeError, ValueError):
            working_at = 0.0
        if working_at and 0 <= (server_now - working_at) <= WORKING_TTL_S:
            LOG.debug("%s is marked as being worked on; leaving it", key)
            return False
        with self.state.lock:
            record = self.state.failures.get(key)
            if not record:
                return True
            # A status change since the failure means the ticket moved on;
            # whatever failed is no longer the same piece of work.
            if record.get("status") and record["status"] != ticket.get("status"):
                del self.state.failures[key]
                self.state.save()
                return True
            if record.get("given_up"):
                return False
            return time.time() >= float(record.get("next_at") or 0)

    def directory_ready(self, project, ticket, stage, key) -> bool:
        """Check the working tree before a fix run.

        Only the fix stage writes code, so only it cares. Starting a fix on a
        dirty tree mixes the run's edits with whatever was already in progress,
        and there is then no reviewable diff for the change - and no safe way to
        undo it.
        """
        path = project["path"]
        if stage != "fix":
            # The cause and solution stages read the tree and write to the
            # board, so uncommitted work there is nobody's problem.
            return True
        state = git_worktree_state(path)
        if state in ("clean", "not-git"):
            with self.state.lock:
                if key in self.state.dirty_noted:
                    del self.state.dirty_noted[key]
                    self.state.save()
            return True
        if state == "missing":
            LOG.warning("project %s path is not a directory: %s", project["key"], path)
            return False
        if state == "unknown":
            LOG.warning("could not read the git state of %s; skipping the fix stage",
                        path)
            return False
        with self.state.lock:
            already = key in self.state.dirty_noted
        if not already:
            self.comment(ticket.get("id"), (
                "Fix stage not started: the working tree at " + str(path) +
                " has uncommitted changes. Running the fix now would mix its "
                "edits with the ones already there, leaving no reviewable diff. "
                "Commit or stash them and this ticket will be picked up on the "
                "next pass."))
            with self.state.lock:
                self.state.dirty_noted[key] = time.time()
                self.state.save()
        else:
            LOG.info("%s still has a dirty tree; fix stage stays queued", project["key"])
        return False

    def presence_index(self, *payloads):
        """Fresh presence rows per project, if the server exposes any.

        The board API in use does not require a presence read endpoint, so this
        looks for presence rows attached to the payloads it already fetches and
        simply does without when there are none.
        """
        index = {}
        found = False
        for payload in payloads:
            rows = []
            # An empty list still means the server reports presence - it is
            # reporting that nobody is here. Treating "no rows" as "no support"
            # would print the fallback notice on every quiet board.
            if isinstance(payload, dict) and isinstance(payload.get("presence"), list):
                rows = payload["presence"]
                found = True
            elif isinstance(payload, list):
                for entry in payload:
                    if isinstance(entry, dict) and isinstance(entry.get("presence"), list):
                        found = True
                        for row in entry["presence"]:
                            if isinstance(row, dict):
                                row = dict(row)
                                row.setdefault("project", entry.get("key"))
                                rows.append(row)
            for row in rows:
                if not isinstance(row, dict):
                    continue
                index.setdefault(row.get("project"), []).append(row)
        if not found and not self._no_presence_data_logged:
            self._no_presence_data_logged = True
            LOG.info("server does not expose presence rows; relying on claims "
                     "alone to stay out of an interactive session's way")
        return index

    def human_session_on(self, project_key, presence) -> bool:
        for row in presence.get(project_key, []):
            label = str(row.get("session_label") or "")
            if label == self.cfg["session_label"]:
                continue
            # Ages arrive as relative seconds measured by the server, which is
            # the only clock both sides agree on. An absolute timestamp is
            # accepted as a fallback but compared against our own clock, so it
            # is the less trustworthy of the two.
            age = row.get("age_s")
            if age is None:
                try:
                    age = time.time() - float(row.get("ts") or 0)
                except (TypeError, ValueError):
                    continue
            try:
                age = float(age)
            except (TypeError, ValueError):
                continue
            if age <= PRESENCE_TTL_S:
                return True
        return False

    def try_claim(self, ticket_id, stage):
        """Returns (claim_id, ttl_s), None, or the string "stale"."""
        try:
            status, obj = self.board.post("/api/claim", {"ticket_id": ticket_id,
                                                         "stage": stage})
        except ServerDown:
            return None
        if status == 409:
            reason = ""
            if isinstance(obj, dict):
                reason = str(obj.get("reason") or obj.get("error") or "")
            if "stage_mismatch" in reason:
                # Our ticket list is out of date: the ticket already moved on.
                # Re-read rather than back off, or we would sit out a stage that
                # is genuinely waiting for us.
                LOG.info("%s is no longer at the %s stage; re-reading", ticket_id, stage)
                return "stale"
            LOG.info("%s (%s) is claimed by another session; leaving it",
                     ticket_id, stage)
            return None
        if status >= 300 or not isinstance(obj, dict):
            LOG.warning("claim on %s (%s) failed with HTTP %s", ticket_id, stage, status)
            return None
        claim_id = str(obj.get("claim_id") or "")
        if not claim_id:
            LOG.warning("claim on %s (%s) returned no claim_id", ticket_id, stage)
            return None
        try:
            ttl = float(obj.get("ttl_s") or 0)
        except (TypeError, ValueError):
            ttl = 0.0
        # TTLs are relative seconds by contract; a missing one gets a
        # conservative local default so the deadline logic still works.
        return claim_id, (ttl if ttl > 0 else self.cfg["renew_s"] * 2)

    # -- running a stage ---------------------------------------------------

    def start_run(self, project, ticket, stage, claim_id, ttl_s) -> None:
        ticket_id = str(ticket.get("id"))
        key = self.key_of(ticket_id, stage)
        timeout_min = project["stage_timeout_min"] or self.cfg["default_stage_timeout_min"]
        handle = RunHandle(
            key=key,
            ticket_id=ticket_id,
            stage=stage,
            project_key=project["key"],
            claim_id=claim_id,
            claim_deadline=time.time() + ttl_s,
            started=time.time(),
            hard_deadline=time.time() + timeout_min * 60.0,
            log_path=self.run_log_path(ticket_id, stage),
        )
        with self.lock:
            self.running[key] = handle
        # Not kept in a list: `running` is the tracker shutdown() waits on, and
        # a second list of finished Thread objects would only grow forever on a
        # worker that stays up for weeks.
        threading.Thread(target=self._run_guarded,
                         args=(project, ticket, handle),
                         name="run-" + key, daemon=True).start()

    def _run_guarded(self, project, ticket, handle: RunHandle) -> None:
        try:
            self._run_stage(project, ticket, handle)
        except Exception as exc:                     # never lose a worker thread
            LOG.exception("stage run for %s crashed: %s", handle.key, exc)
            self.release(handle.claim_id, OUTCOME_FAILED)
            self.note_failure(handle, ticket, "worker error: %s" % exc)
        finally:
            with self.lock:
                self.running.pop(handle.key, None)
            with self.state.lock:
                if self.state.children.pop(handle.key, None) is not None:
                    self.state.save()

    def _run_stage(self, project, ticket, handle: RunHandle) -> None:
        argv, prompt = self.build_command(project, ticket, handle.stage)
        argv = resolve_argv(argv, self.cfg["prompt_mode"])
        env = dict(os.environ)
        env.update({str(k): str(v) for k, v in self.cfg["env"].items()})
        # Handed to the child so a stage script can find the board without
        # having the URL compiled into it.
        env["TICKET_BOARD_SERVER"] = self.board.base
        env["TICKET_BOARD_PROJECT"] = project["key"]
        env["TICKET_BOARD_TICKET"] = handle.ticket_id
        env["TICKET_BOARD_STAGE"] = handle.stage

        LOG.info("starting %s stage for %s in %s (log: %s)",
                 handle.stage, handle.ticket_id, project["path"], handle.log_path)
        try:
            log_file = open(handle.log_path, "wb")
        except OSError as exc:
            LOG.error("cannot open run log %s: %s", handle.log_path, exc)
            self.release(handle.claim_id, OUTCOME_FAILED)
            self.note_failure(handle, ticket, "cannot open run log: %s" % exc)
            return

        with log_file:
            shown = [a if a is not prompt else "<prompt below>" for a in argv]
            header = ("# command: " + " ".join(shown) + "\n"
                      "# started: " + time.strftime("%Y-%m-%d %H:%M:%S") + "\n"
                      "--- prompt ---\n" + prompt + "\n" + RUN_OUTPUT_MARKER + "\n")
            log_file.write(header.encode("utf-8", "replace"))
            log_file.flush()
            try:
                proc = subprocess.Popen(
                    argv,
                    cwd=project["path"] or None,
                    env=env,
                    stdin=subprocess.PIPE if self.cfg["prompt_mode"] == "stdin"
                          else subprocess.DEVNULL,
                    stdout=log_file,
                    stderr=subprocess.STDOUT,
                    # Its own process group / new Windows process group, so a
                    # timeout or a lost claim can take down the CLI together with
                    # every shell, compiler and test runner it started.
                    **child_spawn_kwargs()
                )
            except (OSError, ValueError) as exc:
                LOG.error("cannot start %s: %s", argv[0], exc)
                self.release(handle.claim_id, OUTCOME_FAILED)
                self.note_failure(handle, ticket, "cannot start %s: %s" % (argv[0], exc))
                return

            handle.proc = proc
            # Windows only, and it must happen before the child gets far enough to
            # spawn anything of its own: this is what makes the whole tree killable.
            attach_job(proc)
            handle.pgid = child_group_id(proc)
            # Recorded immediately so a worker crash leaves a trail to clean up.
            # The gap between Popen returning and this write is not zero, but it
            # is a few instructions wide; anything larger would need the child
            # to write its own pid file, which not every CLI can be asked to do.
            with self.state.lock:
                self.state.children[handle.key] = ChildRecord(
                    key=handle.key, ticket_id=handle.ticket_id, stage=handle.stage,
                    pid=proc.pid, pgid=handle.pgid, started=handle.started,
                    command=argv[0], claim_id=handle.claim_id,
                    log_path=handle.log_path)
                self.state.save()

            if self.cfg["prompt_mode"] == "stdin" and proc.stdin is not None:
                try:
                    proc.stdin.write(prompt.encode("utf-8"))
                    proc.stdin.close()
                except OSError as exc:
                    LOG.warning("could not send the prompt on stdin: %s", exc)

            try:
                rc = self.supervise(handle, proc)
            finally:
                # Closing the job handle is not just tidiness: with
                # KILL_ON_JOB_CLOSE it also reaps anything the CLI left behind
                # after exiting normally, which is the case the POSIX path relies
                # on the process group for. No-op when the job was terminated.
                release_job(proc.pid)

        self.finish(project, ticket, handle, rc)

    def supervise(self, handle: RunHandle, proc) -> int:
        """Wait for the child, renewing the claim and enforcing the timeout."""
        next_renew = time.time() + self.cfg["renew_s"]
        while True:
            try:
                return proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                pass
            now = time.time()
            if self.stop.is_set() and not handle.kill_reason:
                handle.kill_reason = SHUTDOWN_REASON
                kill_group(handle.pgid)
            if now >= handle.hard_deadline and not handle.kill_reason:
                handle.kill_reason = "stage timeout after " + _duration(
                    now - handle.started)
                LOG.warning("%s: %s; killing process group %d",
                            handle.key, handle.kill_reason, handle.pgid)
                kill_group(handle.pgid)
            if now >= next_renew and not handle.kill_reason:
                next_renew = now + self.cfg["renew_s"]
                self.renew(handle)
            if now >= handle.claim_deadline and not handle.kill_reason:
                # The claim has certainly expired, so another session may pick
                # the ticket up at any moment. Two runs in one working tree is
                # the one outcome worth killing a healthy child to avoid.
                handle.kill_reason = "claim expired"
                LOG.warning("%s: claim expired; killing process group %d",
                            handle.key, handle.pgid)
                kill_group(handle.pgid)

    def renew(self, handle: RunHandle) -> None:
        try:
            status, obj = self.board.post("/api/claim/renew",
                                          {"claim_id": handle.claim_id})
        except ServerDown:
            # Do not kill on a network blip. The claim deadline is the honest
            # guard: if the server really is gone long enough for the TTL to
            # lapse, supervise() stops the child then.
            return
        if status in (404, 409, 410):
            handle.kill_reason = "claim lost (HTTP %s)" % status
            LOG.warning("%s: claim was taken away; killing process group %d",
                        handle.key, handle.pgid)
            kill_group(handle.pgid)
            return
        if status >= 300:
            LOG.warning("claim renewal for %s returned HTTP %s", handle.key, status)
            return
        ttl = 0.0
        if isinstance(obj, dict):
            try:
                ttl = float(obj.get("ttl_s") or 0)
            except (TypeError, ValueError):
                ttl = 0.0
        handle.claim_deadline = time.time() + (ttl if ttl > 0 else self.cfg["renew_s"] * 2)

    def finish(self, project, ticket, handle: RunHandle, rc: int) -> None:
        if handle.kill_reason == SHUTDOWN_REASON:
            # The operator stopped the worker; the stage did not fail on its
            # own merits. Counting this as an attempt would let a few restarts
            # exhaust the retry budget of work that was never actually tried.
            LOG.info("%s stage for %s was interrupted by shutdown; it stays queued",
                     handle.stage, handle.ticket_id)
            self.release(handle.claim_id, OUTCOME_FAILED)
            return
        if handle.kill_reason:
            self.release(handle.claim_id, OUTCOME_FAILED)
            self.note_failure(handle, ticket, handle.kill_reason)
            return
        if rc != 0:
            # Negative return codes are "killed by signal N" and are just as
            # much a failure as a non-zero exit.
            reason = ("exited with status %d" % rc) if rc > 0 else (
                "killed by signal %d" % -rc)
            LOG.warning("%s stage for %s %s", handle.stage, handle.ticket_id, reason)
            self.release(handle.claim_id, OUTCOME_FAILED)
            self.note_failure(handle, ticket, reason)
            return
        posted = self.stage_posted(project["key"], handle.ticket_id, handle.stage,
                                   ticket.get("status"))
        if posted is False:
            reason = "exited cleanly without posting a %s result" % handle.stage
            LOG.warning("%s stage for %s %s", handle.stage, handle.ticket_id, reason)
            self.release(handle.claim_id, OUTCOME_FAILED)
            self.note_failure(handle, ticket, reason)
            return
        LOG.info("%s stage for %s finished in %.0fs",
                 handle.stage, handle.ticket_id, time.time() - handle.started)
        self.release(handle.claim_id, OUTCOME_DONE)
        with self.state.lock:
            if self.state.failures.pop(handle.key, None) is not None:
                self.state.save()

    def stage_posted(self, project_key, ticket_id, stage, previous_status):
        """True/False/None (unknown) for "did the run write its result?".

        A CLI that exits 0 having written nothing leaves the ticket exactly
        where it was, so the next reconcile starts it again - and again. The
        check is what turns that loop into a counted failure.
        """
        try:
            _, obj = self.board.get("/api/tickets?project=" +
                                    urllib.parse.quote(project_key))
        except ServerDown:
            return None            # give the run the benefit of the doubt
        for row in _rows(obj, "tickets"):
            ticket = norm_ticket(row)
            if str(ticket.get("id")) != ticket_id:
                continue
            if ticket.get("status") != previous_status:
                return True
            field = STAGE_FIELD.get(stage, stage)
            return bool(str(ticket.get(field) or "").strip())
        return None                # deleted while running; nothing to retry

    def note_failure(self, handle: RunHandle, ticket, reason: str) -> None:
        """Count a failure, schedule a retry, or give up and say so."""
        key = handle.key
        with self.state.lock:
            record = self.state.failures.get(key) or {"attempts": 0}
            record["attempts"] = int(record.get("attempts") or 0) + 1
            record["reason"] = reason
            record["status"] = ticket.get("status")
            attempts = record["attempts"]
            if attempts >= self.cfg["max_attempts"]:
                record["given_up"] = True
                record["next_at"] = 0
            else:
                delay = min(self.cfg["backoff_cap_s"],
                            self.cfg["backoff_base_s"] * (2 ** (attempts - 1)))
                delay *= 0.85 + 0.3 * random.random()
                record["given_up"] = False
                record["next_at"] = time.time() + delay
            self.state.failures[key] = record
            self.state.save()

        if record.get("given_up"):
            LOG.error("giving up on the %s stage for %s after %d attempts: %s",
                      handle.stage, handle.ticket_id, attempts, reason)
            tail = tail_text(handle.log_path)
            message = ("Automation stopped after %d failed attempts at the %s "
                       "stage. Last failure: %s. Full output: %s"
                       % (attempts, handle.stage, reason, handle.log_path))
            if tail:
                message += "\n\nLast lines of the run:\n\n```\n" + tail + "\n```"
            message += ("\n\nNothing will retry on its own. Comment on this "
                        "ticket, or move it, once the cause is dealt with and "
                        "the worker will try again.")
            self.comment(handle.ticket_id, message)
        else:
            wait = max(0.0, float(record["next_at"]) - time.time())
            LOG.warning("%s stage for %s failed (%s); attempt %d of %d, "
                        "retrying in %.0fs", handle.stage, handle.ticket_id,
                        reason, attempts, self.cfg["max_attempts"], wait)

    # -- the prompt --------------------------------------------------------

    def build_command(self, project, ticket, stage):
        prompt = self.build_prompt(project, ticket, stage)
        argv = [self.cfg["command"]] + list(self.cfg["flags"])
        model = self.stage_model(stage)
        if model and self.cfg["model_flag"]:
            argv += [self.cfg["model_flag"], model]
        if self.cfg["prompt_mode"] == "arg":
            argv.append(prompt)
        return argv, prompt

    def build_prompt(self, project, ticket, stage) -> str:
        instructions = {
            "cause": ("Investigate and write the root-cause analysis. Post it with "
                      "the set_cause action. Do not write or apply a fix."),
            "solution": ("Propose how to fix this, given the accepted root cause. "
                         "Post the proposal with the set_solution action. Do not "
                         "implement it yet."),
            "fix": ("Implement the approved solution in this working directory, "
                    "then post what you changed with the set_fix action, "
                    "including the deploy state."),
        }
        lines = [
            "You are handling one stage of one ticket on a local Gira.",
            "",
            "Ticket: %s" % ticket.get("id"),
            "Project: %s (%s)" % (project["key"], project["name"]),
            "Working directory: %s" % (project["path"] or os.getcwd()),
            "Stage: %s" % stage,
            "Board API: %s" % self.board.base,
            "",
            "Title: %s" % _one_line(ticket.get("title"), 200),
        ]
        if ticket.get("area"):
            lines.append("Area: %s" % _one_line(ticket.get("area"), 80))
        if ticket.get("sev"):
            lines.append("Severity: %s" % _one_line(ticket.get("sev"), 20))
        body = str(ticket.get("body") or "").strip()
        if body:
            lines += ["", "Report:", _clip(body, 4000)]
        if stage in ("solution", "fix") and ticket.get("cause"):
            lines += ["", "Accepted root cause:", _clip(str(ticket["cause"]), 2000)]
        if stage == "fix" and ticket.get("solution"):
            lines += ["", "Approved solution:", _clip(str(ticket["solution"]), 2000)]
        lines += [
            "",
            "What to do: %s" % instructions[stage],
            "",
            "How to talk to the board: GET %s/connect for the protocol and "
            "GET %s/api/contract for the machine-readable action list. Post "
            "results to %s/api/tickets." % (self.board.base, self.board.base,
                                            self.board.base),
            "",
            "Rules:",
            "- Do exactly this one stage, then stop. Do not continue into the "
            "next stage.",
            "- Never call approve_cause, approve_solution or qa_pass. Those are "
            "the human review gates and are not yours to cross.",
            "- A claim on this ticket is already held for you; do not claim it "
            "again, and do not release it.",
        ]
        lang = project.get("lang") or "mixed"
        if lang and lang != "mixed":
            lines.append("- Write prose in the project's working language "
                         "('%s'). Status names, deploy values and other "
                         "identifiers stay exactly as they are." % lang)
        return "\n".join(lines)

    # -- main loop ---------------------------------------------------------

    def run(self, once=False) -> int:
        self.recover_from_state()
        self.prime_cursor()
        next_reconcile = 0.0
        while not self.stop.is_set():
            now = time.time()
            if now >= next_reconcile:
                try:
                    stale = self.reconcile()
                except ServerDown:
                    self.board.backoff_wait(self.stop)
                    continue
                # A stage_mismatch means our ticket list was behind. One quick
                # extra pass picks the work up; the small delay stops that from
                # becoming a tight loop if the board keeps disagreeing.
                next_reconcile = time.time() + (2.0 if stale else self.cfg["reconcile_s"])
            if once:
                # A single pass still owns the runs it just started: wait them
                # out rather than killing work that is a second old.
                while not self.stop.is_set():
                    with self.lock:
                        if not self.running:
                            break
                    time.sleep(1.0)
                break
            if time.time() >= self._presence_due:
                self.post_presence(self._presence_projects)
                self._presence_due = time.time() + self.cfg["presence_s"]
            try:
                woke = self.poll_events()
            except ServerDown:
                self.board.backoff_wait(self.stop)
                continue
            if woke:
                next_reconcile = 0.0
        self.shutdown()
        return 0

    def shutdown(self) -> None:
        with self.lock:
            handles = list(self.running.values())
        if handles:
            LOG.info("stopping %d run(s) in flight", len(handles))
        for handle in handles:
            if not handle.kill_reason:
                handle.kill_reason = SHUTDOWN_REASON
            kill_group(handle.pgid)
        deadline = time.time() + 20
        while time.time() < deadline:
            with self.lock:
                if not self.running:
                    break
            time.sleep(0.2)
        # Anything still recorded had its process killed above; hand the claims
        # back so the board does not have to wait out their TTL.
        with self.state.lock:
            leftovers = list(self.state.children.values())
        for child in leftovers:
            self.release(child.claim_id, OUTCOME_FAILED)
        with self.state.lock:
            self.state.children.clear()
            self.state.save()


# --------------------------------------------------------------------------
# Odds and ends
# --------------------------------------------------------------------------

def _same_command(running: str, recorded: str) -> bool:
    """Loose match between a recorded command and what ps reports now."""
    recorded = (recorded or "").strip()
    if not recorded:
        return False
    base = os.path.basename(recorded)
    return recorded in running or (bool(base) and base in running)


def _max_seq(obj, current: int) -> int:
    best = current
    for event in _rows(obj, "events", "rows", "items"):
        if not isinstance(event, dict):
            continue
        try:
            seq = int(event.get("seq") or 0)
        except (TypeError, ValueError):
            continue
        if seq > best:
            best = seq
    if isinstance(obj, dict):
        for key in ("seq", "_seq", "last_seq", "cursor", "until"):
            try:
                value = int(obj.get(key) or 0)
            except (TypeError, ValueError):
                continue
            if value > best:
                best = value
    return best


def _duration(seconds: float) -> str:
    if seconds < 120:
        return "%.0f seconds" % seconds
    return "%.0f minutes" % (seconds / 60.0)


def _int_or(value, fallback):
    try:
        return int(value)
    except (TypeError, ValueError):
        return fallback


def _one_line(value, limit):
    text = " ".join(str(value or "").split())
    return text[:limit]


def _clip(text, limit):
    text = str(text or "")
    if len(text) <= limit:
        return text
    return text[:limit] + "\n[... truncated ...]"


def setup_logging(verbose: bool, log_file: str) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    handlers = [logging.StreamHandler(sys.stderr)]
    if log_file:
        try:
            os.makedirs(os.path.dirname(os.path.abspath(log_file)), exist_ok=True)
            handlers.append(logging.FileHandler(log_file, encoding="utf-8"))
        except OSError as exc:
            print("cannot open log file %s: %s" % (log_file, exc), file=sys.stderr)
    logging.basicConfig(level=level, handlers=handlers,
                        format="%(asctime)s %(levelname)-7s %(message)s",
                        datefmt="%Y-%m-%d %H:%M:%S")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Ticket board background worker")
    parser.add_argument("--config", default="worker.json",
                        help="path to the worker configuration (default: worker.json)")
    parser.add_argument("--server", default="",
                        help="override the server URL from the config")
    parser.add_argument("--once", action="store_true",
                        help="run a single reconcile pass and exit")
    parser.add_argument("--verbose", action="store_true")
    parser.add_argument("--print-config", action="store_true",
                        help="print a starting configuration file and exit")
    args = parser.parse_args(argv)

    if args.print_config:
        print(config_template())
        return 0

    setup_logging(args.verbose, "")
    try:
        cfg = load_config(args.config)
    except FileNotFoundError:
        print("no config at %s. Start from this:\n" % args.config, file=sys.stderr)
        print(config_template(), file=sys.stderr)
        return 2
    except (ValueError, OSError) as exc:
        print("bad config %s: %s" % (args.config, exc), file=sys.stderr)
        return 2

    if args.server:
        cfg["server"] = args.server
    if not cfg["command"]:
        print("config 'command' is empty: set it to the AI CLI you want the "
              "worker to run.", file=sys.stderr)
        return 2

    setup_logging(args.verbose, cfg["log_file"])
    worker = Worker(cfg)

    def handle_signal(signum, _frame):
        # Only set the flag here. Doing the shutdown work inside a signal
        # handler would run it on whichever thread caught the signal, in the
        # middle of whatever that thread was doing.
        LOG.info("signal %d received; finishing up", signum)
        worker.stop.set()

    signal.signal(signal.SIGINT, handle_signal)
    signal.signal(signal.SIGTERM, handle_signal)

    LOG.info("worker attached to %s, max_concurrent=%d",
             cfg["server"], cfg["max_concurrent"])
    return worker.run(once=args.once)


if __name__ == "__main__":
    sys.exit(main())
