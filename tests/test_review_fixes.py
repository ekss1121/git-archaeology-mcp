"""Regression tests for blame attribution, co-change windows, rename
folding, mailmap identities, and the who_knows size guard."""

from __future__ import annotations

from pathlib import Path

from conftest import ALICE, BOB, _commit

from git_archaeology_mcp import gitlog, server


def _owner_of(result, line):
    for group in result["commits"]:
        for start, end in group["line_ranges"]:
            if start <= line <= end:
                return group
    raise AssertionError(f"line {line} not blamed")


# --- why_code: ignore-revs, whitespace, moves -------------------------------------


def test_why_code_skips_ignore_revs(repo):
    root = repo["root"]
    # A mechanical "reformat" commit that rewrites line 1.
    reformat = _commit(
        Path(root),
        {"main.py": open(f"{root}/main.py").read().replace(
            "# greet helper", "# Greet helper")},
        "Reformat comments", ALICE, "2026-05-01 10:00:00 +0000",
    )
    before = server.why_code("main.py", 1, 1, repo_path=root)
    assert _owner_of(before, 1)["sha"] == reformat
    assert before["blame_options"]["ignore_revs_file"] is None

    with open(f"{root}/.git-blame-ignore-revs", "w") as fh:
        fh.write(f"# mass reformat\n{reformat}\n")
    after = server.why_code("main.py", 1, 1, repo_path=root)
    assert _owner_of(after, 1)["sha"] == repo["shas"]["c1"]
    assert after["blame_options"]["ignore_revs_file"] == ".git-blame-ignore-revs"


def test_why_code_bad_ignore_revs_file_falls_back(repo):
    root = repo["root"]
    with open(f"{root}/.git-blame-ignore-revs", "w") as fh:
        fh.write("not-a-sha\n")
    result = server.why_code("main.py", 1, 6, repo_path=root)
    assert "error" not in result
    assert result["total_lines"] == 6


def test_why_code_ignores_whitespace_only_changes(repo):
    root = repo["root"]
    path = Path(root)
    text = open(f"{root}/main.py").read()
    _commit(path, {"main.py": text.replace("    return", "\treturn")},
            "Tabs instead of spaces", BOB, "2026-05-01 10:00:00 +0000")
    result = server.why_code("main.py", 5, 5, repo_path=root)
    assert _owner_of(result, 5)["sha"] == repo["shas"]["c1"]


def test_why_code_traces_code_moved_between_files(repo):
    root = repo["root"]
    path = Path(root)
    block = (
        "def compute_retry_backoff(attempt_number, base_delay_seconds):\n"
        "    exponential_component = base_delay_seconds * 2 ** attempt_number\n"
        "    return min(exponential_component, maximum_backoff_seconds)\n"
    )
    origin = _commit(path, {"helpers.py": "maximum_backoff_seconds = 60\n" + block},
                     "Add retry backoff helper", ALICE,
                     "2026-05-01 10:00:00 +0000")
    _commit(path, {"helpers.py": "maximum_backoff_seconds = 60\n",
                   "retry.py": "from helpers import *\n\n" + block},
            "Move backoff into retry.py", BOB, "2026-05-02 10:00:00 +0000")
    moved = server.why_code("retry.py", 3, 5, repo_path=root)
    # Default: credit the commit that put the code here.
    assert moved["most_relevant_commit"]["sha"] != origin
    assert moved["blame_options"]["trace_moves"] is False
    traced = server.why_code("retry.py", 3, 5, repo_path=root,
                             trace_moves=True)
    assert traced["most_relevant_commit"]["sha"] == origin
    assert traced["blame_options"]["trace_moves"] is True


def test_coupled_files_scans_past_log_cap(repo, monkeypatch):
    # The co-change scan has its own (larger) cap, independent of the
    # cap other log-based tools use.
    monkeypatch.setattr(server, "MAX_LOG_COMMITS", 2)
    result = server.coupled_files("main.py", repo_path=repo["root"])
    assert result["window"]["commits_scanned"] == 7
    assert result["commits_touching_file"] == 4


# --- coupled_files: one consistent window ------------------------------------------


def test_coupled_files_jaccard_uses_one_window(repo, monkeypatch):
    # Only the target's most recent commit (c4) is analysed, so the
    # window is merge, c6, c5, c4. other.py changes twice in it (c5, c4);
    # counting its whole history (3) would understate Jaccard as 33.3.
    monkeypatch.setattr(server, "MAX_COCHANGE_COMMITS", 1)
    result = server.coupled_files("main.py", repo_path=repo["root"])
    other = {c["file"]: c for c in result["coupled_files"]}["other.py"]
    assert result["commits_touching_file"] == 1
    assert other["co_changes"] == 1
    assert other["total_commits"] == 2
    assert other["jaccard_pct"] == 50.0
    assert result["window"]["commits_scanned"] == 4
    assert result["window"]["covers_full_history"] is False


def test_coupled_files_full_history_window(repo):
    result = server.coupled_files("main.py", repo_path=repo["root"])
    assert result["window"]["covers_full_history"] is True
    assert result["window"]["commits_scanned"] == 7


# --- rename folding --------------------------------------------------------------------


def test_parse_name_status_log_folds_rename_chains():
    rs, fs = gitlog.RS, gitlog.FS
    text = (
        f"{rs}c3{fs}Bob\n\nM\tc.py\nM\tz.py\n"
        f"{rs}c2{fs}Bob\n\nR100\tb.py\tc.py\n"
        f"{rs}c1{fs}Alice\n\nR090\ta.py\tb.py\n"
        f"{rs}c0{fs}Alice\n\nA\ta.py\nA\tz.py\n"
    )
    commits = gitlog.parse_name_status_log(text)
    assert [c["files"] for c in commits] == [
        ["c.py", "z.py"], ["c.py"], ["c.py"], ["c.py", "z.py"],
    ]


# --- mailmap ----------------------------------------------------------------------------


def test_who_knows_merges_identities_via_mailmap(repo):
    root = repo["root"]
    path = Path(root)
    _commit(path, {"main.py": open(f"{root}/main.py").read() + "# more\n"},
            "Work laptop commit", ("bob", "bob@work.example.com"),
            "2026-05-01 10:00:00 +0000")
    _commit(path, {".mailmap": "Bob <bob@example.com> <bob@work.example.com>\n"},
            "Add mailmap", ALICE, "2026-05-02 10:00:00 +0000")
    result = server.who_knows("main.py", repo_path=root)
    names = [c["author"] for c in result["contributors"]]
    assert "bob" not in names
    bob = {c["author"]: c for c in result["contributors"]}["Bob"]
    assert bob["commits"] == 3
    assert bob["lines_owned"] == 4   # lines 3, 4, 6 + the new line 7


# --- who_knows size guard ----------------------------------------------------------------


def test_who_knows_skips_blame_for_huge_files(repo, monkeypatch):
    monkeypatch.setattr(server, "MAX_BLAME_FILE", 3)

    def boom(*args, **kwargs):
        raise AssertionError("blame should not run for oversized files")

    monkeypatch.setattr(gitlog, "blame", boom)
    result = server.who_knows("main.py", repo_path=repo["root"])
    assert "error" not in result
    assert "6 lines" in result["lines_note"]


def test_count_lines_handles_missing_trailing_newline(tmp_path):
    (tmp_path / "a.txt").write_text("one\ntwo")
    (tmp_path / "b.txt").write_text("")
    assert gitlog.count_lines(str(tmp_path), "a.txt") == 2
    assert gitlog.count_lines(str(tmp_path), "b.txt") == 0
