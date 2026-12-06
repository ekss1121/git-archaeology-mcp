"""Regression tests for issue #3: on Windows, a stdio-launched server's
git subprocess inherited the MCP stdio pipe as stdin and hung until the
60s timeout; resolve_repo() then misreported the timeout as
"Not a git repository".
"""

import subprocess

import pytest

from git_archaeology_mcp import gitlog


def test_run_git_at_detaches_stdin(monkeypatch, tmp_path):
    captured = {}

    class FakeProc:
        returncode = 0
        stdout = "ok"
        stderr = ""

    def fake_run(cmd, **kwargs):
        captured.update(kwargs)
        return FakeProc()

    monkeypatch.setattr(gitlog.subprocess, "run", fake_run)
    out = gitlog.run_git_at(str(tmp_path), ["rev-parse", "--show-toplevel"])
    assert out == "ok"
    assert captured.get("stdin") is subprocess.DEVNULL


def test_resolve_repo_propagates_git_errors(monkeypatch, tmp_path):
    def boom(cwd, args, check=True):
        raise gitlog.GitError("git rev-parse timed out after 60s.")

    monkeypatch.setattr(gitlog, "run_git_at", boom)
    with pytest.raises(gitlog.GitError, match="timed out"):
        gitlog.resolve_repo(str(tmp_path))


def test_resolve_repo_still_rejects_non_repo(tmp_path):
    plain = tmp_path / "plain"
    plain.mkdir()
    with pytest.raises(ValueError, match="Not a git repository"):
        gitlog.resolve_repo(str(plain))
