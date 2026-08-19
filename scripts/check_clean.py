#!/usr/bin/env python3
"""Release gate: refuse to publish if anything private is in the tree or in git.

Run from the repository root:

    python3 scripts/check_clean.py

Exit status 0 means the tree looks safe to publish; anything else means stop.

Two things this checks that a casual look does not:

* **Git history, not just the working tree.** A term deleted in a later commit is
  still readable in the earlier one via `git log -p`, on the commit page, and in
  every clone. Author and committer identity live in commit objects, which no file
  walk can reach. A gate blind to .git is worse than no gate, because it is believed.
* **A private word list that is never committed.** scripts/private_words.txt is
  gitignored, so personal terms can be checked without publishing the list of them.

Written in Python rather than shell so it runs the same on Windows, macOS and Linux.
"""
import os
import re
import subprocess
import sys

# Any East Asian script or punctuation. Includes punctuation and fullwidth forms
# deliberately: a file containing only ideographic punctuation would otherwise slip
# past a check that looks for ideographs alone.
#
# Written as escapes, not literal characters: this file would otherwise fail
# its own check, which is a confusing way to learn the check works.
CJK = re.compile(
    "[\u2E80-\u2EFF\u3000-\u303F\u3040-\u30FF\u3400-\u4DBF"
    "\u4E00-\u9FFF\uAC00-\uD7AF\uF900-\uFAFF\uFF00-\uFFEF]")

RUNTIME_SUFFIXES = (".db", ".db-wal", ".db-shm", ".log")
RUNTIME_NAMES = ("worker.json", "board.json")
SKIP_DIRS = {".git", "__pycache__", "node_modules", ".venv"}
WORDS_FILE = os.path.join("scripts", "private_words.txt")

fails = []


def fail(msg):
    fails.append(msg)
    print("FAIL  " + msg)


def walk_files():
    for root, dirs, files in os.walk("."):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        for name in files:
            yield os.path.join(root, name)


def read_text(path):
    try:
        with open(path, encoding="utf-8") as fh:
            return fh.read()
    except (UnicodeDecodeError, OSError):
        return None


def git(*args):
    try:
        out = subprocess.run(["git"] + list(args), stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, timeout=120)
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode != 0:
        return None
    return out.stdout.decode("utf-8", "replace")


def publishable(path):
    """Whether git would actually publish this path.

    A file .gitignore already excludes cannot reach the remote, so flagging it is a
    false alarm -- and it would fire for every contributor who has ever run the demo,
    which trains people to ignore the gate. What matters is what git would carry.

    Tracked beats ignored: .gitignore has no effect on a file already in the index,
    so a `git add -f board.json` publishes it while check-ignore still calls it
    ignored. That is precisely the case worth catching, so test tracked first.
    """
    if git("ls-files", "--error-unmatch", path) is not None:
        return True
    return git("check-ignore", "-q", path) is None


def check_runtime_files():
    for path in walk_files():
        name = os.path.basename(path)
        if name.endswith(RUNTIME_SUFFIXES) or name in RUNTIME_NAMES:
            if publishable(path):
                fail("runtime file would be published: %s" % path)


def check_cjk():
    for path in walk_files():
        text = read_text(path)
        if text and CJK.search(text):
            fail("East Asian characters in: %s" % path)


def check_private_words():
    if not os.path.exists(WORDS_FILE):
        print("      no private word list at %s - that check was skipped" % WORDS_FILE)
        return
    with open(WORDS_FILE, encoding="utf-8") as fh:
        words = [w.strip() for w in fh if w.strip()]
    if not words:
        return

    tracked = git("ls-files", "-z")
    if tracked is not None and WORDS_FILE.replace(os.sep, "/") in tracked:
        fail("%s is tracked by git; it must stay ignored" % WORDS_FILE)

    tree = []
    for path in walk_files():
        if os.path.normpath(path) == os.path.normpath("./" + WORDS_FILE):
            continue
        text = read_text(path)
        if text:
            tree.append((path, text.lower()))

    objects = []
    listing = git("rev-list", "--objects", "--all")
    if listing:
        seen = set()
        for line in listing.splitlines():
            sha = line.split(" ", 1)[0].strip()
            if sha and sha not in seen:
                seen.add(sha)
                objects.append(sha)

    blobs = []
    for sha in objects:
        body = git("cat-file", "-p", sha)
        if body:
            blobs.append((sha, body.lower()))

    for word in words:
        needle = word.lower()
        hits = [p for p, text in tree if needle in text]
        if hits:
            fail('private term "%s" in working tree: %s' % (word, ", ".join(hits[:5])))
        ghits = [sha for sha, body in blobs if needle in body]
        if ghits:
            fail('private term "%s" inside git history, objects: %s'
                 % (word, ", ".join(ghits[:5])))


def main():
    if not os.path.isdir(".git") and not os.path.exists("board.py"):
        print("Run this from the repository root.")
        return 2
    check_runtime_files()
    check_cjk()
    check_private_words()
    print("")
    print("Checked: runtime files, East Asian characters, private terms in both the")
    print("working tree and every reachable git object.")
    print("")
    if fails:
        print("FAIL  do not publish. %d problem(s) above." % len(fails))
        return 1
    print("PASS  tree looks clean.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
