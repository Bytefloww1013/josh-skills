#!/usr/bin/env python3
"""Deterministic fixture generator and reset helper for byte-stack perf scans.

Creates identical fixtures on every run:
- a throwaway HOME and git project for hooks, assets, briefs, capture, and init;
- synthetic transcripts of 64 KiB, 1 MiB, and 4 MiB without a compaction boundary,
  and 8 MiB with an auto compact_boundary in the tail;
- a 300-file git repository for `extract-assets`;
- a captured asset, brief values, and a valid scout report;
- a runs root with build folders, and a fake `gh` that answers with one clean pull request;
- deterministic stdin JSON payloads and manifest files.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Sequence


PERF_DIR = Path(__file__).resolve().parent
DEFAULT_CONFIG_PATH = PERF_DIR / "config.json"
DEFAULT_EXPECTED_PATH = PERF_DIR / "expected.json"

FIXTURE_VERSION = 1
FIXED_GIT_DATE = "2026-01-01T00:00:00Z"
FIXED_MODEL = "claude-model-1"
FIXED_WINDOW = 150_000
FIXED_HANDOFF_TS = "20260101-000000"

TS_HANDOFF_RE = re.compile(r"handoff-\d{8}-\d{6}-")
ISO_TS_RE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z")
PAREN_CLOCK_RE = re.compile(r"\(\d{2}:\d{2}:\d{2}\)")
HANDOFF_CHECK_HOME_RE = re.compile(r"(?m)^home:\s+\S+/handoff-check-[A-Za-z0-9_-]+$")
LOADED_VERSION_RE = re.compile(r"\bloaded=[0-9]+\.[0-9]+\.[0-9]+\b")


# One open pull request that passes every check of the merge gate.
PULL_REQUEST: dict[str, object] = {
    "number": 7,
    "url": "https://github.com/owner/repo/pull/7",
    "state": "OPEN",
    "isDraft": False,
    "headRefOid": "a" * 40,
    "reviewDecision": "APPROVED",
    "mergeable": "MERGEABLE",
    "mergeStateStatus": "CLEAN",
    "latestOpinionatedReviews": {"pageInfo": {"hasNextPage": False}, "nodes": []},
    "commits": {
        "nodes": [
            {
                "commit": {
                    "committedDate": "2026-01-01T00:00:00Z",
                    "statusCheckRollup": {
                        "contexts": {
                            "pageInfo": {"hasNextPage": False},
                            "nodes": [
                                {
                                    "__typename": "CheckRun",
                                    "name": "ci",
                                    "status": "COMPLETED",
                                    "conclusion": "SUCCESS",
                                }
                            ],
                        }
                    },
                }
            }
        ]
    },
    "reviews": {"pageInfo": {"hasPreviousPage": False}, "nodes": []},
    "reviewThreads": {"pageInfo": {"hasNextPage": False}, "nodes": []},
    "comments": {"pageInfo": {"hasPreviousPage": False}, "nodes": []},
}


class FixtureError(ValueError):
    """Raised on deterministic fixture or expected-digest errors with fixed text."""


class _FixedParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        print(
            "usage: fixtures.py build <dest> <plugin_src> | fixtures.py reset <case> <dest> | "
            "fixtures.py expected <plugin_src> [--out <path>]",
            file=sys.stderr,
        )
        raise SystemExit(2)


def _git_env(home: Path) -> dict[str, str]:
    return {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(home),
        "LC_ALL": "C",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "Perf Fixture",
        "GIT_AUTHOR_EMAIL": "perf@example.invalid",
        "GIT_COMMITTER_NAME": "Perf Fixture",
        "GIT_COMMITTER_EMAIL": "perf@example.invalid",
        "GIT_AUTHOR_DATE": FIXED_GIT_DATE,
        "GIT_COMMITTER_DATE": FIXED_GIT_DATE,
    }


def _git(repo: Path, home: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        env=_git_env(home),
        check=True,
    )
    return result.stdout.strip()


def _init_git_repo(repo: Path, home: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, home, "init", "-q", "-b", "main")
    _git(repo, home, "config", "core.autocrlf", "false")


def _commit_all(repo: Path, home: Path, message: str = "Initial fixture commit") -> str:
    _git(repo, home, "add", "-A")
    _git(repo, home, "commit", "-q", "-m", message)
    return _git(repo, home, "rev-parse", "HEAD")


def _usage(tokens: int) -> dict[str, int]:
    return {
        "input_tokens": 3,
        "cache_creation_input_tokens": 1000,
        "cache_read_input_tokens": max(0, tokens - 1053),
        "output_tokens": 50,
    }


def _assistant_line(tokens: int, index: int) -> bytes:
    entry = {
        "type": "assistant",
        "message": {
            "id": f"msg_{index:06d}",
            "model": FIXED_MODEL,
            "content": [{"type": "text", "text": f"Deterministic assistant turn {index:06d}."}],
            "usage": _usage(tokens),
        },
    }
    return (json.dumps(entry, separators=(",", ":")) + "\n").encode("utf-8")


def _filler_line(index: int, payload_len: int = 380) -> bytes:
    block = ("abcdefghij0123456789" * ((payload_len // 20) + 1))[:payload_len]
    entry = {
        "type": "user",
        "message": {
            "role": "user",
            "content": f"turn-{index:06d}:{block}",
        },
    }
    return (json.dumps(entry, separators=(",", ":")) + "\n").encode("utf-8")


def _compact_boundary_line(pre_tokens: int) -> bytes:
    entry = {
        "type": "system",
        "subtype": "compact_boundary",
        "timestamp": FIXED_GIT_DATE,
        "compactMetadata": {"trigger": "auto", "preTokens": pre_tokens},
    }
    return (json.dumps(entry, separators=(",", ":")) + "\n").encode("utf-8")


def write_transcript(
    path: Path,
    target_bytes: int,
    *,
    with_boundary: bool,
    final_tokens: int,
) -> None:
    """Write a deterministic JSONL transcript of approximately `target_bytes` bytes."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tail_chunks: list[bytes] = []
    if with_boundary:
        tail_chunks.append(_assistant_line(117_000, 999_001))
        tail_chunks.append(_compact_boundary_line(117_000))
        # ~64 KiB of post-boundary filler so the boundary sits inside the 4 MB tail read.
        post_bytes = 0
        idx = 900_000
        while post_bytes < 64 * 1024:
            line = _filler_line(idx)
            tail_chunks.append(line)
            post_bytes += len(line)
            idx += 1
    tail_chunks.append(_assistant_line(final_tokens, 999_999))
    tail = b"".join(tail_chunks)

    prefix_budget = max(0, target_bytes - len(tail))
    with path.open("wb") as handle:
        written = 0
        idx = 0
        while written < prefix_budget:
            line = _filler_line(idx)
            if written + len(line) > prefix_budget and idx > 0:
                rem = prefix_budget - written
                # Pad the last filler line cleanly if enough room for a valid JSON line.
                if rem >= 96:
                    pad_len = max(1, rem - 72)
                    pad_line = _filler_line(idx, payload_len=pad_len)
                    if len(pad_line) <= rem:
                        handle.write(pad_line)
                        written += len(pad_line)
                break
            handle.write(line)
            written += len(line)
            idx += 1
        handle.write(tail)


