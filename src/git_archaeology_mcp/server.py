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

from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone

from mcp.server.fastmcp import FastMCP

from . import archaeology, gitlog

mcp = FastMCP("git-archaeology-mcp")

MAX_BLAME_RANGE = 500        # lines per why_code call
MAX_BLAME_FILE = 20_000      # lines blamed for ownership stats
MAX_LOG_COMMITS = 5_000      # commits scanned by log-based tools
MAX_COCHANGE_COMMITS = 200   # commits inspected for coupled_files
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
) -> dict:
    """Explain why a range of code looks the way it does: blame the
    lines, group them by commit, and return each commit's author, date,
    subject, and message excerpt — plus the single most relevant commit
    (the one that owns the most lines in the range). Uncommitted working
    tree lines are reported as "uncommitted"."""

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
            lines = gitlog.blame(root, rel, start_line, end_line)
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
        fmt = gitlog.RS + gitlog.FS.join(["%H", "%an", "%ae", "%aI", "%s"])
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
        commits = gitlog.log_commits(
            root, ["--", rel] if rel != "." else [], MAX_LOG_COMMITS
        )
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
        # Lines currently owned only makes sense for a single file.
        full = root if rel == "." else f"{root}/{rel}"
        import os

        if os.path.isfile(full):
            if gitlog.is_binary_file(root, rel):
                result["lines_note"] = (
                    "Binary file — current line ownership is not available."
                )
            else:
                lines = gitlog.blame(root, rel)
                if len(lines) > MAX_BLAME_FILE:
                    result["lines_note"] = (
                        f"File has {len(lines)} lines (cap "
                        f"{MAX_BLAME_FILE}) — line ownership skipped."
                    )
                else:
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
    authors per file. `since` accepts git's date syntax (e.g. "30 days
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
        args = [
            "log", "--name-only", f"--pretty=format:{gitlog.RS}%H{gitlog.FS}%an",
            "-n", str(MAX_LOG_COMMITS),
        ]
        if since_used:
            args.append(f"--since={since_used}")
        if rel and rel != ".":
            args += ["--", rel]
        raw = gitlog.git(root, *args)
        file_commits: Counter = Counter()
        file_authors: dict[str, set] = defaultdict(set)
        commits_scanned = 0
        for record in raw.split(gitlog.RS):
            record = record.strip("\n")
            if not record.strip():
                continue
            lines = record.splitlines()
            header = lines[0].split(gitlog.FS)
            if len(header) < 2:
                continue
            commits_scanned += 1
            author = header[1]
            for name in lines[1:]:
                name = name.strip()
                if not name:
                    continue
                file_commits[name] += 1
                file_authors[name].add(author)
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
            **({"note": "Repository history is shallow — hotspots only "
                         "cover the fetched history."}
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
    the target file's commits, and a Jaccard similarity percentage."""

    def go(root: str) -> dict:
        rel = gitlog.repo_relative(root, file)
        _require_file(root, rel)
        target_shas = gitlog.git(
            root, "log", "--format=%H", "-n", str(MAX_COCHANGE_COMMITS),
            "--", rel,
        ).splitlines()
        target_shas = [s for s in target_shas if s]
        total_target = len(target_shas)
        if total_target == 0:
            return {"error": f"No commits touch '{rel}'."}
        co_counts: Counter = Counter()
        for sha in target_shas:
            for name in gitlog.commit_files(root, sha):
                if name != rel:
                    co_counts[name] += 1
        coupled = []
        for name, co in co_counts.most_common(max(1, limit)):
            total_other = len(
                gitlog.git(
                    root, "log", "--format=%H", "-n",
                    str(MAX_LOG_COMMITS), "--", name,
                ).splitlines()
            )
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
        return {
            "file": rel,
            "commits_touching_file": total_target,
            "coupled_files": coupled,
            "note": "Merge commits contribute no file list (matching "
                    "`git show`), so coupling through merges is not counted.",
        }

    return _run(repo_path, go)


def main() -> None:
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
