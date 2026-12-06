"""git-archaeology-mcp: git history archaeology as MCP tools.

Answers "why is this code written this way?" by tracing local git
history — blame, file timelines, commit deep-dives, ownership, hotspots,
and co-change coupling. Run over stdio:

    GIT_ARCHAEOLOGY_REPO=/path/to/repo git-archaeology-mcp

Strictly read-only: the server only runs git log / blame / show /
diff-tree / diff queries against a local clone. No network, no GitHub
token, no writes. Every tool takes an optional `repo_path`; when omitted
the GIT_ARCHAEOLOGY_REPO environment variable is used.

The headline tool is `why_code`: blame a line range and get the commits
that produced it, with the single most relevant commit called out.
"""

from __future__ import annotations

import os
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone

from mcp.server.fastmcp import FastMCP

from . import archaeology, gitlog

mcp = FastMCP("git-archaeology-mcp")

MAX_BLAME_RANGE = 500        # lines per why_code call
MAX_BLAME_FILE = 20_000      # lines blamed for ownership stats
MAX_LOG_COMMITS = 5_000      # commits scanned by log-based tools
MAX_COCHANGE_COMMITS = 200   # commits inspected for coupled_files
MAX_COCHANGE_SCAN = 20_000   # history scanned to find those commits
MAX_FILES_PER_COMMIT = 50    # files listed per commit_story


def _run(repo_path: str | None, fn):
    """Resolve the repo, run fn(root), and shape errors as tool results."""
    try:
        root = gitlog.resolve_repo(repo_path)
        gitlog.require_commits(root)
        return fn(root)
    except ValueError as exc:  # missing config / not a repo / empty repo
        return {"error": str(exc)}
    except gitlog.GitError as exc:  # a git command failed
        return {"error": f"Git archaeology failed: {exc}"}
    except Exception as exc:  # anything else: still don't crash the server
        return {"error": f"Git archaeology failed: {exc}"}


def _require_file(root: str, rel: str) -> None:
    if rel != "." and not gitlog.path_exists_in_repo(root, rel):
        raise ValueError(
            f"'{rel}' is not tracked in this repository "
            f"(paths are relative to the repository root)."
        )


# --- tools ---------------------------------------------------------------------


@mcp.tool()
def why_code(
    file: str,
    start_line: int,
    end_line: int,
    repo_path: str | None = None,
    trace_moves: bool = False,
) -> dict:
    """Explain why a range of code looks the way it does: blame the
    lines, group them by commit, and return each commit's author, date,
    subject, and message excerpt — plus the single most relevant commit
    (the one that owns the most lines in the range). Whitespace-only
    changes are ignored and commits listed in .git-blame-ignore-revs
    (mass reformats) are skipped. Set trace_moves=true to attribute
    moved/copied lines to the commit that originally wrote them —
    useful for "who first wrote this?", but for "why does it look like
    this now?" the default (credit the commit that moved it) is usually
    the better answer. Uncommitted working tree lines are reported as
    "uncommitted"."""

    def go(root: str) -> dict:
        if start_line < 1:
            raise ValueError("start_line must be >= 1.")
        if end_line < start_line:
            raise ValueError("end_line must be >= start_line.")
        if end_line - start_line + 1 > MAX_BLAME_RANGE:
            raise ValueError(
                f"Range too large: {end_line - start_line + 1} lines "
                f"(max {MAX_BLAME_RANGE}). Narrow the range."
            )
        rel = gitlog.repo_relative(root, file)
        _require_file(root, rel)
        if gitlog.is_binary_file(root, rel):
            return {
                "error": f"'{rel}' is a binary file — line-level "
                         f"archaeology is not available for it."
            }
        try:
            lines = gitlog.blame(root, rel, start_line, end_line,
                                 trace_moves=trace_moves)
        except gitlog.GitError as exc:
            raise ValueError(
                f"Could not blame {rel}:{start_line}-{end_line} — the "
                f"range may be past the end of the file. ({exc})"
            ) from exc
        if not lines:
            return {
                "error": f"No blamed lines for {rel}:{start_line}-{end_line} "
                         f"— the range may be past the end of the file."
            }
        groups = archaeology.group_blame_by_commit(lines)
        # Attach message excerpts for the real commits.
        info_cache: dict[str, dict] = {}
        for group in groups:
            if group["uncommitted"]:
                continue
            sha = group["sha"]
            if sha not in info_cache:
                info_cache[sha] = gitlog.commit_info(root, sha)
            info = info_cache[sha]
            group["subject"] = info["subject"]
            group["body_excerpt"] = archaeology.body_excerpt(info["body"])
        top = groups[0]
        if top["uncommitted"]:
            headline = (
                f"The most relevant change here is uncommitted: "
                f"{top['lines_owned']} of {len(lines)} lines in this "
                f"range are not in any commit yet."
            )
        else:
            headline = (
                f"Most relevant commit: {top['short_sha']} by "
                f"{top['author']} ({(top['date'] or '')[:10]}) — "
                f"\"{top['subject']}\" — it owns {top['lines_owned']} of "
                f"{len(lines)} lines in this range."
            )
            if top.get("body_excerpt"):
                headline += f" Its message says: {top['body_excerpt']}"
        return {
            "file": rel,
            "range": {"start": start_line, "end": end_line},
            "total_lines": len(lines),
            "commits": groups,
            "most_relevant_commit": {
                "sha": top["sha"],
                "short_sha": top["short_sha"],
                "uncommitted": top["uncommitted"],
                "summary": headline,
            },
            "blame_options": {
                "ignore_whitespace": True,
                "trace_moves": trace_moves,
                "ignore_revs_file": (
                    gitlog.IGNORE_REVS_FILE
                    if gitlog.blame_ignore_revs_file(root) else None
                ),
            },
            **({"note": "Repository history is shallow — older commits "
                         "may be missing."}
               if gitlog.is_shallow(root) else {}),
        }

    return _run(repo_path, go)