def _write_json(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _byte_stack(plugin_src: Path, *args: str, cwd: Path, env: dict[str, str]) -> None:
    """Run one byte-stack tool through the plugin's launcher."""
    launcher = plugin_src / "skills" / "bmode" / "bin" / "launch.sh"
    subprocess.run(
        ["sh", str(launcher), "byte-stack", *args],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )


def _write_runs_root(runs_root: Path) -> None:
    """Create 20 small run folders. Every second one holds build output."""
    for number in range(20):
        run = runs_root / f"run-{number:02d}"
        files = {"report.md": 2_000, "brief.md": 1_000}
        if number % 2 == 0:
            files.update({f"target/debug/deps/unit-{part}.o": 4_096 * (part + 1) for part in range(8)})
            files.update({f"node_modules/pkg-{part}/index.js": 512 for part in range(8)})
        for name, size in files.items():
            path = run / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"x" * size)


def _write_repo300(repo: Path, home: Path) -> None:
    """Create a deterministic 300-file git repository for `extract-assets`."""
    _init_git_repo(repo, home)

    fixed_files: dict[str, str] = {
        "AGENTS.md": (
            "# Project instructions\n\n"
            "- Run `python3 -m unittest discover -s tests` before opening a pull request.\n"
            "- Search with `rg` instead of `grep`.\n"
        ),
        "README.md": "# Perf fixture repository\n\nDeterministic 300-file repository for benchmark scans.\n",
        "Makefile": (
            ".PHONY: test lint build\n"
            "test:\n\tpython3 -m unittest discover -s tests\n"
            "lint:\n\tpython3 scripts/check.py\n"
            "build:\n\tpython3 -m compileall -q src\n"
        ),
        "package.json": json.dumps(
            {
                "name": "perf-fixture-repo",
                "version": "1.0.0",
                "private": True,
                "scripts": {
                    "test": "node scripts/check.js",
                    "lint": "eslint src/",
                    "build": "tsc --noEmit",
                },
            },
            indent=2,
            sort_keys=True,
        )
        + "\n",
        "pyproject.toml": (
            "[project]\nname = \"perf-fixture-repo\"\nversion = \"1.0.0\"\n\n"
            "[tool.ruff]\nline-length = 100\n"
        ),
        ".editorconfig": "root = true\n\n[*]\nindent_style = space\nindent_size = 4\nend_of_line = lf\n",
        ".pre-commit-config.yaml": (
            "repos:\n  - repo: local\n    hooks:\n"
            "      - id: unit-tests\n        name: unit-tests\n"
            "        entry: python3 -m unittest\n        language: system\n"
        ),
        ".github/workflows/ci.yml": (
            "name: CI\non: [push, pull_request]\njobs:\n  test:\n    runs-on: ubuntu-latest\n"
            "    steps:\n      - uses: actions/checkout@v4\n"
            "      - run: python3 -m unittest discover -s tests\n"
        ),
        "docs/standards.md": (
            "# Standards\n\n"
            "- Keep functions small and deterministic.\n"
            "- Validate external inputs at boundaries.\n"
        ),
        "scripts/check.sh": "#!/usr/bin/env bash\nset -euo pipefail\npython3 -m unittest discover -s tests\n",
    }

    for rel, content in sorted(fixed_files.items()):
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")

    # Add 290 deterministic source and test files to reach exactly 300 tracked files.
    remaining = 300 - len(fixed_files)
    src_count = remaining // 2
    test_count = remaining - src_count

    for i in range(src_count):
        bucket = i // 30
        target = repo / "src" / f"pkg_{bucket:02d}" / f"mod_{i:03d}.py"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            f'"""Deterministic fixture module {i:03d}."""\n\n'
            f"MODULE_ID = {i}\n\n\n"
            f"def compute_{i:03d}(value: int) -> int:\n"
            f"    return (value * {i + 3} + 7) % 1009\n",
            encoding="utf-8",
        )

    for i in range(test_count):
        bucket = i // 30
        target = repo / "tests" / f"suite_{bucket:02d}" / f"test_mod_{i:03d}.py"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            f'"""Deterministic fixture test {i:03d}."""\n\n'
            f"def test_case_{i:03d}() -> None:\n"
            f"    assert ({i} + 1) > 0\n",
            encoding="utf-8",
        )

    _commit_all(repo, home, "Initial 300-file fixture repository")


