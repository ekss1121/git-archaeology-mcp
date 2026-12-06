"""Tool-level tests against the scripted fixture repository.

The tools are plain functions (FastMCP wraps them without changing the
call signature), so tests call them directly with repo_path pointed at
the fixture.
"""

import os
import subprocess

from git_archaeology_mcp import server


def _call(fn, repo, **kwargs):
    return fn(repo_path=repo["root"], **kwargs)


# --- why_code -------------------------------------------------------------------


def test_why_code_groups_by_commit(repo):
    result = _call(server.why_code, repo, file="main.py",
                   start_line=1, end_line=6)
    assert "error" not in result
    assert result["total_lines"] == 6
    by_sha = {g["sha"]: g for g in result["commits"]}
    assert by_sha[repo["shas"]["c1"]]["lines_owned"] == 3      # Alice, original
    assert by_sha[repo["shas"]["c2"]]["lines_owned"] == 2      # Bob, caching
    assert by_sha[repo["shas"]["c4"]]["lines_owned"] == 1      # Bob, timeout line
    assert by_sha[repo["shas"]["c2"]]["author"] == "Bob"
    assert "Fixes #12" in by_sha[repo["shas"]["c2"]]["body_excerpt"]


def test_why_code_most_relevant(repo):
    result = _call(server.why_code, repo, file="main.py",
                   start_line=1, end_line=6)
    top = result["most_relevant_commit"]
    assert top["sha"] == repo["shas"]["c1"]
    assert "Initial commit" in top["summary"]


def test_why_code_uncommitted_lines(repo):
    target = os.path.join(repo["root"], "main.py")
    with open(target) as fh:
        text = fh.read()
    with open(target, "w") as fh:
        fh.write(text.replace("def greet(name):", "def greet(name):  # hi"))
    result = _call(server.why_code, repo, file="main.py",
                   start_line=2, end_line=2)
    groups = result["commits"]
    assert groups[0]["uncommitted"] is True
    assert result["most_relevant_commit"]["uncommitted"] is True


def test_why_code_missing_file(repo):
    result = _call(server.why_code, repo, file="nope.py",
                   start_line=1, end_line=3)
    assert "error" in result


def test_why_code_bad_range(repo):
    assert "error" in _call(server.why_code, repo, file="main.py",
                            start_line=5, end_line=2)
    assert "error" in _call(server.why_code, repo, file="main.py",
                            start_line=1, end_line=10_000)


def test_why_code_binary_file(repo):
    target = os.path.join(repo["root"], "blob.bin")
    with open(target, "wb") as fh:
        fh.write(b"\x00\x01\x02binary")
    subprocess.run(["git", "-C", repo["root"], "add", "blob.bin"], check=True)
    subprocess.run(
        ["git", "-C", repo["root"], "commit", "-q", "-m", "add blob"],
        check=True,
        env={**os.environ, "GIT_AUTHOR_NAME": "Alice",
             "GIT_AUTHOR_EMAIL": "alice@example.com",
             "GIT_COMMITTER_NAME": "Alice",
             "GIT_COMMITTER_EMAIL": "alice@example.com"},
    )
    result = _call(server.why_code, repo, file="blob.bin",
                   start_line=1, end_line=1)
    assert "binary" in result["error"]


# --- file_story -----------------------------------------------------------------


def test_file_story_follows_rename(repo):
    result = _call(server.file_story, repo, file="main.py")
    assert "error" not in result
    assert result["created"]["sha"] == repo["shas"]["c1"]
    assert result["created"]["author"] == "Alice"
    assert result["created"]["date"].startswith("2026-01-05")
    assert result["total_commits"] == 4
    assert result["previous_names"] == ["code.py"]
    assert result["rename_chain"] == [
        {"from": "code.py", "to": "main.py", "in_commit": repo["shas"]["c3"]}
    ]
    assert result["most_recent_change"]["sha"] == repo["shas"]["c4"]


def test_file_story_missing_file(repo):
    assert "error" in _call(server.file_story, repo, file="ghost.py")


# --- commit_story ----------------------------------------------------------------


def test_commit_story_refs_and_stats(repo):
    result = _call(server.commit_story, repo, sha=repo["shas"]["c4"])
    assert "error" not in result
    assert result["is_merge"] is False
    assert result["references"]["urls"] == ["https://example.com/issues/34"]
    assert result["references"]["issues"] == [34]
    assert result["stats"]["files_changed"] == 2
    assert {f["file"] for f in result["files"]} == {"main.py", "other.py"}
    assert result["stats"]["insertions"] >= 2


