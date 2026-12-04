#!/usr/bin/env python3
"""Print the user's own typed messages from past agent sessions in this repo, one per line, for the glossary harvest.

Usage: python3 user_messages.py [--repo DIR] [--harness claude|codex|all]

  claude  Claude Code transcripts: ~/.claude/projects/<repo path, each character that is not a letter or digit as ->/
          *.jsonl ($CLAUDE_CONFIG_DIR replaces ~/.claude). Only user turns the user typed: no tool results, sidechains,
          compaction summaries, slash-command wrappers or system reminders.
  codex   Codex sessions: $CODEX_HOME/sessions/**/*.jsonl (default ~/.codex), the sessions whose working folder is the
          repo or inside it. Only typed user messages: no injected AGENTS.md, environment or permission blocks.
  all     both (the default).
Antigravity keeps its conversations in a database this script does not read; the skill says so when it runs there.

The messages are for finding candidate terms only: the skill never quotes them into the repo. Each message is printed on
one line, its line breaks as spaces. Output goes to stdout; on stderr, one count line per harness. Exit 0 (no sessions is
not an error), 2 on bad usage. Needs: python3 (standard library only).
"""
import json
import os
import re
import sys
from pathlib import Path

# Run from an installed skill folder: write no __pycache__ into the target repo.
sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
from docs_common import Parser, repo_root  # noqa: E402

NAME = "user_messages"
NOT_TYPED = re.compile(
    r"^\s*(<(command-|system-reminder|local-command|task-notification|environment_context|user_instructions|permissions|"
    r"turn_aborted|user_action)|\[Request interrupted|Caveat:|This session is being continued|# AGENTS\.md instructions|"
    r"Delegated task \S+ \(|Tool loaded\.$)"
)


def one_line(text):
    return re.sub(r"\s+", " ", text).strip()


def claude_messages(repo):
    home = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
    folder = home / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(repo))
    for path in sorted(folder.glob("*.jsonl")):
        for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                o = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(o, dict) or o.get("type") != "user":
                continue
            if o.get("isMeta") or o.get("isSidechain") or o.get("isCompactSummary") or "toolUseResult" in o:
                continue
            content = (o.get("message") or {}).get("content")
            if isinstance(content, list):
                content = "\n".join(c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text")
            if isinstance(content, str) and content.strip() and not NOT_TYPED.match(content):
                yield one_line(content)


def codex_messages(repo):
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    for path in sorted((home / "sessions").rglob("*.jsonl")):
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        cwd = None
        for raw in lines[:20]:
            try:
                o = json.loads(raw)
            except ValueError:
                continue
            if isinstance(o, dict) and o.get("type") == "session_meta":
                cwd = (o.get("payload") or {}).get("cwd")
                break
        if not cwd:
            continue
        try:
            where = Path(cwd).resolve()
        except OSError:
            continue
        if where != repo and repo not in where.parents:
            continue
        for raw in lines:
            try:
                o = json.loads(raw)
            except ValueError:
                continue
            p = o.get("payload") if isinstance(o, dict) else None
            if o.get("type") != "response_item" or not isinstance(p, dict):
                continue
            if p.get("type") != "message" or p.get("role") != "user" or not isinstance(p.get("content"), list):
                continue
            for c in p["content"]:
                text = c.get("text", "") if isinstance(c, dict) and c.get("type") == "input_text" else ""
                if text.strip() and not NOT_TYPED.match(text):
                    yield one_line(text)


def main(argv=None):
    parser = Parser(prog=NAME, description=__doc__.split("\n")[0])
    parser.add_argument("--repo", default=".")
    parser.add_argument("--harness", choices=("claude", "codex", "all"), default="all")
    args = parser.parse_args(argv)
    repo = repo_root(args.repo)
    sources = {"claude": claude_messages, "codex": codex_messages}
    for harness, read in sources.items():
        if args.harness not in (harness, "all"):
            continue
        count = 0
        for message in read(repo):
            print(message)
            count += 1
        print(f"{NAME}: {count} {harness} messages", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