def _capture_payload(key: str = "release-notes.md", title: str = "Release notes") -> dict[str, object]:
    return {
        "schema_version": 1,
        "kind": "playbooks",
        "key": key,
        "title": title,
        "use_when": f"Prepare {title.lower()} for a tagged version.",
        "prerequisites": ["Run from a clean Git checkout."],
        "steps": [
            "Identify the previous release tag.",
            "Review all commits since that tag and group user-visible changes.",
        ],
        "verification": [
            "Confirm every listed commit exists in Git history.",
        ],
        "guardrails": [
            "Do not include machine-local paths or credentials.",
        ],
    }


def _scout_report_text() -> str:
    return (
        "# Scout report: perf-task-01\n\n"
        "**Status:** COMPLETE\n\n"
        "## Summary\n\n"
        "- **Status:** COMPLETE\n"
        "- **Answered:** 1 of 1 questions\n"
        "- **Key places:** `src/app.py:12`\n"
        "- **Memory:** tools unavailable\n"
        "- **Next:** Start in `src/app.py:12`.\n\n"
        "## 1. Answers\n\n"
        "1. The entrypoint lives in `src/app.py:12` and returns zero on success.\n\n"
        "## 2. Map\n\n"
        "| Place (`path:lines`) | Symbol, key or heading | What it does |\n"
        "| --- | --- | --- |\n"
        "| `src/app.py:12-20` | `run_task` | Executes the fixture task |\n\n"
        "## 3. Findings\n\n"
        "### Finding 1: Entrypoint behavior\n\n"
        "- **Place:** `src/app.py:12-20` (`run_task`)\n"
        "- **Related config or doc:** none\n\n"
        "```python\n"
        "def run_task():\n"
        "    return 0\n"
        "```\n\n"
        "- **How it works:** Returns zero when inputs are valid.\n"
        "- **Invariants and traps:** None.\n\n"
        "## 4. Callers and blast radius\n\n"
        "- **Called by:** `src/main.py:5` (`main`)\n"
        "- **Calls into:** standard library only\n"
        "- **Tests:** `tests/test_app.py:1-10`\n\n"
        "## 5. Dead ends and gaps\n\n"
        "- **Checked, not found:** none\n"
        "- **Not verified:** none\n\n"
        "## 6. Where to start\n\n"
        "1. `src/app.py:12-20` (`run_task`): primary entrypoint.\n"
    )


