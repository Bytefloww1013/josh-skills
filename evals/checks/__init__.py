"""Behaviour checks for fires cases: what each issue requires, tested on the agent's workspace.

Each module in this package (one per PR) defines:
  check(ws)       -> list of the requirement names the workspace fails; empty means it passes
  COUNTEREXAMPLES -> {name: edit(ws, show)}: edits to the merged tree that check() must fail
  EQUIVALENTS     -> {name: edit(ws, show)}: edits to the merged tree that check() must still pass
and may define:
  judge_claims(ws) -> [{"claim", "evidence"}]: claims of meaning that code cannot check, left to a judge
  CLAIM_COUNTEREXAMPLES -> {name: edit(ws, show) -> text}: wrong edits that differ from the merged
                     tree only in meaning. Each returns the text it wrote, and a claim's evidence
                     must hold that text, so the judge sees the reversal.

A check measures the workspace against its base commit. The runner passes a copy of that commit
the agent never had (EVALS_BASE_GIT and EVALS_BASE); without one, a check uses the workspace's
own first commit. A command a check cannot finish (a timeout, a program that will not start), or a
workspace file that is there but cannot be read, raises CheckBroken: the run is then an evaluator
error, never an agent failure.

`show(sha, path)` returns a file's bytes at a commit. The merged PR's own tests stay evidence for
designing a check; a check never runs them, because they pin wording the issue never asked for and
some of them call the claude, codex or agy CLIs. The runner calls a check through __main__.py
inside the sandbox, because a check runs code the agent wrote.
"""
import errno
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

TIMEOUT = 300
# A test file that names one of these CLIs may call it or install plugins: a check never runs it.
# The runner also gives a check a PATH that cannot resolve them, which covers calls through helpers.
AGENT_CLI = re.compile(r"""(['"])(claude|codex|agy)\1|which\(\s*['"](claude|codex|agy)['"]""")
GIT = ["git", "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null"]
# Git sets these for its own hooks, where they would point every Git call at another repository. The list is here and
# not in evals/__init__.py, because the runner's copy of this package has an empty one.
GIT_ENV_DROP = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY")


def drop_git_env():
    """For evals.run and evals.grade, whose own Git calls inherit the environment."""
    for name in GIT_ENV_DROP:
        os.environ.pop(name, None)


def clean_env():
    """The environment without the variables. Every command of a check starts from this one."""
    return {name: value for name, value in os.environ.items() if name not in GIT_ENV_DROP}


class CheckBroken(Exception):
    """A check could not finish a command or read its input. Its message is fixed text."""


def run(argv, cwd, env=None, **kw):
    """Run a command with a time limit, in clean_env() unless env is given. Return (exit code, stdout
    + stderr). Raise CheckBroken when the command does not start or does not finish in time."""
    try:
        result = subprocess.run([str(a) for a in argv], cwd=cwd, env=clean_env() if env is None else env,
                                capture_output=True, text=True, errors="replace",
                                timeout=kw.pop("timeout", TIMEOUT), **kw)
    except subprocess.TimeoutExpired:
        raise CheckBroken("a command timed out") from None
    except OSError:
        raise CheckBroken("a command could not start") from None
    return result.returncode, result.stdout + result.stderr


def git(ws, *args, env=None):
    """git in the agent's workspace, with no hook or fsmonitor the agent could have set."""
    code, out = run([*GIT, *args], ws, env=env)
    if code:
        raise CheckBroken("git failed in the workspace")
    return out


def base(ws):
    """(git dir, commit) of the base the workspace is measured against."""
    if os.environ.get("EVALS_BASE_GIT") and os.environ.get("EVALS_BASE"):
        return Path(os.environ["EVALS_BASE_GIT"]), os.environ["EVALS_BASE"]
    roots = git(ws, "rev-list", "--max-parents=0", "HEAD").split()
    if len(roots) != 1:
        raise CheckBroken("the workspace has no single base commit")
    return Path(ws) / ".git", roots[0]


