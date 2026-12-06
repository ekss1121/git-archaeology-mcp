"""Thin, read-only wrapper around the local `git` CLI.

Everything here shells out to `git` with a fixed allowlist of read-only
subcommands (log / blame / show / diff-tree / diff / rev-parse /
ls-files). Nothing in this module can modify a repository: no index or
working-tree writes, no ref updates.

Parsing uses porcelain / `-z` / control-character-separated formats so
that unusual file names and commit messages do not break the parsers.
"""

from __future__ import annotations

import os
import re
import subprocess
from datetime import datetime, timezone

ENV_VAR = "GIT_ARCHAEOLOGY_REPO"
ZERO_SHA = "0" * 40

_GIT_TIMEOUT = 60  # seconds; generous for big repos, still bounded

# Field / record separators for --format strings. Commit messages and
# file names essentially never contain these control characters.
FS = "\x1f"
RS = "\x1e"


class GitError(Exception):
    """A git command failed or the repository is unusable."""


# --- repository resolution ---------------------------------------------------


def resolve_repo(repo_path: str | None) -> str:
    """Resolve the repo to work on: explicit argument wins, then the
    GIT_ARCHAEOLOGY_REPO environment variable. Returns the absolute
    path of the repository's top level."""
    candidate = repo_path or os.environ.get(ENV_VAR)
    if not candidate:
        raise ValueError(
            f"No repository configured: pass a repo_path argument or set "
            f"the {ENV_VAR} environment variable."
        )
    candidate = os.path.realpath(os.path.expanduser(candidate))
    if not os.path.exists(candidate):
        raise ValueError(f"Repository path does not exist: {candidate}")
    # check=False turns a non-zero rev-parse exit into "", which is the
    # only case that means "not a repository". GitError (timeout, git not
    # found on PATH) propagates with its own message so users are not
    # sent debugging the wrong thing.
    top = run_git_at(candidate, ["rev-parse", "--show-toplevel"], check=False)
    if not top:
        raise ValueError(f"Not a git repository: {candidate}")
    return os.path.realpath(top)


def require_commits(root: str) -> None:
    """Raise a clear error for an empty repository (no HEAD commit)."""
    out = run_git_at(root, ["rev-parse", "--verify", "--quiet", "HEAD"],
                     check=False)
    if not out:
        raise ValueError(
            "Repository has no commits yet — there is no history to dig through."
        )


def is_shallow(root: str) -> bool:
    return run_git_at(
        root, ["rev-parse", "--is-shallow-repository"], check=False
    ) == "true"


def repo_relative(root: str, path: str) -> str:
    """Normalize a user-supplied path to a repo-relative POSIX path.
    Accepts paths relative to the repo root or absolute paths inside it."""
    if os.path.isabs(path):
        path = os.path.relpath(os.path.realpath(path), root)
    path = path.replace(os.sep, "/")
    if path.startswith("./"):
        path = path[2:]
    return path.rstrip("/") or "."


def path_exists_in_repo(root: str, rel: str) -> bool:
    if rel == ".":
        return True
    out = run_git_at(root, ["ls-files", "--", rel], check=False)
    if out:
        return True
    # Directories do not appear in ls-files; probe with a trailing slash
    # via ls-tree instead.
    out = run_git_at(
        root, ["ls-tree", "--name-only", "HEAD", "--", rel], check=False
    )
    return bool(out)


def is_binary_file(root: str, rel: str) -> bool:
    """Sniff the working-tree copy for a NUL byte (git's own heuristic)."""
    full = os.path.join(root, rel)
    if not os.path.isfile(full):
        return False
    try:
        with open(full, "rb") as fh:
            return b"\0" in fh.read(8192)
    except OSError:
        return False


# --- subprocess plumbing -----------------------------------------------------