def tracked_plugin(plugin_src: Path, tmp_root: Path) -> Path:
    """Copy tracked working files. Use the source in place if Git tracks no files there."""
    if not plugin_src.is_dir():
        raise FixtureError("missing plugin source directory")

    # Git hooks can pass the caller's repository and index to child processes.
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}

    def git(*args: str) -> subprocess.CompletedProcess[bytes]:
        try:
            return subprocess.run(["git", *args], cwd=plugin_src, env=env, capture_output=True)
        except OSError:
            raise FixtureError("could not run Git") from None

    worktree = git("rev-parse", "--is-inside-work-tree")
    if worktree.returncode:
        # A broken .git file and a directory outside Git both fail rev-parse.
        source = plugin_src.resolve()
        if any(os.path.lexists(parent / ".git") for parent in (source, *source.parents)):
            raise FixtureError("Git could not read the plugin repository")
        return plugin_src
    if worktree.stdout.strip() != b"true":
        return plugin_src

    tracked = git("ls-files", "-z")
    if tracked.returncode:
        raise FixtureError("Git could not list tracked plugin files")
    if not tracked.stdout:
        return plugin_src

    dest = tmp_root / "byte-stack"
    dest.mkdir()
    for name in dict.fromkeys(tracked.stdout.split(b"\0")[:-1]):
        relative = Path(os.fsdecode(name))
        src = plugin_src / relative
        if not os.path.lexists(src) or (not src.is_symlink() and not src.is_file()):
            continue
        (dest / relative).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dest / relative, follow_symlinks=False)
    return dest


