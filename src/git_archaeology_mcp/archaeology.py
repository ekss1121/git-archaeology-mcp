"""Pure analysis helpers: blame grouping, reference extraction from
commit messages, and co-change math. No git calls here — everything is
unit-testable on plain data structures."""

from __future__ import annotations

import re
from collections import OrderedDict

from .gitlog import ZERO_SHA

BODY_EXCERPT_CHARS = 500


# Metadata trailers left behind by SVN-to-git migrations (e.g. Django's
# pre-2008 history ends every message with a git-svn-id line). They
# carry no "why", so they are dropped from excerpts.
_SVN_TRAILER_RE = re.compile(r"^\s*git-svn-id:.*$", re.M)


def body_excerpt(body: str, limit: int = BODY_EXCERPT_CHARS) -> str:
    body = _SVN_TRAILER_RE.sub("", body or "").strip()
    if len(body) <= limit:
        return body
    return body[:limit].rstrip() + "…"


def short_sha(sha: str) -> str:
    return sha[:10]


def group_blame_by_commit(lines: list[dict]) -> list[dict]:
    """Group blamed lines by commit, preserving first-appearance order.
    Returns groups sorted by lines owned (desc), then most recent date."""
    groups: "OrderedDict[str, dict]" = OrderedDict()
    for line in lines:
        sha = line["sha"]
        group = groups.get(sha)
        if group is None:
            uncommitted = sha == ZERO_SHA
            group = {
                "sha": None if uncommitted else sha,
                "short_sha": None if uncommitted else short_sha(sha),
                "uncommitted": uncommitted,
                "author": "uncommitted" if uncommitted else line.get("author", ""),
                "author_email": None if uncommitted else line.get("author_email"),
                "date": None if uncommitted else line.get("date"),
                "subject": None if uncommitted else line.get("summary"),
                "lines_owned": 0,
                "line_numbers": [],
            }
            groups[sha] = group
        group["lines_owned"] += 1
        group["line_numbers"].append(line["line"])
    result = list(groups.values())
    for group in result:
        group["line_ranges"] = _ranges(group.pop("line_numbers"))
    result.sort(
        key=lambda g: (g["lines_owned"], g["date"] or ""), reverse=True
    )
    return result


def _ranges(numbers: list[int]) -> list[list[int]]:
    if not numbers:
        return []
    numbers = sorted(numbers)
    ranges: list[list[int]] = []
    start = prev = numbers[0]
    for n in numbers[1:]:
        if n == prev + 1:
            prev = n
            continue
        ranges.append([start, prev])
        start = prev = n
    ranges.append([start, prev])
    return ranges


_PR_RE = re.compile(r"(?:pull request|PR|MR|merge request)\s*#(\d+)", re.I)
_HASH_RE = re.compile(r"#(\d+)")
_URL_RE = re.compile(r"https?://[^\s<>()\[\]\"']+")


def extract_refs(message: str) -> dict:
    """Pull PR numbers, issue references, and URLs out of a commit
    message. `#123` mentioned next to 'pull request'/'PR' counts as a
    PR; other `#123`s count as issue references."""
    pr_numbers = sorted({int(n) for n in _PR_RE.findall(message or "")})
    hash_numbers = {int(n) for n in _HASH_RE.findall(message or "")}
    issue_numbers = sorted(hash_numbers - set(pr_numbers))
    urls = []
    for url in _URL_RE.findall(message or ""):
        url = url.rstrip(".,;:")
        if url not in urls:
            urls.append(url)
    return {
        "pull_requests": pr_numbers,
        "issues": issue_numbers,
        "urls": urls,
    }


def jaccard_pct(co_changes: int, total_a: int, total_b: int) -> float:
    """Jaccard similarity of two files' commit sets, as a percentage."""
    union = total_a + total_b - co_changes
    if union <= 0:
        return 0.0
    return round(100.0 * co_changes / union, 1)