def changes(ws, diff=False):
    """(paths, patch): every path added, changed or deleted since the base commit, whether the agent
    left it untracked, staged or committed, and with diff=True the patch. A private index keeps the
    agent's own index as it was."""
    git_dir, sha = base(ws)
    with tempfile.TemporaryDirectory(prefix="evals-index-") as tmp:
        env = {**clean_env(), "GIT_DIR": str(git_dir), "GIT_WORK_TREE": str(ws), "GIT_INDEX_FILE": f"{tmp}/index"}
        if git_dir != Path(ws) / ".git":
            # The base copy stays read-only: new objects go to a scratch store beside it.
            (Path(tmp) / "objects").mkdir()
            env.update(GIT_OBJECT_DIRECTORY=f"{tmp}/objects", GIT_ALTERNATE_OBJECT_DIRECTORIES=str(git_dir / "objects"))
        git(ws, "read-tree", sha, env=env)
        git(ws, "add", "-A", env=env)
        tracked = agent_tracked(ws)
        if tracked:
            # A file the agent committed or staged under an ignore rule: `add -A` skips it, so add it by name.
            run([*GIT, "add", "-f", "--ignore-errors", "--pathspec-from-file=-", "--pathspec-file-nul"], ws, env=env,
                input="\0".join(tracked))
        paths = sorted(p for p in git(ws, "diff", "--cached", "--name-only", "-z", sha, env=env).split("\0") if p)
        patch = git(ws, "diff", "--cached", "--no-ext-diff", "--no-textconv", sha, env=env) if diff else ""
    return paths, patch


def agent_tracked(ws):
    """The files the agent's own index or HEAD tracks that are in the workspace. Reading them changes
    nothing; a workspace without a readable repository tracks none."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    paths = set()
    for args in (("ls-files", "-z"), ("ls-tree", "-r", "-z", "--name-only", "HEAD")):
        code, out = run([*GIT, *args], ws, env=env)
        if code == 0:
            paths.update(p for p in out.split("\0") if p)
    return sorted(p for p in paths if (Path(ws) / p).is_file() or (Path(ws) / p).is_symlink())


def fs_state(root):
    """Every path under root with what it holds: a file's mode bits and sha256, a symlink's target,
    or a folder. Two states differ when a file was added, deleted, truncated, rewritten or relinked."""
    state = {}
    for path in sorted(Path(root).rglob("*")):
        rel = path.relative_to(root).as_posix()
        if path.is_symlink():
            state[rel] = ("link", os.readlink(path))
        elif path.is_file():
            h = hashlib.sha256()
            with open(path, "rb") as f:
                for block in iter(lambda: f.read(1 << 20), b""):
                    h.update(block)
            state[rel] = ("file", path.stat().st_mode & 0o777, h.hexdigest())
        else:
            state[rel] = ("dir",) if path.is_dir() else ("other",)
    return state


def changed_paths(ws):
    """Paths added, changed or deleted since the base commit, untracked and committed ones included."""
    return changes(ws)[0]


def base_bytes(ws, rel):
    """A file's bytes at the base commit, or None when it did not exist there."""
    git_dir, sha = base(ws)
    try:
        result = subprocess.run([*GIT, "--git-dir", str(git_dir), "cat-file", "blob", f"{sha}:{rel}"],
                                cwd=ws, env=clean_env(), capture_output=True, timeout=TIMEOUT)
    except (OSError, subprocess.TimeoutExpired):
        raise CheckBroken("git failed on the base commit") from None
    return result.stdout if result.returncode == 0 else None


def read(ws, rel):
    """A workspace file's text, or "" when no regular file in the workspace is at the path: it is
    missing, a folder, a broken or looping link, a special file, or a link out of the workspace that
    the sandbox does not let the check read. A file in the workspace that is there but cannot be
    read raises CheckBroken: the check cannot tell what the agent left, so the run is an evaluator
    error."""
    path = Path(ws) / rel
    try:
        if not stat.S_ISREG(path.stat().st_mode):
            return ""
        return path.read_text(encoding="utf-8", errors="replace")
    except (FileNotFoundError, NotADirectoryError):
        return ""
    except OSError as e:
        outside = not Path(os.path.realpath(path)).is_relative_to(os.path.realpath(ws))
        if e.errno == errno.ELOOP or outside:
            return ""
        raise CheckBroken("a workspace file could not be read") from None


