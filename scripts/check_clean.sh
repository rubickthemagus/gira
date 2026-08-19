#!/bin/sh
# Release gate. Any hit here means the tree is NOT safe to publish.
# Run from the repository root:  ./scripts/check_clean.sh
set -u
FAIL=0
say() { printf '%s\n' "$*"; }

# Files that must never be tracked at all.
for pat in '*.db' '*.log' 'worker.json' 'board.json'; do
  found=$(find . -name "$pat" -not -path './.git/*' 2>/dev/null)
  if [ -n "$found" ]; then say "FAIL  runtime file present: $found"; FAIL=1; fi
done

# Any East Asian script or punctuation is a leak signal: this project ships English
# only, so a single such character means text was carried over from somewhere else.
#
# The scan runs in Python rather than `grep -P` on purpose. PCRE support in grep is
# not portable -- it is absent or disabled on a number of systems -- and when it is
# missing the command fails, prints nothing, and this gate reports PASS while having
# checked nothing at all. A release gate that can silently do nothing is worse than
# no gate, so this uses the Python that running the project already requires.
cjk=$(python3 - <<'PYEOF'
import os, re, sys
RANGE = re.compile(
    "[\u2E80-\u2EFF\u3000-\u303F\u3040-\u30FF\u3400-\u4DBF"
    "\u4E00-\u9FFF\uAC00-\uD7AF\uF900-\uFAFF\uFF00-\uFFEF]")
bad = []
for root, dirs, files in os.walk("."):
    dirs[:] = [d for d in dirs if d not in (".git", "__pycache__")]
    for fn in files:
        p = os.path.join(root, fn)
        try:
            with open(p, encoding="utf-8") as fh:
                if RANGE.search(fh.read()):
                    bad.append(p)
        except (UnicodeDecodeError, OSError):
            continue
print("\n".join(bad))
PYEOF
)
if [ -n "$cjk" ]; then say "FAIL  East Asian characters found in:"; say "$cjk"; FAIL=1; fi

say ""
say "Checked: runtime files, CJK characters."
say "NOTE: this script also takes a private word list at scripts/private_words.txt"
say "      (one term per line, gitignored) so personal terms can be checked"
say "      without committing them."
if [ -f scripts/private_words.txt ]; then
  # Scans the WORKING TREE and EVERY GIT OBJECT.
  #
  # Scanning only the working tree is the mistake that nearly published this
  # repository twice: a term removed in a later commit is still readable in the
  # earlier one via `git log -p`, on the GitHub commit page, and in every clone.
  # Author and committer identity live in commit objects, which no file walk can
  # reach either. A gate that reports PASS while blind to .git is worse than no
  # gate, because it is believed.
  while IFS= read -r w; do
    [ -z "$w" ] && continue
    hit=$(find . -type f -not -path './.git/*' \
          -not -path './scripts/private_words.txt' -print0 2>/dev/null \
          | xargs -0 grep -ril -- "$w" 2>/dev/null)
    if [ -n "$hit" ]; then say "FAIL  private term \"$w\" in working tree: $hit"; FAIL=1; fi
    if [ -d .git ]; then
      # Every reachable object: blobs (file contents at every revision), commits
      # (author/committer/message) and tags.
      ghit=$(git rev-list --objects --all 2>/dev/null | awk '{print $1}' | sort -u \
             | while read -r o; do
                 git cat-file -p "$o" 2>/dev/null | grep -qi -- "$w" && echo "$o"
               done | head -5)
      if [ -n "$ghit" ]; then
        say "FAIL  private term \"$w\" inside git history, objects: $ghit"; FAIL=1
      fi
    fi
  done < scripts/private_words.txt
else
  say "      (no private word list found - skipping that check)"
fi

say ""
if [ "$FAIL" -eq 0 ]; then say "PASS  tree looks clean."; else say "FAIL  do not publish."; fi
exit $FAIL
