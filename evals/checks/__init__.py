"""Behaviour checks for fires cases: what each issue requires, tested on the agent's workspace.

Each module in this package (one per PR) defines:
  check(ws)       -> list of the requirement names the workspace fails; empty means it passes
  COUNTEREXAMPLES -> {name: edit(ws, show)}: edits to the merged tree that check() must fail
  EQUIVALENTS     -> {name: edit(ws, show)}: edits to the merged tree that check() must still pass

`show(sha, path)` returns a file's bytes at a commit. The merged PR's own tests stay evidence for
designing a check; a check never runs them, because they pin wording the issue never asked for and
some of them call the claude, codex or agy CLIs. The runner calls a check through __main__.py
inside the sandbox, because a check runs code the agent wrote.
"""
import json
import re
import subprocess
import sys
from pathlib import Path

TIMEOUT = 300
# A test file that names one of these CLIs may call it or install plugins: a check never runs it.
AGENT_CLI = re.compile(r"""(['"])(claude|codex|agy)\1|which\(\s*['"](claude|codex|agy)['"]""")


def run(argv, cwd, **kw):
    """Run a command with a time limit. Return (exit code, stdout + stderr); a timeout is exit -1."""
    try:
        result = subprocess.run([str(a) for a in argv], cwd=cwd, capture_output=True, text=True,
                                timeout=kw.pop("timeout", TIMEOUT), **kw)
    except subprocess.TimeoutExpired:
        return -1, ""
    except OSError:
        return -2, ""
    return result.returncode, result.stdout + result.stderr


def git(ws, *args):
    """git in the agent's workspace, with no hook or fsmonitor the agent could have set."""
    code, out = run(["git", "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null", *args], ws)
    if code:
        raise RuntimeError("git failed in the workspace")
    return out


def changed_paths(ws):
    """Paths added, changed or deleted since the workspace's one base commit, untracked files included."""
    git(ws, "add", "-A")
    return sorted(line for line in git(ws, "diff", "--cached", "--name-only", "HEAD").splitlines() if line)


def read(ws, rel):
    path = Path(ws) / rel
    try:
        return path.read_text(encoding="utf-8", errors="replace") if path.is_file() else ""
    except OSError:
        return ""


def frontmatter(text):
    """Top-level `key: value` pairs of a SKILL.md frontmatter block, quotes stripped."""
    lines = text.splitlines()
    fields = {}
    if not lines or lines[0].strip() != "---":
        return fields
    for line in lines[1:]:
        if line.strip() == "---":
            break
        if line[:1] in (" ", "\t", "-") or ":" not in line:
            continue
        key, value = line.split(":", 1)
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        fields[key.strip()] = value
    return fields


def agent_tests(ws, mentions):
    """Requirement names failed by the agent's own tests: test files under tests/ that the agent added
    or changed and that mention `mentions` (a regex). Each one that names no agent CLI must pass."""
    files = [p for p in changed_paths(ws) if re.fullmatch(r"tests/(.+/)?test_[^/]*\.py", p) and (Path(ws) / p).is_file()]
    relevant = [p for p in files if re.search(mentions, read(ws, p))]
    if not relevant:
        return ["agent-tests"]
    runnable = [p for p in relevant if not AGENT_CLI.search(read(ws, p))]
    if not runnable:
        return ["agent-tests-run"]
    for p in runnable:
        code, _ = run([sys.executable, "-m", "unittest", p[:-3].replace("/", ".")], ws)
        if code:
            return ["agent-tests-pass"]
    return []


def restore(ws, show, sha, rel):
    """Put a file back as it was at sha, or delete it when it did not exist there."""
    data = show(sha, rel)
    path = Path(ws) / rel
    if data is None:
        path.unlink(missing_ok=True)
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)


def rewrite(ws, rel, old, new):
    path = Path(ws) / rel
    text = path.read_text(encoding="utf-8")
    if old not in text:
        raise AssertionError(f"{rel}: the edit's anchor text is missing")
    path.write_text(text.replace(old, new), encoding="utf-8")


BRIEFS = "plugins/byte-stack/skills/bmode/references/briefs"


def fill_brief(ws, role, scratch):
    """The brief the workspace's fill-brief.py writes for role, or None when it cannot fill one."""
    script = Path(ws) / BRIEFS / "fill-brief.py"
    code, out = run([sys.executable, "-I", script, "--keys", role], ws)
    keys = [line.split(":", 1)[0] for line in out.splitlines() if re.match(r"^[A-Z_]+:", line)]
    if code or not keys:
        return None
    run_dir = Path(scratch) / "run dir"
    values = {k: "fixture" for k in keys}
    values.update({k: v for k, v in {"RUN_DIR": str(run_dir), "REPO_ROOT": str(ws)}.items() if k in keys})
    data = Path(scratch) / f"{role}.json"
    data.write_text(json.dumps(values))
    brief = Path(scratch) / f"{role}-brief.md"
    code, _ = run([sys.executable, "-I", script, role, "--values", data, "--out", brief], ws)
    return brief.read_text(encoding="utf-8") if code == 0 and brief.is_file() else None


def windows(text, word, after=2):
    """Each sentence that holds word (a regex), joined with the `after` sentences that follow it."""
    sentences = re.split(r"(?<=[.!?])\s+|\n\s*\n|\n[-*] ", text)
    return [" ".join(sentences[i:i + 1 + after]) for i, s in enumerate(sentences) if re.search(word, s, re.I)]