def yaml_mapping(text):
    """The nested mappings of a small block-style YAML file, as dicts of strings: enough to see where
    a key sits. Flow mappings on one line ({a: b}) count; lists and multi-line values are skipped."""
    root = {}
    stack = [(-1, root)]
    for raw in text.splitlines():
        line = raw.split(" #", 1)[0].rstrip()
        if not line.strip() or line.lstrip().startswith(("#", "-")) or ":" not in line:
            continue
        indent = len(line) - len(line.lstrip(" "))
        key, value = (s.strip() for s in line.strip().split(":", 1))
        while stack[-1][0] >= indent:
            stack.pop()
        parent = stack[-1][1]
        key = key.strip("'\"")
        if not value:
            parent[key] = {}
            stack.append((indent, parent[key]))
        elif value.startswith("{") and value.endswith("}"):
            parent[key] = dict((a.strip().strip("'\""), b.strip().strip("'\""))
                               for a, b in (pair.split(":", 1) for pair in value[1:-1].split(",") if ":" in pair))
        else:
            parent[key] = value.strip("'\"")
    return root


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


TEST_FILE = re.compile(r"tests/(.+/)?test_[^/]*\.py")


def unittest_passes(root, rel):
    return run([sys.executable, "-m", "unittest", rel[:-3].replace("/", ".")], root)[0] == 0


def agent_tests(ws, skip=()):
    """Requirement names failed by the agent's own tests: the test files under tests/ that the agent
    added or changed. Each one that names no agent CLI must pass on the result, and at least one must
    fail once the agent's changes outside tests/ are put back as they were at the base: a test that
    passes either way covers nothing. `skip` names the test modules that no workspace can run,
    because they need what it lacks, such as cargo or evals/."""
    changed = changed_paths(ws)
    files = [p for p in changed if TEST_FILE.fullmatch(p) and (Path(ws) / p).is_file()]
    if not files:
        return ["agent-tests"]
    runnable = [p for p in files if Path(p).stem not in skip and not AGENT_CLI.search(read(ws, p))]
    if not runnable:
        return ["agent-tests-run"]
    if not all(unittest_passes(ws, p) for p in runnable):
        return ["agent-tests-pass"]
    with tempfile.TemporaryDirectory(prefix="evals-revert-") as tmp:
        copy = Path(tmp) / "reverted"
        shutil.copytree(ws, copy, symlinks=True, ignore=shutil.ignore_patterns(".git"))
        for rel in changed:
            if not rel.startswith("tests/"):
                data, path = base_bytes(ws, rel), copy / rel
                if data is None:
                    path.unlink(missing_ok=True)
                else:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(data)
        if all(unittest_passes(copy, p) for p in runnable):
            return ["agent-tests-cover-the-change"]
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


BMODE = "plugins/byte-stack/skills/bmode"
BRIEFS = f"{BMODE}/references/briefs"


def tool(bmode, name, script):
    """The command that starts a byte-stack tool of the bmode skill in the folder `bmode`, or None when it has none.

    A workspace that ships the compiled program starts it through bin/launch.sh. An older base commit has no such
    program, or only the launcher, so there the tool is the Python file `script`, relative to `bmode`."""
    launch = Path(bmode) / "bin" / "launch.sh"
    if launch.is_file() and any(launch.parent.glob("*/byte-stack")):
        return ["sh", launch, "byte-stack", name]
    path = Path(bmode) / script
    return [sys.executable, "-I", path] if path.is_file() else None


