"""Unit tests for the pure analysis helpers."""

from git_archaeology_mcp import archaeology
from git_archaeology_mcp.gitlog import ZERO_SHA


def _line(sha, lineno, author="Alice", date="2026-01-05T10:00:00+00:00"):
    return {
        "sha": sha, "line": lineno, "author": author,
        "author_email": "a@example.com", "date": date,
        "summary": "some commit",
    }


def test_group_blame_counts_and_ranges():
    lines = [
        _line("a" * 40, 1), _line("a" * 40, 2),
        _line("b" * 40, 3, author="Bob"),
        _line("a" * 40, 5),
    ]
    groups = archaeology.group_blame_by_commit(lines)
    assert groups[0]["sha"] == "a" * 40
    assert groups[0]["lines_owned"] == 3
    assert groups[0]["line_ranges"] == [[1, 2], [5, 5]]
    assert groups[1]["lines_owned"] == 1


def test_group_blame_uncommitted():
    groups = archaeology.group_blame_by_commit([_line(ZERO_SHA, 1)])
    assert groups[0]["uncommitted"] is True
    assert groups[0]["sha"] is None
    assert groups[0]["author"] == "uncommitted"


def test_extract_refs_pr_vs_issue():
    refs = archaeology.extract_refs(
        "Merge pull request #7 from bob/extra\n\nFixes #12 and see PR #9"
    )
    assert refs["pull_requests"] == [7, 9]
    assert refs["issues"] == [12]


def test_extract_refs_urls():
    refs = archaeology.extract_refs(
        "See https://example.com/issues/34 for context. Also "
        "http://x.test/a,"
    )
    assert refs["urls"] == ["https://example.com/issues/34", "http://x.test/a"]
    assert refs["issues"] == []


def test_extract_refs_empty():
    assert archaeology.extract_refs("") == {
        "pull_requests": [], "issues": [], "urls": [],
    }


def test_jaccard_pct():
    assert archaeology.jaccard_pct(1, 3, 2) == 25.0
    assert archaeology.jaccard_pct(0, 3, 2) == 0.0
    assert archaeology.jaccard_pct(2, 2, 2) == 100.0


def test_body_excerpt_truncates():
    assert archaeology.body_excerpt("x" * 600).endswith("…")
    assert archaeology.body_excerpt("short") == "short"
    assert archaeology.body_excerpt("") == ""


def test_body_excerpt_drops_git_svn_trailer():
    body = (
        "Fixed a bug in the date lookup.\n\n"
        "git-svn-id: http://code.djangoproject.com/svn/django/trunk@3092 "
        "bcc190cf-cafb-0310-a4f2-bffc1f526a37\n"
    )
    assert archaeology.body_excerpt(body) == "Fixed a bug in the date lookup."
    assert archaeology.body_excerpt(
        "git-svn-id: http://example.com/svn/trunk@1 abc\n") == ""