def run_git_at(cwd: str, args: list[str], check: bool = True) -> str:
    """Run `git -C <cwd> -c core.quotepath=false <args>` and return stdout
    (stripped). With check=False, return "" on failure instead of raising."""
    cmd = ["git", "--no-pager", "-C", cwd, "-c", "core.quotepath=false", *args]
    try:
        proc = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=_GIT_TIMEOUT,
        )
    except FileNotFoundError as exc:
        raise GitError("The `git` executable was not found on PATH.") from exc
    except subprocess.TimeoutExpired as exc:
        raise GitError(
            f"git {' '.join(args[:2])} timed out after {_GIT_TIMEOUT}s."
        ) from exc
    if proc.returncode != 0:
        if not check:
            return ""
        detail = (proc.stderr or proc.stdout or "").strip().splitlines()
        raise GitError(
            f"git {' '.join(args[:3])} failed: "
            f"{detail[0] if detail else 'unknown error'}"
        )
    # Blame porcelain needs byte-exact line structure; everything else
    # tolerates trimming — but only plain whitespace: str.strip() would
    # also eat the \x1e/\x1f record separators used by our --format
    # strings (Python counts them as whitespace).
    if args[:1] == ["blame"]:
        return proc.stdout
    return proc.stdout.strip(" \t\r\n")


def git(root: str, *args: str, check: bool = True) -> str:
    return run_git_at(root, list(args), check=check)


# --- blame -------------------------------------------------------------------

# Header: "<sha> <orig> <final> [<group-size>]" — the group size is
# only printed on the first line of a same-commit run.
_BLAME_HEADER = re.compile(r"^([0-9a-f]{40}) (\d+) (\d+)(?: \d+)?$")


def _tz_from_offset(offset: str) -> timezone:
    try:
        sign = 1 if offset[0] == "+" else -1
        hours, minutes = int(offset[1:3]), int(offset[3:5])
        from datetime import timedelta

        return timezone(sign * timedelta(hours=hours, minutes=minutes))
    except Exception:
        return timezone.utc


def parse_blame_porcelain(text: str) -> list[dict]:
    """Parse `git blame --porcelain` output into one dict per line.

    Porcelain emits the author/summary detail fields only the first
    time each commit appears in the output; later blocks for the same
    commit carry just the header and the content line. Details are
    therefore cached by SHA and merged into every entry."""
    entries: list[dict] = []
    details_by_sha: dict[str, dict] = {}
    current: dict | None = None

    def flush() -> None:
        nonlocal current
        if current is None:
            return
        sha = current["sha"]
        details = details_by_sha.setdefault(sha, {})
        for key in ("author", "author_email", "author_time", "author_tz",
                    "summary"):
            if key in current:
                details[key] = current[key]
        merged = {**details, **current}
        entries.append(merged)
        current = None

    for raw in text.splitlines():
        header = _BLAME_HEADER.match(raw)
        if header:
            flush()
            current = {
                "sha": header.group(1),
                "orig_line": int(header.group(2)),
                "line": int(header.group(3)),
            }
            continue
        if current is None:
            continue
        if raw.startswith("\t"):
            current["content"] = raw[1:]
            flush()
            continue
        key, _, value = raw.partition(" ")
        if key == "author":
            current["author"] = value
        elif key == "author-mail":
            current["author_email"] = value.strip("<>")
        elif key == "author-time":
            current["author_time"] = int(value)
        elif key == "author-tz":
            current["author_tz"] = value
        elif key == "summary":
            current["summary"] = value
        elif key == "filename":
            current["filename"] = value
    flush()
    for entry in entries:
        ts = entry.get("author_time")
        if ts is not None:
            tz = _tz_from_offset(entry.get("author_tz", "+0000"))
            entry["date"] = datetime.fromtimestamp(ts, tz).isoformat()
    return entries


IGNORE_REVS_FILE = ".git-blame-ignore-revs"


def blame_ignore_revs_file(root: str) -> str | None:
    """The repository's conventional ignore-revs file, if present."""
    path = os.path.join(root, IGNORE_REVS_FILE)
    return path if os.path.isfile(path) else None