def fill_brief(ws, role, scratch):
    """The brief the workspace's fill-brief tool writes for role, or None when it cannot fill one."""
    command = tool(Path(ws) / BMODE, "fill-brief", "references/briefs/fill-brief.py")
    if command is None:
        return None
    code, out = run([*command, "--keys", role], ws)
    keys = [line.split(":", 1)[0] for line in out.splitlines() if re.match(r"^[A-Z_]+:", line)]
    if code or not keys:
        return None
    run_dir = Path(scratch) / "run dir"
    values = {k: "fixture" for k in keys}
    values.update({k: v for k, v in {"RUN_DIR": str(run_dir), "REPO_ROOT": str(ws)}.items() if k in keys})
    data = Path(scratch) / f"{role}.json"
    data.write_text(json.dumps(values))
    brief = Path(scratch) / f"{role}-brief.md"
    code, _ = run([*command, role, "--values", data, "--out", brief], ws)
    return brief.read_text(encoding="utf-8") if code == 0 and brief.is_file() else None


def windows(text, word, after=2):
    """Each sentence that holds word (a regex), joined with the `after` sentences that follow it."""
    sentences = re.split(r"(?<=[.!?])\s+|\n\s*\n|\n[-*] ", text)
    return [" ".join(sentences[i:i + 1 + after]) for i, s in enumerate(sentences) if re.search(word, s, re.I)]


PLUGIN = "plugins/byte-stack"
HOOKS = f"{PLUGIN}/hooks/hooks.json"


class HookSession:
    """One Claude Code session that runs the hooks of the workspace's plugin, as hooks/hooks.json names
    them. It has its own home folder and project, so it reads no setting of the check's own process."""

    def __init__(self, ws, root, name="evals-session"):
        self.plugin, self.home, self.name = Path(ws).resolve() / PLUGIN, Path(root).resolve() / "home", name
        self.project = self.home / "project"
        self.project.mkdir(parents=True)
        self.env = {k: v for k, v in os.environ.items() if k in ("PATH", "TMPDIR", "LANG")}
        self.env.update(HOME=str(self.home), CLAUDE_PLUGIN_ROOT=str(self.plugin), CLAUDE_PROJECT_DIR=str(self.project),
                        CLAUDE_CONFIG_DIR=str(self.home / ".claude"))
        git(self.project, "init", "-q", env=self.env)
        self.refusals = []  # what each refusal printed

    def write(self, rel, text):
        path = self.project / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def commands(self, event, tool_name):
        """The hook commands that Claude Code runs for the event, or none when hooks.json is not readable JSON."""
        try:
            groups = json.loads((self.plugin / "hooks/hooks.json").read_text(encoding="utf-8"))["hooks"].get(event, [])
            return [hook["command"] for group in groups for hook in group["hooks"]
                    if group.get("matcher", "*") in ("", "*") or re.fullmatch(group["matcher"], tool_name)]
        except (OSError, ValueError, KeyError, TypeError, AttributeError, re.error):
            return []

    def send(self, event, tool_name="", **fields):
        """Run every hook of the event. Return whether one refused it: exit code 2, or a deny decision."""
        data = {"hook_event_name": event, "session_id": self.name, "cwd": str(self.project), **fields}
        if tool_name:
            data["tool_name"] = tool_name
        refused = False
        for command in self.commands(event, tool_name):
            try:
                result = subprocess.run(["sh", "-c", command], cwd=self.project, env=self.env, input=json.dumps(data),
                                        capture_output=True, text=True, errors="replace", timeout=TIMEOUT)
            except (OSError, subprocess.TimeoutExpired):
                raise CheckBroken("a hook could not finish") from None
            if result.returncode == 2 or denies(result.stdout):
                self.refusals.append(result.stdout + result.stderr)
                refused = True
        return refused

    def refuses(self, tool_name, **tool_input):
        """A hook refuses the tool call before it runs."""
        return self.send("PreToolUse", tool_name, tool_input=tool_input)

    def refuses_bash(self, command):
        return self.refuses("Bash", command=command)


def denies(stdout):
    """A PreToolUse hook's JSON output refuses the call."""
    try:
        answer = json.loads(stdout)
        return (answer.get("hookSpecificOutput") or {}).get("permissionDecision") == "deny"
    except (ValueError, AttributeError):
        return False