@mcp.tool()
def file_story(file: str, repo_path: str | None = None) -> dict:
    """Tell the story of one file: when and by whom it was created, its
    rename chain (followed across renames), total commit count, top
    authors, and its most recent change."""

    def go(root: str) -> dict:
        rel = gitlog.repo_relative(root, file)
        _require_file(root, rel)
        fmt = gitlog.RS + gitlog.FS.join(["%H", "%aN", "%aE", "%aI", "%s"])
        raw = gitlog.git(
            root, "log", "--follow", f"--format={fmt}", "--name-status",
            "-n", str(MAX_LOG_COMMITS), "--", rel,
        )
        commits: list[dict] = []
        renames: list[dict] = []
        names_seen: list[str] = []
        for record in raw.split(gitlog.RS):
            record = record.strip("\n")
            if not record.strip():
                continue
            lines = record.splitlines()
            parts = lines[0].split(gitlog.FS, 4)
            if len(parts) < 5:
                continue
            sha, name, email, date, subject = parts
            commits.append(
                {"sha": sha, "author": name, "author_email": email,
                 "date": date, "subject": subject}
            )
            for entry in lines[1:]:
                if not entry.strip():
                    continue
                fields = entry.split("\t")
                status = fields[0]
                if status.startswith("R") and len(fields) == 3:
                    renames.append(
                        {"from": fields[1], "to": fields[2], "in_commit": sha}
                    )
                    for n in (fields[1], fields[2]):
                        if n not in names_seen:
                            names_seen.append(n)
                elif len(fields) == 2 and fields[1] not in names_seen:
                    names_seen.append(fields[1])
        if not commits:
            return {"error": f"No history found for '{rel}'."}
        authors = Counter(c["author"] for c in commits)
        created = commits[-1]
        latest = commits[0]
        return {
            "file": rel,
            "created": {
                "sha": created["sha"],
                "short_sha": archaeology.short_sha(created["sha"]),
                "author": created["author"],
                "date": created["date"],
                "subject": created["subject"],
            },
            "total_commits": len(commits),
            "top_authors": [
                {"author": a, "commits": n}
                for a, n in authors.most_common(5)
            ],
            "most_recent_change": {
                "sha": latest["sha"],
                "short_sha": archaeology.short_sha(latest["sha"]),
                "author": latest["author"],
                "date": latest["date"],
                "subject": latest["subject"],
            },
            "rename_chain": renames,
            "previous_names": [n for n in names_seen if n != rel],
            **({"note": "Repository history is shallow — the creation "
                         "commit and rename chain may be incomplete."}
               if gitlog.is_shallow(root) else {}),
        }

    return _run(repo_path, go)