def build_fixtures(root: Path, plugin_src: Path) -> dict[str, object]:
    """Build all deterministic fixtures under `root` and return a path descriptor dict."""
    if root.is_symlink():
        raise FixtureError("destination path is not an empty directory")
    if root.exists():
        if not root.is_dir():
            raise FixtureError("destination path is not an empty directory")
        if any(root.iterdir()):
            raise FixtureError("refusing to overwrite non-empty destination directory")
    root = root.resolve()
    plugin_src = plugin_src.resolve()
    if not plugin_src.is_dir():
        raise FixtureError("missing plugin source directory")
    root.mkdir(parents=True, exist_ok=True)

    home = root / "home"
    claude_dir = home / ".claude"
    state_dir = claude_dir / "handoff-state"
    plugins_dir = claude_dir / "plugins"
    state_dir.mkdir(parents=True, exist_ok=True)
    plugins_dir.mkdir(parents=True, exist_ok=True)

    _write_json(
        claude_dir / "settings.json",
        {
            "autoCompactWindow": FIXED_WINDOW,
            "modelSettings": {FIXED_MODEL: {"autoCompactWindow": FIXED_WINDOW}},
        },
    )
    _write_json(plugins_dir / "installed_plugins.json", {"version": 2, "plugins": {}})

    # Main project git repository (initialized with .byte-stack/ and a captured asset).
    project = root / "project"
    _init_git_repo(project, home)
    (project / "AGENTS.md").write_text("# Fixture project rules\n\nFollow repo standards.\n", encoding="utf-8")
    (project / "README.md").write_text("# Fixture project\n", encoding="utf-8")
    (project / "src").mkdir(parents=True, exist_ok=True)
    (project / "src" / "app.py").write_text("def run_task():\n    return 0\n", encoding="utf-8")
    (project / "handoff").mkdir(parents=True, exist_ok=True)
    saved_handoff = project / "handoff" / f"handoff-{FIXED_HANDOFF_TS}-sesscomp.md"
    saved_handoff.write_text(
        "# Handoff\n\n- Branch: `main`\n- Next: Continue deterministic perf scan.\n",
        encoding="utf-8",
    )
    os.utime(saved_handoff, (1_767_225_600, 1_767_225_600))
    _commit_all(project, home, "Initial project commit")

    # Initialize .byte-stack/ in project.
    _byte_stack(plugin_src, "init", cwd=project, env=_git_env(home))

    # Capture payload & captured asset inside project/.byte-stack/playbooks/release-notes.md.
    payloads_dir = root / "payloads"
    payloads_dir.mkdir(parents=True, exist_ok=True)
    capture_existing_payload = payloads_dir / "capture_existing.json"
    capture_preview_payload = payloads_dir / "capture_preview.json"
    _write_json(capture_existing_payload, _capture_payload("release-notes.md", "Release notes"))
    _write_json(capture_preview_payload, _capture_payload("perf-check.md", "Performance check"))

    _byte_stack(
        plugin_src,
        "capture-playbook",
        "write",
        "--payload",
        str(capture_existing_payload),
        "--cwd",
        str(project),
        cwd=project,
        env=_git_env(home),
    )
    _commit_all(project, home, "Add initialized .byte-stack assets")

    # Fresh init repo (no .byte-stack/ yet; reset helper deletes .byte-stack/ before each run).
    init_repo = root / "init_repo"
    _init_git_repo(init_repo, home)
    (init_repo / "README.md").write_text("# Fresh init repo\n", encoding="utf-8")
    _commit_all(init_repo, home, "Initial fresh init repo")

    # 300-file repo for extract-assets.
    repo300 = root / "repo300"
    _write_repo300(repo300, home)

    # Transcripts.
    transcripts_dir = root / "transcripts"
    t_64kb = transcripts_dir / "transcript_64kb.jsonl"
    t_1mb = transcripts_dir / "transcript_1mb.jsonl"
    t_4mb = transcripts_dir / "transcript_4mb.jsonl"
    t_8mb = transcripts_dir / "transcript_8mb_boundary.jsonl"
    t_over = transcripts_dir / "transcript_over_threshold.jsonl"
    write_transcript(t_64kb, 64 * 1024, with_boundary=False, final_tokens=50_000)
    write_transcript(t_1mb, 1024 * 1024, with_boundary=False, final_tokens=50_000)
    write_transcript(t_4mb, 4 * 1024 * 1024, with_boundary=False, final_tokens=50_000)
    write_transcript(t_8mb, 8 * 1024 * 1024, with_boundary=True, final_tokens=50_000)
    write_transcript(t_over, 64 * 1024, with_boundary=False, final_tokens=90_000)

    # Hook stdin payloads.
    events_dir = root / "events"
    events_dir.mkdir(parents=True, exist_ok=True)
    hook_events: dict[str, dict[str, object]] = {
        "pre_pr_reminder.json": {
            "hook_event_name": "PreToolUse",
            "session_id": "perf-prrm-0001",
            "cwd": str(project),
            "tool_name": "Bash",
            "tool_input": {"command": "gh pr create --title 'fix: example' --body 'Example.'"},
        },
        "hook_noop.json": {
            "hook_event_name": "PostToolUse",
            "session_id": "perf-noop-0001",
            "cwd": str(project),
            "tool_name": "Read",
            "tool_input": {"file_path": str(project / "README.md")},
            "transcript_path": str(t_64kb),
        },
        "hook_64kb.json": {
            "hook_event_name": "PostToolUse",
            "session_id": "perf-64kb-0001",
            "cwd": str(project),
            "tool_name": "Read",
            "tool_input": {"file_path": str(project / "README.md")},
            "transcript_path": str(t_64kb),
        },
        "hook_1mb.json": {
            "hook_event_name": "PostToolUse",
            "session_id": "perf-1mb-0001",
            "cwd": str(project),
            "tool_name": "Read",
            "tool_input": {"file_path": str(project / "README.md")},
            "transcript_path": str(t_1mb),
        },
        "hook_4mb.json": {
            "hook_event_name": "PostToolUse",
            "session_id": "perf-4mb-0001",
            "cwd": str(project),
            "tool_name": "Read",
            "tool_input": {"file_path": str(project / "README.md")},
            "transcript_path": str(t_4mb),
        },
        "hook_8mb_boundary.json": {
            "hook_event_name": "PostToolUse",
            "session_id": "perf-8mb-0001",
            "cwd": str(project),
            "tool_name": "Read",
            "tool_input": {"file_path": str(project / "README.md")},
            "transcript_path": str(t_8mb),
        },
        "hook_prompt_trigger.json": {
            "hook_event_name": "UserPromptSubmit",
            "session_id": "perf-trig-0001",
            "cwd": str(project),
            "transcript_path": str(t_over),
        },
        "hook_pretool_pending.json": {
            "hook_event_name": "PreToolUse",
            "session_id": "perf-pend-0001",
            "cwd": str(project),
            "tool_name": "Write",
            "tool_input": {"file_path": str(project / "src" / "app.py"), "content": "pass\n"},
            "transcript_path": str(t_64kb),
        },
        "hook_precompact.json": {
            "hook_event_name": "PreCompact",
            "session_id": "perf-prec-0001",
            "cwd": str(project),
            "trigger": "manual",
            "transcript_path": str(t_64kb),
        },
        "hook_session_start.json": {
            "hook_event_name": "SessionStart",
            "session_id": "perf-comp-0001",
            "cwd": str(project),
            "source": "compact",
            "transcript_path": str(t_64kb),
        },
        "drift_pretool_clean.json": {
            "hook_event_name": "PreToolUse",
            "session_id": "perf-drift-0001",
            "cwd": str(project),
            "tool_name": "Bash",
            "tool_input": {"command": "git status"},
        },
        "drift_session_start.json": {
            "hook_event_name": "SessionStart",
            "session_id": "perf-drifts-0001",
            "cwd": str(project),
            "source": "startup",
        },
        "claims_pretool_noop.json": {
            "hook_event_name": "PreToolUse",
            "session_id": "perf-claims-0001",
            "cwd": str(project),
            "tool_name": "Bash",
            "tool_input": {"command": "git status"},
        },
        "claims_post.json": {
            "hook_event_name": "PreToolUse",
            "session_id": "perf-post-0001",
            "cwd": str(project),
            "tool_name": "Bash",
            "tool_input": {"command": f"gh pr comment 1 --body-file {payloads_dir / 'post.md'}"},
        },
    }
    (payloads_dir / "post.md").write_text("Ships 2.1.0.\n", encoding="utf-8")
    (payloads_dir / "post.md.claims").write_text(
        "CLAIM version 2.1.0 || CHECK git grep -q -F run_task -- src/app.py\n", encoding="utf-8"
    )
    for name, payload in hook_events.items():
        _write_json(events_dir / name, payload)

    # Pre-seed persistent state for hook_pretool_pending (read-only during benchmark).
    _write_json(
        state_dir / "perf-pend-0001.json",
        {
            "status": "pending",
            "since": 1_767_225_600.0,
            "armed": 1_767_225_600.0,
            "root": str(project),
            "at": 82_000,
            "path": str(project / "handoff" / f"handoff-{FIXED_HANDOFF_TS}-perfpend.md"),
        },
    )

    # Brief values and scout report.
    briefs_dir = root / "briefs"
    briefs_dir.mkdir(parents=True, exist_ok=True)
    brief_run_dir = briefs_dir / "run"
    brief_run_dir.mkdir(parents=True, exist_ok=True)
    brief_values = briefs_dir / "scout_values.json"
    _write_json(
        brief_values,
        {
            "TASK_ID": "perf-task-01",
            "RUN_DIR": str(brief_run_dir),
            "REPO_ROOT": str(project),
            "CONSUMER": "implementor",
            "QUESTIONS": ["1. Where is the fixture entrypoint defined?"],
            "START_AREAS": "src/app.py",
            "EXTRA_CONSTRAINTS": "none",
        },
    )
    scout_report = briefs_dir / "scout_report.md"
    scout_report.write_text(_scout_report_text(), encoding="utf-8")

    # Recorded bmode manifest for assets_check benchmark.
    assets_dir = root / "assets"
    assets_dir.mkdir(parents=True, exist_ok=True)
    recorded_manifest = assets_dir / "recorded_manifest.json"
    _byte_stack(
        plugin_src,
        "assets",
        "--cwd",
        str(project),
        "record",
        "--out",
        str(recorded_manifest),
        "--watch",
        str(project / "AGENTS.md"),
        cwd=project,
        env={
            **_git_env(home),
            "CLAUDE_CONFIG_DIR": str(claude_dir),
            "CODEX_HOME": str(home / ".codex"),
        },
    )

    # Runs root for the run_dir_usage benchmark.
    runs_root = root / "runs"
    _write_runs_root(runs_root)

    # Fake gh for the merge_gate benchmark, so the gate never reaches the network.
    fake_bin = root / "bin"
    _write_json(fake_bin / "pull_request.json", {"data": {"repository": {"pullRequest": PULL_REQUEST}}})
    fake_gh = fake_bin / "gh"
    fake_gh.write_text('#!/bin/sh\ncat "${0%/*}/pull_request.json"\n', encoding="utf-8")
    fake_gh.chmod(0o755)

    # Scratch output folder for mutable per-run outputs (briefs, record manifest).
    work_dir = root / "work"
    work_dir.mkdir(parents=True, exist_ok=True)

    return {
        "root": str(root),
        "home": str(home),
        "claude_dir": str(claude_dir),
        "state_dir": str(state_dir),
        "project": str(project),
        "init_repo": str(init_repo),
        "repo300": str(repo300),
        "saved_handoff": str(saved_handoff),
        "captured_playbook": str(project / ".byte-stack" / "playbooks" / "release-notes.md"),
        "capture_preview_payload": str(capture_preview_payload),
        "brief_values": str(brief_values),
        "scout_report": str(scout_report),
        "recorded_manifest": str(recorded_manifest),
        "events_dir": str(events_dir),
        "work_dir": str(work_dir),
        "runs_root": str(runs_root),
        "fake_bin": str(fake_bin),
        "pull_request_url": str(PULL_REQUEST["url"]),
        "audit_run": str(work_dir / "audit_run"),
    }