def blame(root: str, rel: str, start: int | None = None,
          end: int | None = None, trace_moves: bool = False) -> list[dict]:
    """Blame a file (or line range) the way a human doing archaeology
    would want it: whitespace-only changes are ignored (-w), and commits
    listed in .git-blame-ignore-revs (mass reformats, import reorders)
    are skipped when that file exists; a `blame.ignoreRevsFile` setting
    in the repo's own config is honored by git itself.

    With trace_moves=True, lines moved or copied — within the file or
    from other files changed in the same commit — are attributed to the
    commit that originally wrote them (-M -C). That answers "who first
    wrote this?" but not "why does it look like this now?": a refactor
    that inlined a helper gets split across the helper's old commits.
    It also makes blame 2-3x slower on large files, so it is opt-in."""
    base = ["blame", "--porcelain", "-w"]
    if trace_moves:
        base += ["-M", "-C"]
    tail: list[str] = []
    if start is not None and end is not None:
        tail += ["-L", f"{start},{end}"]
    tail += ["--", rel]
    ignore = blame_ignore_revs_file(root)
    if ignore:
        try:
            return parse_blame_porcelain(
                git(root, *base, "--ignore-revs-file", ignore, *tail)
            )
        except GitError:
            # Malformed ignore-revs file (e.g. an unknown SHA) or a git
            # older than 2.23: fall back to a plain blame rather than
            # failing the whole call.
            pass
    return parse_blame_porcelain(git(root, *base, *tail))


def count_lines(root: str, rel: str) -> int:
    """Line count of the working-tree copy, without running blame."""
    with open(os.path.join(root, rel), "rb") as fh:
        data = fh.read()
    if not data:
        return 0
    return data.count(b"\n") + (0 if data.endswith(b"\n") else 1)


# --- commit records ------------------------------------------------------------

# %aN / %aE apply .mailmap, so one person committing under several
# emails is counted once — and names match `git blame`, which applies
# .mailmap too.
# The record separator goes at the FRONT of the format: with a trailing
# separator, anything git prints after the format (e.g. --name-status
# blocks) lands inside the previous record and corrupts the split.
_COMMIT_FORMAT = RS + FS.join(
    ["%H", "%P", "%aN", "%aE", "%aI", "%s", "%b"]
)


def parse_commit_records(text: str) -> list[dict]:
    commits = []
    for record in text.split(RS):
        record = record.strip("\n")
        if not record.strip():
            continue
        parts = record.split(FS, 6)
        if len(parts) < 7:
            continue
        sha, parents, name, email, date, subject, body = parts
        commits.append(
            {
                "sha": sha.strip(),
                "parents": parents.split() if parents.strip() else [],
                "author": name,
                "author_email": email,
                "date": date,
                "subject": subject,
                "body": body.strip("\n"),
            }
        )
    return commits


def commit_info(root: str, sha: str) -> dict:
    """Full record for one commit (abbreviated SHAs accepted)."""
    full = git(root, "rev-parse", "--verify", f"{sha}^{{commit}}")
    records = parse_commit_records(
        git(root, "show", "-s", f"--format={_COMMIT_FORMAT}", full)
    )
    if not records:
        raise GitError(f"Could not read commit {sha}.")
    return records[0]


def log_commits(root: str, extra_args: list[str], limit: int) -> list[dict]:
    records = parse_commit_records(
        git(root, "log", f"--format={_COMMIT_FORMAT}", "-n", str(limit),
            *extra_args)
    )
    return records


# --- diffs ---------------------------------------------------------------------


def commit_numstat(root: str, commit: dict) -> list[dict]:
    """Per-file insertions/deletions for one commit (diffed against its
    first parent; root commits diffed against the empty tree)."""
    sha = commit["sha"]
    if commit["parents"]:
        raw = git(root, "diff", "--numstat", "-z",
                  commit["parents"][0], sha)
    else:
        raw = git(root, "diff-tree", "--root", "--no-commit-id",
                  "--numstat", "-r", "-z", sha)
    return parse_numstat_z(raw)