@mcp.tool()
def commit_story(sha: str, repo_path: str | None = None) -> dict:
    """Deep-dive one commit: full message, author and date, parents,
    diff stat (files changed, insertions, deletions), and the
    references its message points at (PR numbers, issue refs, URLs)."""

    def go(root: str) -> dict:
        try:
            commit = gitlog.commit_info(root, sha)
        except gitlog.GitError:
            return {"error": f"Commit not found: {sha}"}
        files = gitlog.commit_numstat(root, commit)
        full_message = commit["subject"]
        if commit["body"]:
            full_message += "\n\n" + commit["body"]
        return {
            "sha": commit["sha"],
            "short_sha": archaeology.short_sha(commit["sha"]),
            "author": commit["author"],
            "author_email": commit["author_email"],
            "date": commit["date"],
            "subject": commit["subject"],
            "body": commit["body"],
            "message": full_message,
            "parents": commit["parents"],
            "is_merge": len(commit["parents"]) > 1,
            "stats": {
                "files_changed": len(files),
                "insertions": sum(f["insertions"] for f in files),
                "deletions": sum(f["deletions"] for f in files),
                "binary_files": sum(1 for f in files if f["binary"]),
            },
            "files": files[:MAX_FILES_PER_COMMIT],
            **({"files_truncated": len(files) - MAX_FILES_PER_COMMIT}
               if len(files) > MAX_FILES_PER_COMMIT else {}),
            "references": archaeology.extract_refs(full_message),
        }

    return _run(repo_path, go)


@mcp.tool()
def who_knows(path: str, repo_path: str | None = None) -> dict:
    """Who should you ask about this code? For a file or directory:
    contributors ranked by commit count, each with their last-active
    date; for a file, also ranked by lines currently owned (blame)."""

    def go(root: str) -> dict:
        rel = gitlog.repo_relative(root, path)
        _require_file(root, rel)
        full = root if rel == "." else os.path.join(root, rel)
        is_file = os.path.isfile(full)
        # For a single file, follow it across renames so its pre-rename
        # history counts (git only supports --follow for one file).
        if is_file:
            log_args = ["--follow", "--", rel]
        elif rel != ".":
            log_args = ["--", rel]
        else:
            log_args = []
        commits = gitlog.log_commits(root, log_args, MAX_LOG_COMMITS)
        if not commits:
            return {"error": f"No history found for '{rel}'."}
        by_author: dict[str, dict] = {}
        for c in commits:  # log is newest-first: first sighting = latest
            entry = by_author.get(c["author"])
            if entry is None:
                entry = by_author[c["author"]] = {
                    "author": c["author"],
                    "author_email": c["author_email"],
                    "commits": 0,
                    "last_active": c["date"],
                }
            entry["commits"] += 1
        total = len(commits)
        contributors = sorted(
            by_author.values(), key=lambda e: e["commits"], reverse=True
        )
        for entry in contributors:
            entry["commit_share_pct"] = round(100.0 * entry["commits"] / total, 1)
        result: dict = {
            "path": rel,
            "total_commits": total,
            "contributors": contributors[:10],
        }
        result["follows_renames"] = is_file
        # Lines currently owned only makes sense for a single file.
        if is_file:
            if gitlog.is_binary_file(root, rel):
                result["lines_note"] = (
                    "Binary file — current line ownership is not available."
                )
            elif (line_count := gitlog.count_lines(root, rel)) > MAX_BLAME_FILE:
                # Checked before blaming: blaming a huge file only to
                # throw the result away is the expensive part.
                result["lines_note"] = (
                    f"File has {line_count} lines (cap "
                    f"{MAX_BLAME_FILE}) — line ownership skipped."
                )
            else:
                lines = gitlog.blame(root, rel)
                owned = Counter(
                    line.get("author", "")
                    for line in lines
                    if line["sha"] != gitlog.ZERO_SHA
                )
                uncommitted = sum(
                    1 for line in lines if line["sha"] == gitlog.ZERO_SHA
                )
                by_name = {e["author"]: e for e in contributors}
                for name, count in owned.items():
                    if name in by_name:
                        by_name[name]["lines_owned"] = count
                        by_name[name]["lines_share_pct"] = round(
                            100.0 * count / len(lines), 1
                        )
                result["lines_total"] = len(lines)
                if uncommitted:
                    result["uncommitted_lines"] = uncommitted
        else:
            result["lines_note"] = (
                "Directory path — line ownership is reported per file; "
                "call who_knows on a specific file for blame-based ownership."
            )
        return result

    return _run(repo_path, go)