def reset_case(case: str, root: Path) -> None:
    """Reset mutable fixture state before a timed run (used via hyperfine --prepare)."""
    root = root.resolve()
    state_dir = root / "home" / ".claude" / "handoff-state"
    project = root / "project"
    saved_handoff = project / "handoff" / f"handoff-{FIXED_HANDOFF_TS}-sesscomp.md"

    if case == "init_fresh":
        target = root / "init_repo" / ".byte-stack"
        if target.exists():
            shutil.rmtree(target)
    elif case == "audit_plan":
        # `audit plan` refuses a run folder that exists.
        target = root / "work" / "audit_run"
        if target.exists():
            shutil.rmtree(target)
    elif case == "hook_prompt_trigger":
        (state_dir / "perf-trig-0001.json").unlink(missing_ok=True)
    elif case == "hook_precompact":
        _write_json(
            state_dir / "perf-prec-0001.json",
            {
                "status": "done",
                "since": 1_767_225_600.0,
                "armed": 1_767_225_600.0,
                "root": str(project),
                "at": 82_000,
                "handoff": str(saved_handoff),
            },
        )
    elif case == "hook_session_start":
        _write_json(
            state_dir / "perf-comp-0001.json",
            {
                "status": "done",
                "since": 1_767_225_600.0,
                "armed": 1_767_225_600.0,
                "compacting": time.time(),
                "root": str(project),
                "at": 82_000,
                "handoff": str(saved_handoff),
            },
        )
    else:
        raise FixtureError("unknown reset case")