def parse_numstat_z(text: str) -> list[dict]:
    """Parse `git diff --numstat -z` output.

    Normal entries are one NUL-terminated token "adds<TAB>dels<TAB>path".
    Renames appear as "adds<TAB>dels<TAB>" followed by separate src and
    dst path tokens. Binary files report adds/dels as "-".
    """
    tokens = text.split("\0")
    files: list[dict] = []
    i = 0
    entry_re = re.compile(r"^(-|\d+)\t(-|\d+)\t(.*)$")
    while i < len(tokens):
        token = tokens[i]
        i += 1
        if not token:
            continue
        match = entry_re.match(token)
        if not match:
            continue
        adds, dels, path = match.groups()
        if path == "" and i + 1 < len(tokens) + 1:
            # Rename: next tokens are the old and new paths.
            if i < len(tokens):
                old = tokens[i]
                i += 1
            else:
                old = ""
            if i < len(tokens):
                path = tokens[i]
                i += 1
            entry_path = path
            renamed_from = old
        else:
            entry_path = path
            renamed_from = None
        binary = adds == "-"
        files.append(
            {
                "file": entry_path,
                "insertions": 0 if binary else int(adds),
                "deletions": 0 if binary else int(dels),
                "binary": binary,
                **({"renamed_from": renamed_from} if renamed_from else {}),
            }
        )
    return files


def commit_files(root: str, sha: str) -> list[str]:
    """Files touched by one commit (diff-tree against first parent;
    merge commits yield no list, matching `git show` behavior)."""
    raw = git(
        root, "diff-tree", "--root", "--no-commit-id", "--name-only",
        "-r", "-z", sha, check=False,
    )
    return [name for name in raw.split("\0") if name]


def first_commit_date(root: str) -> datetime | None:
    roots = git(root, "rev-list", "--max-parents=0", "HEAD").splitlines()
    if not roots:
        return None
    info = commit_info(root, roots[-1])
    try:
        return datetime.fromisoformat(info["date"])
    except ValueError:
        return None


# --- rename-aware change log -----------------------------------------------------


def _resolve(aliases: dict[str, str], name: str) -> str:
    seen = set()
    while name in aliases and name not in seen:
        seen.add(name)
        name = aliases[name]
    return name


def parse_name_status_log(text: str) -> list[dict]:
    """Parse `git log -M --name-status --format=<RS>%H<FS>%aN` output
    (newest first) into [{sha, author, files}], folding renames: every
    path is reported under the name it has at the newest point of the
    scanned history, so a file's pre-rename commits count toward its
    current name instead of splitting it into two "different" files."""
    aliases: dict[str, str] = {}
    commits: list[dict] = []
    for record in text.split(RS):
        record = record.strip("\n")
        if not record.strip():
            continue
        lines = record.splitlines()
        header = lines[0].split(FS)
        if len(header) < 2:
            continue
        files: list[str] = []
        for entry in lines[1:]:
            if not entry.strip():
                continue
            fields = entry.split("\t")
            status = fields[0]
            if status[:1] in ("R", "C") and len(fields) == 3:
                old, new = fields[1], fields[2]
                current = _resolve(aliases, new)
                if status[:1] == "R" and old != current:
                    # Older commits touching `old` belong to `current`.
                    aliases[old] = current
                name = current
            elif len(fields) >= 2:
                name = _resolve(aliases, fields[-1])
            else:
                continue
            if name not in files:
                files.append(name)
        commits.append({"sha": header[0], "author": header[1],
                        "files": files})
    return commits


def log_file_changes(root: str, extra_args: list[str],
                     limit: int) -> list[dict]:
    """Rename-aware per-commit file lists, newest first. Merge commits
    carry no file list (git log's default), so they are not counted."""
    raw = git(
        root, "log", "-M", "--name-status",
        f"--format={RS}%H{FS}%aN", "-n", str(limit), *extra_args,
    )
    return parse_name_status_log(raw)
