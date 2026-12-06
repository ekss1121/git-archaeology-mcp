"""Build a small, fully scripted git repository in a tmp dir.

History (all dates fixed, authors alternate Alice/Bob):

  1. Alice 2026-01-05  add code.py (5 lines) + other.py     "Initial commit"
  2. Bob   2026-02-10  rewrite code.py lines 3-4 (caching)  "Speed up greet…" (Fixes #12)
  3. Alice 2026-03-01  rename code.py -> main.py            "Rename code.py to main.py"
  4. Bob   2026-03-15  touch main.py AND other.py           "Add timeout handling" (URL + #34)
  5. Alice 2026-04-01  touch other.py alone                 "Tidy other.py"
  6. Bob   2026-04-10  (branch bob/extra) add extra.py      "Add extra module"
  7. Alice 2026-04-20  merge bob/extra --no-ff              "Merge pull request #7…"

main.py at HEAD (6 lines):
  1  # greet helper            <- Alice, commit 1
  2  def greet(name):           <- Alice, commit 1
  3      cached = load_cached() <- Bob,   commit 2
  4      greeting = cached[…]   <- Bob,   commit 2
  5      return f"{greeting}…"  <- Alice, commit 1
  6      # timeout: caller      <- Bob,   commit 4
"""

from __future__ import annotations

import os
import subprocess

import pytest

ALICE = ("Alice", "alice@example.com")
BOB = ("Bob", "bob@example.com")

CODE_V1 = (
    "# greet helper\n"
    "def greet(name):\n"
    "    config = load_config()\n"
    "    greeting = config['greeting']\n"
    "    return f\"{greeting}, {name}!\"\n"
)

CODE_V2 = (
    "# greet helper\n"
    "def greet(name):\n"
    "    cached = load_cached_config()\n"
    "    greeting = cached['greeting']\n"
    "    return f\"{greeting}, {name}!\"\n"
)

CODE_V3 = CODE_V2 + "    # timeout handled by caller\n"

OTHER_V1 = "VALUE = 1\nOTHER = 2\n"
OTHER_V2 = "VALUE = 10\nOTHER = 2\n"
OTHER_V3 = "VALUE = 10\nOTHER = 3\n"


def _git(repo, *args, author=None, date=None, check=True):
    env = {**os.environ}
    if author is not None:
        env["GIT_AUTHOR_NAME"], env["GIT_AUTHOR_EMAIL"] = author
        env["GIT_COMMITTER_NAME"], env["GIT_COMMITTER_EMAIL"] = author
    if date is not None:
        env["GIT_AUTHOR_DATE"] = date
        env["GIT_COMMITTER_DATE"] = date
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True, text=True, env=env,
    )
    if check and proc.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {proc.stderr}")
    return proc


def _commit(repo, files, message, author, date, body=None):
    for rel, content in files.items():
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            target.write_bytes(content)
        else:
            target.write_text(content)
    _git(repo, "add", "-A")
    args = ["commit", "-q", "-m", message]
    if body:
        args += ["-m", body]
    _git(repo, *args, author=author, date=date)
    return _git(repo, "rev-parse", "HEAD").stdout.strip()


@pytest.fixture()
def repo(tmp_path):
    root = tmp_path / "fixture"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "commit.gpgsign", "false")

    shas = {}
    shas["c1"] = _commit(
        root, {"code.py": CODE_V1, "other.py": OTHER_V1},
        "Initial commit: add greet helper", ALICE, "2026-01-05 10:00:00 +0000",
    )
    shas["c2"] = _commit(
        root, {"code.py": CODE_V2},
        "Speed up greet with caching", BOB, "2026-02-10 10:00:00 +0000",
        body="The naive version re-read the config on every call.\n\nFixes #12",
    )
    _git(root, "mv", "code.py", "main.py")
    _git(root, "commit", "-q", "-m", "Rename code.py to main.py",
         author=ALICE, date="2026-03-01 10:00:00 +0000")
    shas["c3"] = _git(root, "rev-parse", "HEAD").stdout.strip()
    shas["c4"] = _commit(
        root, {"main.py": CODE_V3, "other.py": OTHER_V2},
        "Add timeout handling", BOB, "2026-03-15 10:00:00 +0000",
        body="See https://example.com/issues/34 for context.\n\nRefs #34",
    )
    shas["c5"] = _commit(
        root, {"other.py": OTHER_V3},
        "Tidy other.py", ALICE, "2026-04-01 10:00:00 +0000",
    )
    _git(root, "checkout", "-q", "-b", "bob/extra")
    shas["c6"] = _commit(
        root, {"extra.py": "EXTRA = True\n"},
        "Add extra module", BOB, "2026-04-10 10:00:00 +0000",
    )
    _git(root, "checkout", "-q", "main")
    _git(root, "merge", "-q", "--no-ff", "bob/extra",
         "-m", "Merge pull request #7 from bob/extra",
         author=ALICE, date="2026-04-20 10:00:00 +0000")
    shas["merge"] = _git(root, "rev-parse", "HEAD").stdout.strip()

    return {"root": str(root), "shas": shas}


@pytest.fixture()
def empty_repo(tmp_path):
    root = tmp_path / "empty"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    return str(root)
