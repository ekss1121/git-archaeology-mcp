# git-archaeology-mcp

<p align="center">
  <img src="https://img.shields.io/badge/python-3.11%2B-3776AB?logo=python&logoColor=white" alt="Python 3.11+">
  <img src="https://img.shields.io/badge/git-local%20CLI-F05032?logo=git&logoColor=white" alt="Local git CLI">
  <img src="https://img.shields.io/badge/license-MIT-blue" alt="MIT license">
  <img src="https://img.shields.io/badge/MCP-server-purple" alt="MCP server">
  <a href="https://glama.ai/mcp/servers/ekss1121/git-archaeology-mcp"><img src="https://glama.ai/mcp/servers/ekss1121/git-archaeology-mcp/badges/score.svg" alt="git-archaeology-mcp MCP server"></a>
</p>

<p align="center"><b>Every line of code has a past.</b></p>

**One call. The story behind any line of code.** An MCP server that lets
Claude, Cursor, or any MCP client answer *"Why is this function written
this way?"* — by digging through your local git history: blame grouped by
commit, file timelines with rename chains, commit deep-dives, code
ownership, churn hotspots, and co-change coupling.

> Ask your agent: **"Why is this function written this way?"** — and watch
> it run `why_code` instead of guessing.

## How it works

The server shells out to the **local `git` CLI only** — `log`, `blame`,
`show`, `diff-tree` — against a clone you already have. No network, no
GitHub token, no API keys. It works on any repository: public, private,
or never pushed anywhere.

**Read-only by design.** Only history-reading git commands are ever run.
The server cannot modify your working tree, index, or refs — there is no
write path to disable.

## The headline: `why_code`

Most git MCP servers hand the agent raw `log` output and let it improvise.
`why_code` does the archaeology in one call: it blames a line range,
groups the lines by commit, and returns each commit's author, date,
subject, and message excerpt — plus the **single most relevant commit**
(the one that owns the most lines in the range), spelled out in one
sentence the agent can quote back to you.

Sample output (abridged, from a real run against the
[db-health-mcp](https://github.com/ekss1121/db-health-mcp) repository —
the `slow_queries` tool, lines 287–297):

```json
{
  "file": "src/db_health_mcp/server.py",
  "total_lines": 11,
  "most_relevant_commit": {
    "short_sha": "c1ab42b70c",
    "summary": "Most relevant commit: c1ab42b70c by Zhihang Liu (2026-12-05) — \"health_report: cut slow-query noise, skip own queries, name index columns\" — it owns 9 of 11 lines in this range. Its message says: A live run against PostgreSQL 16 scored a demo database D (46/100) mostly on noise: 10 of 13 findings were \"slow queries\", the category hit its 30-point cap, and the missing-index fix still said `<column>`. …"
  }
}
```

That commit is a real merged PR whose message explains *why* the code
changed — exactly the answer "why is this written this way?" needs.

## All six tools

| Tool | What it answers |
| --- | --- |
| `why_code(file, start_line, end_line, trace_moves?)` | "Why is this code written this way?" — blame grouped by commit, most relevant commit called out |
| `file_story(file)` | "Where did this file come from?" — created when/by whom, rename chain, total commits, top authors, latest change |
| `commit_story(sha)` | "What happened in this commit?" — full message, diff stat, parents, PR/issue/URL references extracted |
| `who_knows(path)` | "Who should I ask about this code?" — contributors ranked by commits and by lines currently owned, with last-active dates |
| `hotspots(since?, path?)` | "Where does this codebase churn?" — most-changed files in a period (default: last 90 days), with distinct-author counts |
| `coupled_files(file, limit?)` | "What secretly changes together?" — co-change counts and Jaccard similarity for files changed in the same commits |

Every tool returns structured JSON, and every failure mode — missing
file, binary file, empty repository, shallow history, uncommitted lines —
comes back as a clear result, never a crashed server.

> **Windows note:** write repository paths in native form — `C:/path/to/repo`
> or `C:\path\to\repo`. Git Bash style paths like `/c/path/to/repo` will not
> resolve correctly.

## Quick start

```bash
pip install git-archaeology-mcp   # or: pip install -e . from a clone
```

### Claude Code

```bash
claude mcp add git-archaeology \
  -e GIT_ARCHAEOLOGY_REPO=/path/to/your/repo \
  -- git-archaeology-mcp
```

### Cursor / other MCP clients

```json
{
  "mcpServers": {
    "git-archaeology": {
      "command": "git-archaeology-mcp",
      "env": {
        "GIT_ARCHAEOLOGY_REPO": "/path/to/your/repo"
      }
    }
  }
}
```

Every tool also accepts an optional `repo_path` argument, so one server
instance can dig through several repositories.

Then just ask:

- "Why is this function written this way?"
- "Who should I ask about the billing module?"
- "What's the story of this file — has it been renamed?"
- "Which files change most often, and what changes together with them?"

## Notes

- Requires `git` on PATH and Python 3.11+. The only runtime dependency
  is the official `mcp` SDK.
- Paths are relative to the repository root (absolute paths inside the
  repo work too).
- `why_code` caps a single call at 500 lines; ownership blame in
  `who_knows` is skipped for files over 20,000 lines or binary files.
- Uncommitted working-tree lines are reported as `"uncommitted"` rather
  than attributed to a commit.
- Shallow clones are detected and flagged in results — the creation
  commit and rename chain may be incomplete there.
- Blame (in `why_code` and `who_knows`) ignores whitespace-only changes
  and skips the commits listed in `.git-blame-ignore-revs` when that file
  exists — so mass reformats and import reorders don't get credited as
  "the reason" for your code. On Django's `query.py` this moves 406 of
  431 lines away from formatting commits.
- `why_code(..., trace_moves=true)` additionally traces moved or copied
  lines back to the commit that originally wrote them (`-M -C`). It is
  off by default: for "why does this look like this now?" the commit that
  moved or inlined the code is usually the answer, and move detection
  makes blame 2–3× slower on large files.
- Commit message excerpts drop `git-svn-id:` trailers left by SVN
  migrations.
- Author identities go through `.mailmap`, so one person committing under
  several emails is counted once.
- Renames are handled consistently: `file_story` and `who_knows` (for a
  file) follow a file across renames, and `hotspots` and `coupled_files`
  count a file's pre-rename commits under its current name.
- `coupled_files` measures every count over one window of history — from
  the target file's oldest analysed commit (at most its last 200, found
  within the most recent 20,000 commits) to HEAD — so the Jaccard numerator and denominator cover the same commits.
  The result reports that window.
- Merge commits contribute no file list to `hotspots` or `coupled_files`
  (matching `git log` behavior), so coupling through merges is not counted.

## Development

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
pytest                      # fixture-repo tests, no network needed
python scripts/selftest.py  # MCP handshake + tool list + error paths
```

## Roadmap

- [ ] `why_deleted`: find the commit that removed a line or function
- [ ] Pickaxe search (`git log -S`) as a tool: "when was this string introduced?"
- [x] Author identity merging (same person, several emails) — via `.mailmap`
- [x] Blame ignore-revs support (`.git-blame-ignore-revs`) for mass-reformat commits

## Try it on Glama

git-archaeology-mcp is listed on [Glama](https://glama.ai/mcp/servers/ekss1121/git-archaeology-mcp).
On the listing page you can:

- browse the server's tools and check its quality score
- test the server online using [MCP Inspector](https://glama.ai/mcp/inspector), before installing anything

## License

MIT