def normalize_stdout(text: str, *, fixture_root: Path, plugin_src: Path) -> str:
    """Normalize dynamic paths and timestamps in benchmark stdout before hashing."""
    out = text.replace("\r\n", "\n")
    for needle, token in (
        (str(fixture_root.resolve()), "<FIXTURE_ROOT>"),
        (str(fixture_root), "<FIXTURE_ROOT>"),
        (str(plugin_src.resolve()), "<PLUGIN_ROOT>"),
        (str(plugin_src), "<PLUGIN_ROOT>"),
    ):
        if needle:
            out = out.replace(needle, token)
    out = TS_HANDOFF_RE.sub("handoff-<TS>-", out)
    out = ISO_TS_RE.sub("<ISO_TS>", out)
    out = PAREN_CLOCK_RE.sub("(<HH:MM:SS>)", out)
    out = HANDOFF_CHECK_HOME_RE.sub("home: <TEMP_HANDOFF_CHECK>", out)
    # `assets check` prints the plugin version, which each release bumps.
    out = LOADED_VERSION_RE.sub("loaded=<VERSION>", out)
    return out


def stdout_digest(text: str, *, fixture_root: Path, plugin_src: Path) -> str:
    """Compute SHA-256 hex digest of normalized stdout."""
    normalized = normalize_stdout(text, fixture_root=fixture_root, plugin_src=plugin_src)
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def fixture_content_digest(root: Path) -> str:
    """Compute a deterministic SHA-256 over generated fixture files (ignoring .git internals and root path)."""
    root = root.resolve()
    root_str = str(root).encode("utf-8")
    hasher = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root)
        if ".git" in rel.parts or rel.parts[0] == "assets":
            # assets/recorded_manifest.json contains plugin_src path & generated_at timestamp
            continue
        if not path.is_file():
            continue
        hasher.update(rel.as_posix().encode("utf-8"))
        hasher.update(b"\x00")
        data = path.read_bytes().replace(root_str, b"<FIXTURE_ROOT>")
        hasher.update(data)
        hasher.update(b"\x00")
    return hasher.hexdigest()