def test_commit_story_merge(repo):
    result = _call(server.commit_story, repo, sha=repo["shas"]["merge"])
    assert result["is_merge"] is True
    assert len(result["parents"]) == 2
    assert result["references"]["pull_requests"] == [7]


def test_commit_story_short_sha_and_unknown(repo):
    result = _call(server.commit_story, repo, sha=repo["shas"]["c2"][:8])
    assert result["sha"] == repo["shas"]["c2"]
    assert result["references"]["issues"] == [12]
    assert "error" in _call(server.commit_story, repo, sha="deadbeef")


# --- who_knows -------------------------------------------------------------------


def test_who_knows_file(repo):
    result = _call(server.who_knows, repo, path="main.py")
    assert "error" not in result
    by_name = {c["author"]: c for c in result["contributors"]}
    # Followed across the code.py -> main.py rename: c1 + rename (Alice),
    # c2 + c4 (Bob).
    assert by_name["Alice"]["commits"] == 2
    assert by_name["Bob"]["commits"] == 2
    assert result["follows_renames"] is True
    assert by_name["Alice"]["lines_owned"] == 3
    assert by_name["Bob"]["lines_owned"] == 3
    assert result["lines_total"] == 6


def test_who_knows_directory(repo):
    result = _call(server.who_knows, repo, path=".")
    assert result["contributors"][0]["author"] == "Alice"
    assert result["contributors"][0]["commits"] == 4   # c1, c3, c5, merge
    assert result["contributors"][1]["commits"] == 3   # c2, c4, c6
    assert "lines_note" in result


# --- hotspots --------------------------------------------------------------------


def test_hotspots_counts(repo):
    # Fixture commits are dated 2026-01..04; pin an explicit window so
    # the test does not depend on the wall clock vs. the default period.
    result = _call(server.hotspots, repo, since="2026-01-01")
    assert "error" not in result
    assert result["commits_scanned"] == 7
    by_file = {h["file"]: h for h in result["hotspots"]}
    assert by_file["other.py"]["commits"] == 3
    assert by_file["other.py"]["authors"] == 2
    # Renames are folded: c1 + c2 (as code.py) + rename + c4.
    assert by_file["main.py"]["commits"] == 4
    assert by_file["main.py"]["authors"] == 2
    assert "code.py" not in by_file
    assert result["hotspots"][0]["file"] == "main.py"


def test_hotspots_since_filter(repo):
    result = _call(server.hotspots, repo, since="2026-03-01")
    files = {h["file"] for h in result["hotspots"]}
    assert "code.py" not in files  # code.py only changed before March


# --- coupled_files -----------------------------------------------------------------


def test_coupled_files_other(repo):
    result = _call(server.coupled_files, repo, file="other.py")
    assert "error" not in result
    assert result["commits_touching_file"] == 3
    by_file = {c["file"]: c for c in result["coupled_files"]}
    # c1 (as code.py) and c4 both touch other.py and main.py.
    assert by_file["main.py"]["co_changes"] == 2
    assert by_file["main.py"]["total_commits"] == 4
    assert by_file["main.py"]["jaccard_pct"] == 40.0   # 2 / (3 + 4 - 2)
    assert "code.py" not in by_file


def test_coupled_files_main(repo):
    result = _call(server.coupled_files, repo, file="main.py")
    by_file = {c["file"]: c for c in result["coupled_files"]}
    assert by_file["other.py"]["co_changes"] == 2
    assert by_file["other.py"]["co_change_pct_of_target"] == 50.0  # 2 of 4


# --- configuration / edge cases ----------------------------------------------------


def test_empty_repo_errors_cleanly(empty_repo):
    result = server.why_code(file="x.py", start_line=1, end_line=1,
                             repo_path=empty_repo)
    assert "no commits" in result["error"]


def test_no_repo_configured(monkeypatch):
    monkeypatch.delenv("GIT_ARCHAEOLOGY_REPO", raising=False)
    result = server.file_story(file="x.py")
    assert "GIT_ARCHAEOLOGY_REPO" in result["error"]


def test_env_var_repo(repo, monkeypatch):
    monkeypatch.setenv("GIT_ARCHAEOLOGY_REPO", repo["root"])
    result = server.file_story(file="main.py")
    assert result["total_commits"] == 4


def test_not_a_repo(tmp_path):
    result = server.file_story(file="x.py", repo_path=str(tmp_path))
    assert "Not a git repository" in result["error"]