@mcp.tool()
def hotspots(
    since: str | None = None,
    path: str | None = None,
    limit: int = 10,
    repo_path: str | None = None,
) -> dict:
    """The most-changed files in a period — where the churn (and often
    the risk) lives. Ranked by commit count, with the number of distinct
    authors per file. Renames are folded: a file's commits under earlier
    names count toward its current name. `since` accepts git's date syntax (e.g. "30 days
    ago", "2026-01-01"); the default is the last 90 days, or all history
    when the repository is younger than that."""

    def go(root: str) -> dict:
        rel = gitlog.repo_relative(root, path) if path else None
        if rel and rel != ".":
            _require_file(root, rel)
        since_used = since
        if since_used is None:
            first = gitlog.first_commit_date(root)
            now = datetime.now(timezone.utc)
            if first is not None and now - first <= timedelta(days=90):
                since_used = None  # young repo: scan everything
                period = "all history (repository is younger than 90 days)"
            else:
                since_used = "90 days ago"
                period = "last 90 days"
        else:
            period = f"since {since}"
        extra: list[str] = []
        if since_used:
            extra.append(f"--since={since_used}")
        if rel and rel != ".":
            extra += ["--", rel]
        changes = gitlog.log_file_changes(root, extra, MAX_LOG_COMMITS)
        file_commits: Counter = Counter()
        file_authors: dict[str, set] = defaultdict(set)
        commits_scanned = len(changes)
        for change in changes:
            for name in change["files"]:
                file_commits[name] += 1
                file_authors[name].add(change["author"])
        ranked = [
            {
                "file": name,
                "commits": count,
                "authors": len(file_authors[name]),
            }
            for name, count in file_commits.most_common(max(1, limit))
        ]
        return {
            "period": period,
            "since": since_used,
            "commits_scanned": commits_scanned,
            "hotspots": ranked,
            "note": "Renamed files are counted under their current name. "
                    "Merge commits carry no file list and are not counted.",
            **({"shallow_note": "Repository history is shallow — "
                                 "hotspots only cover the fetched history."}
               if gitlog.is_shallow(root) else {}),
        }

    return _run(repo_path, go)


@mcp.tool()
def coupled_files(
    file: str,
    limit: int = 10,
    repo_path: str | None = None,
) -> dict:
    """Co-change analysis: which files most often change in the same
    commits as the given file? High coupling that isn't obvious from the
    code is hidden architecture. Reports co-change counts, the share of
    the target file's commits, and a Jaccard similarity percentage.

    All counts come from one window of history — from the target's
    oldest analysed commit (at most its last 200) to HEAD — so the
    Jaccard numerator and denominator are measured over the same
    commits. Renames are folded into each file's current name."""

    def go(root: str) -> dict:
        rel = gitlog.repo_relative(root, file)
        _require_file(root, rel)
        # A single `git log` pass is cheap (~2s for 10k commits on
        # Django), so scan deep enough that rarely-changed files in big
        # repos still reach their MAX_COCHANGE_COMMITS sample.
        changes = gitlog.log_file_changes(root, [], MAX_COCHANGE_SCAN)
        # Newest first: the window ends at the target's
        # MAX_COCHANGE_COMMITS-th most recent commit.
        window_end = len(changes)
        seen = 0
        for i, change in enumerate(changes):
            if rel in change["files"]:
                seen += 1
                if seen == MAX_COCHANGE_COMMITS:
                    window_end = i + 1
                    break
        window = changes[:window_end]
        target = [c for c in window if rel in c["files"]]
        total_target = len(target)
        if total_target == 0:
            return {"error": f"No commits touch '{rel}'."}
        co_counts: Counter = Counter()
        for change in target:
            for name in change["files"]:
                if name != rel:
                    co_counts[name] += 1
        file_totals: Counter = Counter()
        for change in window:
            for name in change["files"]:
                file_totals[name] += 1
        coupled = []
        for name, co in co_counts.most_common(max(1, limit)):
            total_other = file_totals[name]
            coupled.append(
                {
                    "file": name,
                    "co_changes": co,
                    "co_change_pct_of_target": round(
                        100.0 * co / total_target, 1
                    ),
                    "jaccard_pct": archaeology.jaccard_pct(
                        co, total_target, total_other
                    ),
                    "total_commits": total_other,
                }
            )
        oldest = window[-1]["sha"] if window else None
        return {
            "file": rel,
            "commits_touching_file": total_target,
            "window": {
                "commits_scanned": len(window),
                "oldest_commit": archaeology.short_sha(oldest) if oldest else None,
                "covers_full_history": window_end == len(changes)
                                       and len(changes) < MAX_COCHANGE_SCAN,
            },
            "coupled_files": coupled,
            "note": "Counts (including total_commits) are measured over "
                    "the window above; renamed files are counted under "
                    "their current name. Merge commits carry no file list "
                    "and are not counted.",
        }

    return _run(repo_path, go)


def main() -> None:
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
