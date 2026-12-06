#!/usr/bin/env python3
"""Self-test: launch the server over stdio, do the MCP handshake, list
the tools, and verify both the error path (no repo configured) and a
real call against a throwaway git repository created on the fly.

Usage:
    python scripts/selftest.py
"""

import asyncio
import os
import subprocess
import sys
import tempfile

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

EXPECTED_TOOLS = {
    "why_code",
    "file_story",
    "commit_story",
    "who_knows",
    "hotspots",
    "coupled_files",
}


def make_repo() -> str:
    root = tempfile.mkdtemp(prefix="git-archaeology-selftest-")
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Self Test",
        "GIT_AUTHOR_EMAIL": "selftest@example.com",
        "GIT_COMMITTER_NAME": "Self Test",
        "GIT_COMMITTER_EMAIL": "selftest@example.com",
    }
    subprocess.run(["git", "-C", root, "init", "-q", "-b", "main"],
                   check=True, env=env)
    with open(os.path.join(root, "hello.py"), "w") as fh:
        fh.write("print('hello')\n")
    subprocess.run(["git", "-C", root, "add", "-A"], check=True, env=env)
    subprocess.run(["git", "-C", root, "commit", "-q", "-m", "Initial commit"],
                   check=True, env=env)
    return root


async def main() -> int:
    repo = make_repo()
    base_env = {
        k: v for k, v in os.environ.items() if k != "GIT_ARCHAEOLOGY_REPO"
    }

    # 1. No repo configured: tools must return a clean error, not crash.
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "git_archaeology_mcp.server"],
        env={**base_env, "PYTHONPATH": "src"},
    )
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            tools = await session.list_tools()
            names = {t.name for t in tools.tools}
            print("Tools exposed:", ", ".join(sorted(names)))
            missing = EXPECTED_TOOLS - names
            if missing:
                print("FAIL: missing tools:", ", ".join(sorted(missing)))
                return 1
            result = await session.call_tool("file_story", {"file": "x.py"})
            text = result.content[0].text if result.content else ""
            print("file_story without repo config ->", text[:120])
            if "GIT_ARCHAEOLOGY_REPO" not in text:
                print("FAIL: expected a configuration error mentioning "
                      "GIT_ARCHAEOLOGY_REPO")
                return 1

    # 2. With a repo configured: a real call must succeed.
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "git_archaeology_mcp.server"],
        env={**base_env, "PYTHONPATH": "src", "GIT_ARCHAEOLOGY_REPO": repo},
    )
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            result = await session.call_tool(
                "file_story", {"file": "hello.py"}
            )
            text = result.content[0].text if result.content else ""
            print("file_story on selftest repo ->", text[:160])
            if "Initial commit" not in text:
                print("FAIL: expected the fixture commit in file_story")
                return 1

    print("OK: handshake, tool list, error path, and live call all work.")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