def generate_expected(
    plugin_src: Path,
    config_path: Path = DEFAULT_CONFIG_PATH,
) -> dict[str, object]:
    """Build deterministic fixtures and compute expected normalized stdout digests for all benchmarks."""
    plugin_src = Path(plugin_src).resolve()
    if not plugin_src.is_dir():
        raise FixtureError("missing plugin source directory")
    try:
        cfg = json.loads(Path(config_path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise FixtureError("failed to read benchmark config") from exc
    if not isinstance(cfg, dict) or not isinstance(cfg.get("benchmarks"), list):
        raise FixtureError("invalid benchmark config")

    if str(PERF_DIR) not in sys.path:
        sys.path.insert(0, str(PERF_DIR))
    import sampler as samp_mod

    with tempfile.TemporaryDirectory(prefix="bs-perf-expected-") as tmp:
        plugin_src = tracked_plugin(plugin_src, Path(tmp))
        fixture_root = Path(tmp) / "fixtures"
        fixture_info = build_fixtures(fixture_root, plugin_src)
        digest = fixture_content_digest(fixture_root)
        benchmarks_out: dict[str, dict[str, str]] = {}
        for bench in cfg["benchmarks"]:
            expanded = samp_mod.expand_benchmark(bench, fixture_info, plugin_src)
            exit_ok, _, _, out_digest = samp_mod.verify_benchmark_output(
                expanded,
                fixture_root=fixture_root,
                plugin_src=plugin_src,
                expected_entry=None,
            )
            if not exit_ok:
                raise FixtureError(f"benchmark {expanded['id']} exited with unexpected code")
            benchmarks_out[expanded["id"]] = {"stdout_sha256": out_digest}

    return {
        "schema_version": FIXTURE_VERSION,
        "fixture_digest": digest,
        "benchmarks": benchmarks_out,
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = _FixedParser(prog="fixtures.py")
    sub = parser.add_subparsers(dest="command", required=True)

    p_build = sub.add_parser("build", help="Build deterministic fixtures into a new or empty directory")
    p_build.add_argument("dest", type=Path)
    p_build.add_argument("plugin_src", type=Path)

    p_reset = sub.add_parser("reset", help="Reset mutable fixture state for a benchmark case")
    p_reset.add_argument("case")
    p_reset.add_argument("dest", type=Path)

    p_exp = sub.add_parser("expected", help="Regenerate tests/perf/expected.json from benchmark probes")
    p_exp.add_argument("plugin_src", type=Path)
    p_exp.add_argument(
        "--out",
        default=None,
        help="Destination path for expected JSON (default: tests/perf/expected.json; '-' for stdout)",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    if args.command == "reset":
        try:
            reset_case(args.case, args.dest)
        except FixtureError as exc:
            print(f"fixtures reset error: {exc}", file=sys.stderr)
            return 2
        except OSError:
            print("fixtures reset error: failed to reset fixture state", file=sys.stderr)
            return 2
        return 0
    if args.command == "build":
        try:
            info = build_fixtures(args.dest, args.plugin_src)
        except FixtureError as exc:
            print(f"fixtures build error: {exc}", file=sys.stderr)
            return 2
        except (OSError, subprocess.SubprocessError):
            print("fixtures build error: failed to build fixtures", file=sys.stderr)
            return 2
        print(json.dumps(info, indent=2, sort_keys=True))
        return 0
    if args.command == "expected":
        try:
            payload = generate_expected(args.plugin_src)
            if args.out == "-":
                print(json.dumps(payload, indent=2, sort_keys=True))
            else:
                out_path = Path(args.out) if args.out is not None else DEFAULT_EXPECTED_PATH
                if str(PERF_DIR) not in sys.path:
                    sys.path.insert(0, str(PERF_DIR))
                import baseline as base_mod

                base_mod.atomic_write_json(out_path, payload)
                print("Expected benchmark digests written.")
        except FixtureError as exc:
            print(f"fixtures expected error: {exc}", file=sys.stderr)
            return 2
        except Exception:
            print("fixtures expected error: failed to generate expected digests", file=sys.stderr)
            return 2
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
