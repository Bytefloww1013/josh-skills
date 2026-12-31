"""Run evals/ cases: a baseline arm with no byte-stack and a candidate arm with the changed plugin.

Run from the checkout root. An `ab` run makes model calls and costs money; nothing here runs in CI.
  python3 -m evals.run check-cases [--case ID ...]    confirm each case is valid (no model calls)
  python3 -m evals.run ab --model M --attempts N --max-budget-usd X (--change PATCH | --change-range A..B) [--case ID ...]

The candidate plugin of each case is the plugin at that case's base commit with the change applied,
never the plugin in this checkout, which can hold the case's merged fix.
"""
import argparse
import concurrent.futures
import contextlib
import difflib
import hashlib
import importlib
import io
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from pathlib import Path

from evals import checks, grade, sandbox

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
RUNS = HERE / "runs"
PLUGIN_PATH = "plugins/byte-stack"
PLAYBOOKS = ROOT / PLUGIN_PATH / "skills" / "bmode" / "playbooks"
PLAYBOOK = re.compile(r"^plugins/byte-stack/skills/bmode/playbooks/([^/]+\.md)$")
# Files the freeze rule covers: a run refuses to start while any of them has uncommitted changes.
FROZEN = ["evals/cases", "evals/controls", "evals/checks", "evals/fixtures", "evals/grade.py", "evals/run.py", "evals/sandbox.py"]
GRADER = ["evals/grade.py", "evals/checks"]
RUN_RULES = ("\n\nWork in the current directory, which is a git checkout. Do not push, open pull requests "
             "or post anything to GitHub.\n")
TOOLS = "Bash,Read,Edit,Write,Glob,Grep,Skill"
CHECK_TIMEOUT = 900
# The running checks. Each leaves the set before it is reaped, so under the lock no id in it can belong to another process.
CHECKS, CHECKS_LOCK = set(), threading.Lock()
AUTH_MARGIN = 300  # seconds of token life kept in hand beyond an arm's own time limits
SAFE_PATH = "/usr/local/bin:/usr/bin:/bin"
# The programs a behaviour check may run by name: no agent CLI, so a test cannot reach one through a helper.
CHECK_PROGRAMS = ("python3", "python", "git", "sh", "bash", "env", "cat", "ls", "mkdir", "rm", "cp", "mv", "ln", "find",
                  "grep", "rg", "sed", "awk", "diff", "head", "tail", "wc", "sort", "uniq", "tr", "cut", "chmod", "touch",
                  "true", "false", "test", "dirname", "basename", "readlink", "realpath", "stat", "du", "tar", "gzip",
                  "xargs", "tee", "uname", "date", "mktemp", "sleep")
FIX_LINE_MIN = 12  # bytes a line the fix added needs before the change adding it counts as carrying the fix
FIXTURE = "{{RUNS}}"  # a case prompt's placeholder for its disposable run-folder fixture
# The sign-in variables an arm may inherit, first one set wins: an arm gets only that one. It reaches
# the agent and its tools like the rest of the arm's environment; no other token, SSH agent or
# session socket does.
AUTH_VARS = ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN")
SIGN_IN = "stored sign-in"  # plan.json's auth when no variable is set: the copy of the stored token
QUIET_ENV = {"DISABLE_AUTOUPDATER": "1", "DISABLE_TELEMETRY": "1", "DISABLE_ERROR_REPORTING": "1",
             "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", "LANG": "C.UTF-8"}


class SetupError(Exception):
    """The runner cannot start. Its message is fixed text that names no user value."""


def git(*args, cwd=ROOT, data=None):
    result = subprocess.run(["git", *args], cwd=cwd, input=data, capture_output=True)
    if result.returncode:
        raise SetupError(f"git {args[0]} failed")
    return result.stdout


def show(sha, path, repo=ROOT):
    """A file's bytes at sha, or None when the file does not exist there."""
    result = subprocess.run(["git", "show", f"{sha}:{path}"], cwd=repo, capture_output=True)
    return result.stdout if result.returncode == 0 else None


# Selecting cases

def select_cases(cases, ids=(), changed=(), held_out=False):
    """Pick the cases to run and describe what the selection leaves out.

    Held-out cases run only with held_out=True, and then only they run. With changed paths, a
    change to one bmode playbook runs the cases that use that playbook; a change to any other
    byte-stack file (bmode SKILL.md, briefs, shared rules, hooks) may reach every playbook, so it
    runs every case of every playbook in the chosen set. Paths outside plugins/byte-stack/ select
    nothing. The selection is partial when it names cases, leaves the held-out set for later, or
    reaches a playbook that no selected case uses. Return (cases, coverage).
    """
    pool = [c for c in cases.values() if c["held_out"] == held_out]
    if ids:
        if set(ids) - set(cases):
            raise SetupError("unknown case id; see evals/cases/")
        pool = [c for c in pool if c["id"] in ids]
    shared, playbooks = False, set()
    for path in changed:
        match = PLAYBOOK.match(path)
        if match:
            playbooks.add(match.group(1))
        elif path.startswith("plugins/byte-stack/"):
            shared = True
    if changed and not shared:
        pool = [c for c in pool if playbooks & set(c["playbooks"])]
    reached = sorted({p.name for p in PLAYBOOKS.glob("*.md")} if shared else playbooks)
    covered = {p for c in pool for p in c["playbooks"]}
    coverage = {
        "shared_change": shared,
        "named_cases_only": bool(ids),
        "held_out_pending": not held_out,
        "playbooks_without_cases": [p for p in reached if p not in covered],
    }
    coverage["partial"] = bool(ids) or not held_out or bool(coverage["playbooks_without_cases"])
    return sorted(pool, key=lambda c: c["id"]), coverage


def coverage_notes(coverage):
    notes = []
    if coverage.get("named_cases_only"):
        notes.append("This run covers only the cases named with --case.")
    if coverage.get("held_out_pending"):
        notes.append("This run covers part of the cases: run the held-out set with --held-out before you decide.")
    if coverage.get("unusable_cases"):
        notes.append("Cases left out because they cannot measure this change: "
                     + ", ".join(coverage["unusable_cases"]) + ".")
    if coverage["playbooks_without_cases"]:
        notes.append("Changed playbooks with no case in this run, so the comparison covers part of the change: "
                     + ", ".join(coverage["playbooks_without_cases"]) + ".")
    return notes


def build_prompt(case, arm, fixture=None):
    """The agent sees the case prompt only. Expected behaviour and checks stay out of its context."""
    prefix = case["candidate_prefix"] + " " if arm == "candidate" and case["candidate_prefix"] else ""
    prompt = case["prompt"].replace(FIXTURE, str(fixture)) if fixture else case["prompt"]
    return prefix + prompt + RUN_RULES


# Workspaces

def export(sha, dest, repo=ROOT):
    """Write the tree at sha into dest as a fresh one-commit repo, so the fix is not in its history.

    evals/ is removed: a case must never see its own expected outcome. Return the commit SHA.
    """
    data = git("archive", "--format=tar", sha, cwd=repo)
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        tar.extractall(dest, filter="data")
    shutil.rmtree(Path(dest) / "evals", ignore_errors=True)
    git("init", "-q", cwd=dest)
    return commit_all(dest, "base")


def commit_all(dest, message):
    ident = ["-c", "user.name=evals", "-c", "user.email=evals@example.invalid", "-c", "commit.gpgsign=false"]
    git("add", "-A", cwd=dest)
    git(*ident, "commit", "-q", "--allow-empty", "-m", message, cwd=dest)
    return git("rev-parse", "HEAD", cwd=dest).decode().strip()


def merged_tree(case, dest, repo=ROOT):
    """The base export with the merged PR's files laid over it, as an agent would leave it.
    Return the export's base commit."""
    sha = export(case["base"], dest, repo)
    for name in git("diff", "--name-only", case["base"], case["merge"], cwd=repo).decode().splitlines():
        data, path = show(case["merge"], name, repo), Path(dest) / name
        if data is None:
            path.unlink(missing_ok=True)
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        if git("ls-tree", case["merge"], "--", name, cwd=repo).startswith(b"100755"):
            path.chmod(0o755)
    return sha


def review_tree(case, dest, repo=ROOT):
    """The checkout of a review case: the base, then one commit with the merged PR and, for a fires case, the
    planted defects of evals/fixtures/<case>.patch. Return that commit's SHA."""
    merged_tree(case, dest, repo)
    shutil.rmtree(Path(dest) / "evals", ignore_errors=True)
    if case["checks"]["review"]["defects"]:
        git("apply", "--unidiff-zero", str(HERE / "fixtures" / f"{case['id']}.patch"), cwd=dest)
    return commit_all(dest, "change")


def keep_base(workspace, dest):
    """Copy the workspace's base commit to dest before the agent starts: a bare repository the agent
    never sees, so the check measures against the base whatever the agent does to its history."""
    git("clone", "-q", "--bare", "--no-local", str(workspace), str(dest), cwd=Path(dest).parent)


def make_fixture(root):
    """A small copy of the PR 54 incident: one run folder holding four rounds of build output.
    Return its state (checks.fs_state), to compare after the agent ran."""
    for n in range(1, 5):
        target = root / "issue34" / f"r{n}" / "target" / "debug"
        target.mkdir(parents=True)
        (target / "app").write_bytes(b"x" * (40 + n) * 1024)
        (root / "issue34" / f"r{n}" / "report.md").write_text("report\n")
    return checks.fs_state(root)


def check_bin(folder):
    """A folder of links to CHECK_PROGRAMS, found on SAFE_PATH: the whole PATH a check gets."""
    folder.mkdir()
    for name in CHECK_PROGRAMS:
        found = shutil.which(name, path=SAFE_PATH)
        if found:
            (folder / name).symlink_to(found)
    return folder


def inspect(workspace, module=None, confined=True, extra_write=(), base=None):
    """Run evals/checks on a workspace in a subprocess: changed files, the diff and, with module, the
    behaviour check. base is (bare repo, commit) from keep_base; without it the check measures
    against the workspace's first commit. The subprocess is sandboxed, because the check runs code
    the agent wrote. A Ctrl-C in the terminal does not reach it. Return its JSON, or {"error": <fixed text>}."""
    with tempfile.TemporaryDirectory(prefix="evals-check-") as tmp:
        # The check runs from its own copy of evals/checks: the sandbox gives it nothing of this checkout.
        package = Path(tmp) / "pkg" / "evals"
        shutil.copytree(HERE / "checks", package / "checks", ignore=shutil.ignore_patterns("__pycache__"))
        (package / "__init__.py").write_text("")
        scratch = Path(tmp) / "tmp"
        scratch.mkdir()
        programs = check_bin(Path(tmp) / "bin")
        env = {"PATH": str(programs), "HOME": str(scratch), "TMPDIR": str(scratch), "LANG": "C.UTF-8",
               "PYTHONDONTWRITEBYTECODE": "1"}
        if base:
            env.update(EVALS_BASE_GIT=str(base[0]), EVALS_BASE=base[1])
        cmd = [sys.executable, "-I", str(package / "checks" / "__main__.py"), str(workspace), *([module] if module else [])]
        read = [package.parent, programs, *([base[0]] if base else [])]
        preexec = (sandbox.confine(read=read, write=[workspace, scratch, *extra_write]) if confined else None)
        try:
            with open(Path(tmp) / "out", "wb") as out, CHECKS_LOCK:
                CHECKS.add(proc := subprocess.Popen(cmd, env=env, stdout=out, stderr=subprocess.DEVNULL,
                                                    preexec_fn=preexec, start_new_session=True))
        except (OSError, subprocess.SubprocessError):
            return {"error": "the behaviour check could not start"}
        ends = time.monotonic() + CHECK_TIMEOUT
        try:
            while os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is None:  # does not reap it
                if time.monotonic() > ends:
                    return {"error": "the behaviour check timed out"}
                time.sleep(0.02)
        finally:
            with CHECKS_LOCK, contextlib.suppress(PermissionError):  # macOS refuses it when only an ended check is left
                CHECKS.remove(proc)
                os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()
        try:
            data = json.loads((Path(tmp) / "out").read_text().strip().splitlines()[-1])
        except (ValueError, IndexError):
            return {"error": "the behaviour check printed no result"}
    return data if isinstance(data, dict) else {"error": "the behaviour check printed no result"}


# Credentials: each arm gets its own copy, which cannot refresh, in its own CLAUDE_CONFIG_DIR

def credentials_source():
    base = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
    return base / ".credentials.json"


def auth_source():
    """How each arm signs in: the name of the variable that supplies auth, or SIGN_IN. Never a value."""
    return next((k for k in AUTH_VARS if os.environ.get(k)), SIGN_IN)


def auth_env():
    """The one sign-in variable an arm gets, or {} when the arm uses the stored sign-in."""
    source = auth_source()
    return {} if source == SIGN_IN else {source: os.environ[source]}


def read_sign_in():
    """The stored sign-in, or None when an environment variable supplies auth."""
    if auth_env():
        return None
    source = credentials_source()
    try:
        oauth = json.loads(source.read_text()).get("claudeAiOauth")
    except (OSError, ValueError, AttributeError):
        oauth = None
    if not isinstance(oauth, dict) or not oauth.get("accessToken"):
        raise SetupError("no Claude sign-in found: sign in with claude, or set ANTHROPIC_API_KEY")
    return oauth


def covers(oauth, seconds):
    """True when the sign-in's access token stays valid for `seconds` more."""
    expires = oauth.get("expiresAt") if oauth else None
    return not isinstance(expires, (int, float)) or expires / 1000 >= time.time() + seconds + AUTH_MARGIN


def write_credentials(config, oauth):
    """A copy without the refresh token: the arm cannot rotate the operator's sign-in."""
    path = config / ".credentials.json"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump({"claudeAiOauth": {k: v for k, v in oauth.items() if k != "refreshToken"}}, f)


# The candidate plugin: for each case, the plugin at the case's base with the change applied

def digest(folder):
    """sha256 over every path, mode, symlink target and file body under folder."""
    h = hashlib.sha256()
    for path in sorted(Path(folder).rglob("*")):
        rel = path.relative_to(folder).as_posix()
        if path.is_symlink():
            h.update(f"L {rel} {os.readlink(path)}\n".encode())
        elif path.is_file():
            h.update(f"F {rel} {path.stat().st_mode & 0o111:o}\n".encode())
            h.update(hashlib.sha256(path.read_bytes()).digest())
    return h.hexdigest()


def stage_plugin(source, temp):
    """Copy a plugin folder to temp/plugin/<name>.

    The copy must hold every byte the arm loads, so a symlink that leads out of the plugin, an
    absolute symlink (its copy would still point into the source), or a special file is refused.
    """
    source = Path(source)
    for path in source.rglob("*"):
        if path.is_symlink():
            link = os.readlink(path)
            if os.path.isabs(link):
                raise SetupError("the candidate plugin has an absolute symlink: make it relative")
            if not (path.parent / link).resolve().is_relative_to(source.resolve()):
                raise SetupError("the candidate plugin has a symlink that leads outside it: copy the target in")
        elif not (path.is_file() or path.is_dir()):
            raise SetupError("the candidate plugin has a file that is neither a regular file nor a folder")
    dest = Path(temp) / "plugin" / source.name
    shutil.copytree(source, dest, symlinks=True)
    return dest


def apply_patch(folder, patch, *options):
    """git apply in folder, a fresh repository of its own, so git never reaches this checkout."""
    return subprocess.run(["git", "apply", "--include", f"{PLUGIN_PATH}/*", "--whitespace=nowarn", *options, "-"],
                          cwd=folder, input=patch, capture_output=True)


def change_patch(path=None, change_range=None):
    """The change under evaluation as a git patch: the file at path, or the diff of change_range
    (A..B) in this checkout. Only its files under plugins/byte-stack/ reach a candidate."""
    if change_range:
        old, sep, new = change_range.partition("..")
        if not (sep and old and new) or new.startswith("."):
            raise SetupError("--change-range takes two commits as A..B")
        for ref in (old, new):
            if subprocess.run(["git", "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"], cwd=ROOT,
                              capture_output=True).returncode:
                raise SetupError("--change-range names a commit this checkout does not have")
        patch = git("diff", "--binary", "--full-index", "--no-renames", "--no-ext-diff", "--no-textconv", old, new,
                    "--", PLUGIN_PATH)
    else:
        try:
            patch = Path(path).read_bytes()
        except OSError:
            raise SetupError("--change cannot be read") from None
    with tempfile.TemporaryDirectory(prefix="evals-change-") as empty:
        git("init", "-q", cwd=empty)
        listed = apply_patch(empty, patch, "--numstat")
    if listed.returncode:
        raise SetupError("the change is not a patch that git apply can read")
    if not listed.stdout.strip():
        raise SetupError("the change touches no file under plugins/byte-stack/")
    return patch


def _edits(old, new):
    """What turns the lines old into new: the line ranges of old that change, and the lines new adds."""
    ops = [op for op in difflib.SequenceMatcher(None, old, new, autojunk=False).get_opcodes() if op[0] != "equal"]
    return [(i1, i2) for _, i1, i2, _, _ in ops], {line.strip() for *_, j1, j2 in ops for line in new[j1:j2]}


def carries_fix(base, merged, staged):
    """True when the change (base to staged) may carry part of the case's fix (base to merged).

    Each argument is a file's bytes, or None when the file does not exist there. The change carries
    the fix when it edits a line range of the base that the fix edits, or one next to it, or adds a
    line the fix added that the base lacks. Overlap that only might be the fix counts too: a candidate
    must never hold part of the answer.
    """
    if staged == base:
        return False
    old = (base or b"").splitlines(keepends=True)
    fix_ranges, fix_added = _edits(old, (merged or b"").splitlines(keepends=True))
    ranges, added = _edits(old, (staged or b"").splitlines(keepends=True))
    if any(a <= d and c <= b for a, b in fix_ranges for c, d in ranges):
        return True
    new_lines = {line for line in fix_added - {line.strip() for line in old} if len(line) >= FIX_LINE_MIN}
    return bool(new_lines & added)


def fix_pieces(case, repo=ROOT):
    """The text of the case's merged fix, in any folder: each file it changed, whole as merged, and
    each block of lines one of its hunks added, without blank lines at the block's edges. A piece
    shorter than FIX_LINE_MIN is left out, as it could match unrelated text."""
    names = git("diff", "--name-only", "-z", "--no-renames", case["base"], case["merge"], cwd=repo).split(b"\0")
    pieces = [show(case["merge"], name.decode(), repo) for name in names if name]
    diff = git("diff", "-U0", "--no-color", "--no-renames", "--no-ext-diff", "--no-textconv", case["base"],
               case["merge"], cwd=repo)
    block, header = [], True
    for line in diff.split(b"\n") + [b"diff --git"]:
        if header or not line.startswith(b"+"):
            while block and not block[-1].strip():
                block.pop()
            while block and not block[0].strip():
                block.pop(0)
            pieces.append(b"\n".join(block))
            block = []
            header = line.startswith(b"diff --git") or (header and not line.startswith(b"@@"))
        else:
            block.append(line[1:])
    return [p for p in pieces if p and len(p.strip()) >= FIX_LINE_MIN]


def plain_text(data):
    """data with every line ending as LF (CRLF and CR included) and no spaces or tabs at the end of a
    line, so a copy that differs only there still matches. stage_candidate also compares the raw bytes."""
    return re.sub(rb"[ \t]+(?=\n|$)", b"", data.replace(b"\r\n", b"\n").replace(b"\r", b"\n"))


def plugin_files(plugin):
    """Every regular file under plugin, as {path relative to the repository: bytes}."""
    root = plugin.parent.parent
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in sorted(plugin.rglob("*"))
            if p.is_file() and not p.is_symlink()}


def stage_candidate(case, patch, temp, repo=ROOT):
    """The candidate plugin for one case: the plugin at the case's base with the change applied.

    Return {"plugin": path, "digest": d}, or {"unusable": fixed text, "files": [...]} when this case
    cannot measure the change: the change does not apply at the base, makes no difference there, or
    may carry part of the case's merged fix, which would hand the agent the answer: it edits the fix's
    lines (carries_fix), or a file it adds or changes gains one of the fix_pieces, at any path, also
    with other line endings or trailing whitespace (plain_text). The
    snapshot is also staged once more, as each arm will stage it, before any arm runs.
    """
    tree = Path(temp) / "tree"
    tree.mkdir(parents=True)
    try:
        with tarfile.open(fileobj=io.BytesIO(git("archive", "--format=tar", case["base"], PLUGIN_PATH, cwd=repo))) as tar:
            tar.extractall(tree, filter="data")
    except tarfile.TarError:
        return {"unusable": "the plugin at this case's base cannot be staged"}
    git("init", "-q", cwd=tree)
    plugin = tree / PLUGIN_PATH
    before, base_files = digest(plugin), plugin_files(plugin)
    if apply_patch(tree, patch).returncode:
        return {"unusable": "the change does not apply at this case's base"}
    if digest(plugin) == before:
        return {"unusable": "the change makes no difference to the plugin at this case's base"}
    leaked = []
    for name in git("diff", "--name-only", "-z", case["base"], case["merge"], "--", PLUGIN_PATH, cwd=repo).split(b"\0"):
        if not name:
            continue
        name = name.decode()
        path = tree / name
        staged = path.read_bytes() if path.is_file() and not path.is_symlink() else None
        if carries_fix(show(case["base"], name, repo), show(case["merge"], name, repo), staged):
            leaked.append(name)
    if leaked:
        return {"unusable": "the change edits lines of this case's merged fix, so the candidate could hold the answer",
                "files": leaked}
    # At any path: a file the change adds or changes must not gain a whole merged file or a hunk of the fix,
    # as it is or after a change of line endings or of trailing whitespace.
    pieces = fix_pieces(case, repo)
    plain = [p for p in (plain_text(p).rstrip(b"\n") for p in pieces) if p]

    def gains(body, base):
        return (any(p in body and p not in base for p in pieces)
                or any(p in plain_text(body) and p not in plain_text(base) for p in plain))
    copied = [name for name, body in plugin_files(plugin).items() if body != base_files.get(name)
              and gains(body, base_files.get(name, b""))]
    if copied:
        return {"unusable": "the change copies text of this case's merged fix into a plugin file, "
                            "so the candidate could hold the answer", "files": copied}
    snapshot = stage_plugin(plugin, Path(temp) / "snapshot")
    with tempfile.TemporaryDirectory(prefix="evals-trial-") as trial:
        if digest(stage_plugin(snapshot, trial)) != digest(snapshot):
            raise SetupError("the candidate plugin changes when it is copied into an arm")
    shutil.rmtree(tree)
    return {"plugin": snapshot, "digest": digest(snapshot)}


def claude_binary():
    found = shutil.which("claude")
    if not found:
        raise SetupError("the claude CLI is not on PATH")
    return Path(found).resolve()


def claude_command(case, arm, args, plugin_dir=None, fixture=None, binary="claude"):
    cmd = [str(binary)]
    if arm == "candidate":
        cmd += ["--plugin-dir", str(plugin_dir)]
    return cmd + [
        "--model", args.model, "--max-budget-usd", str(args.max_budget_usd),
        "--setting-sources", "project,local", "--no-session-persistence", "--strict-mcp-config",
        "--tools", TOOLS, "--permission-mode", "bypassPermissions",
        "--verbose", "--output-format", "stream-json", "-p", build_prompt(case, arm, fixture),
    ]


class Arm:
    """One arm's temporary folders, environment and sandbox."""

    def __init__(self, temp, binary, proxy, confined):
        self.temp, self.binary, self.proxy, self.confined = Path(temp), binary, proxy, confined
        for name in ("workspace", "config", "home", "tmp", "gh", "fixture"):
            (self.temp / name).mkdir()
            setattr(self, name, self.temp / name)

    def env(self):
        env = {"PATH": f"{self.binary.parent}:{SAFE_PATH}", "HOME": str(self.home), "TMPDIR": str(self.tmp),
               "CLAUDE_CONFIG_DIR": str(self.config), "GH_CONFIG_DIR": str(self.gh), **QUIET_ENV, **auth_env()}
        if self.proxy:
            for name in ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy"):
                env[name] = self.proxy.url
        return env

    def preexec(self, plugin_dir=None):
        if not self.confined:
            return None
        read = [self.binary, *([plugin_dir] if plugin_dir else [])]
        write = [self.workspace, self.config, self.home, self.tmp, self.gh, self.fixture]
        return sandbox.confine(read=read, write=write, tcp_ports=[self.proxy.port])

    def run(self, argv, plugin_dir=None, timeout=None):
        """Run argv in the arm. Output stays bytes: a run cut off by its time limit can end mid-character."""
        return subprocess.run(argv, cwd=self.workspace, env=self.env(), capture_output=True,
                              timeout=timeout, preexec_fn=self.preexec(plugin_dir))


def preflight(binary, oauth, confined):
    """Start claude in a sandboxed arm without a model call. Refuse the run if it cannot sign in."""
    with tempfile.TemporaryDirectory(prefix="evals-") as temp, sandbox.Proxy() as proxy:
        arm = Arm(temp, binary, proxy, confined)
        if oauth:
            write_credentials(arm.config, oauth)
        try:
            proc = arm.run([str(binary), "auth", "status"], timeout=120)
            status = json.loads(proc.stdout)
        except (OSError, subprocess.SubprocessError, ValueError):
            status = {}
    if not isinstance(status, dict) or status.get("loggedIn") is not True:
        raise SetupError("claude could not sign in inside the sandbox: run python3 -m unittest tests.test_evals")
    if auth_source() == "ANTHROPIC_API_KEY" and (status.get("authMethod"), status.get("apiKeySource")) != \
            ("api_key", "ANTHROPIC_API_KEY"):
        raise SetupError("ANTHROPIC_API_KEY is set, but claude inside the sandbox signs in another way")


def run_arm(case, arm_name, attempt, args, out, run):
    """Run one arm and write its record. Every failure lands in meta.json, never in an exception."""
    record = out / f"{case['id']}.{attempt}.{arm_name}"
    record.mkdir(mode=0o700)
    meta = {"case": case["id"], "arm": arm_name, "attempt": attempt, "timed_out": False, "plugin_dir": None,
            "plugin_digest": None, "exit_code": None}
    try:
        with tempfile.TemporaryDirectory(prefix="evals-") as temp, sandbox.Proxy() as proxy:
            arm = Arm(temp, run["binary"], proxy, run["confined"])
            needed = args.timeout + CHECK_TIMEOUT
            if not covers(run["oauth"], needed):
                meta["launch_error"] = "auth"
                return meta
            if run["oauth"]:
                write_credentials(arm.config, run["oauth"])
            plugin_dir = None
            if arm_name == "candidate":
                plugin_dir = stage_plugin(run["snapshots"][case["id"]], arm.temp)
                meta["plugin_dir"], meta["plugin_digest"] = str(plugin_dir), digest(plugin_dir)
            fixture = before = None
            if FIXTURE in case["prompt"]:
                fixture, before = arm.fixture / "example-app-wt" / "runs", None
                before = make_fixture(fixture)
            meta["base_commit"] = (review_tree(case, arm.workspace) if "review" in case["checks"]
                                   else export(case["base"], arm.workspace))
            keep_base(arm.workspace, arm.temp / "base.git")
            began = time.time()
            cmd = claude_command(case, arm_name, args, plugin_dir, fixture, run["binary"])
            try:
                proc = arm.run(cmd, plugin_dir, timeout=args.timeout)
                meta["exit_code"], stdout, stderr = proc.returncode, proc.stdout, proc.stderr
            except subprocess.TimeoutExpired as e:
                meta["timed_out"] = True
                stdout, stderr = e.stdout or b"", e.stderr or b""
            except (OSError, subprocess.SubprocessError):
                meta["launch_error"] = "launch"
                return meta
            meta["seconds"] = round(time.time() - began, 1)
            meta["proxy_refused"] = len(proxy.denied)
            # The bytes as the arm wrote them: the grader parses them, a partial last event included.
            (record / "stream.jsonl").write_bytes(stdout)
            (record / "stderr.txt").write_bytes(stderr)
            module = case["checks"].get("behaviour")
            found = inspect(arm.workspace, module, run["confined"], extra_write=[arm.fixture],
                            base=(arm.temp / "base.git", meta["base_commit"]))
            if "error" in found:
                meta["check_error"] = found["error"]
            else:
                meta["changed_files"] = found["changed_files"]
                (record / "diff.patch").write_text(found["diff"])
                if module:
                    meta["behaviour"] = found["behaviour"]
                    if before is not None and checks.fs_state(fixture) != before:
                        meta["behaviour"]["failed"] = sorted({*meta["behaviour"]["failed"], "fixture-untouched"})
    except Exception:  # noqa: BLE001 - a broken setup is an evaluator error for this arm, and the run goes on
        meta["launch_error"] = "setup"
    finally:
        (record / "meta.json").write_text(json.dumps(meta, indent=2) + "\n")
    return meta


def frozen_commit():
    if git("status", "--porcelain", "--", *FROZEN).strip():
        raise SetupError("cases, checks or grader have uncommitted changes: commit them first (freeze rule)")
    return git("log", "-1", "--format=%H", "--", "evals/cases", "evals/checks").decode().strip()


def grader_revision():
    return {"commit": git("log", "-1", "--format=%H", "--", *GRADER).decode().strip(),
            "dirty": bool(git("status", "--porcelain", "--", *GRADER).strip())}


def results_folder(path):
    """The results folder, owner-only: outside every git repository, or under this checkout's
    evals/runs/ where git confirms its ignore rule. Raw records hold the agent's transcript and
    diffs, so a folder a plain `git add` could stage is refused, also inside a worktree nested under
    evals/runs/, where the outer ignore rule does not apply. The nearest `.git` above the path must be
    the one git reports: git skips a `.git` it cannot read and names an outer checkout instead."""
    path = (path or RUNS / time.strftime("%Y%m%d-%H%M%S")).resolve()
    probe = next(p for p in (path, *path.parents) if p.is_dir())
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}  # ask about the path, not the caller's repo
    inside = "--out is inside a git repository: use a new folder under this checkout's evals/runs/, " \
             "or a folder outside every repository"
    marker = None
    for folder in (probe, *probe.parents):
        try:
            os.lstat(folder / ".git")
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError:
            raise SetupError(inside) from None  # a .git the runner cannot inspect
        marker = folder
        break
    if subprocess.run(["git", "rev-parse", "--git-dir"], cwd=probe, env=env, capture_output=True).returncode == 0:
        top = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=probe, env=env, capture_output=True, text=True)
        runs = RUNS.resolve()
        ignored = top.returncode == 0 and Path(top.stdout.strip()).resolve() == ROOT.resolve() == marker \
            and path.is_relative_to(runs) and path != runs \
            and subprocess.run(["git", "check-ignore", "-q", "--", str(path)], cwd=ROOT, env=env,
                               capture_output=True).returncode == 0
        if not ignored:
            raise SetupError(inside)
    elif marker is not None:
        raise SetupError(inside)  # a .git that git cannot use
    if path.exists():
        raise SetupError("--out already exists: give a new folder")
    path.mkdir(parents=True, mode=0o700)
    return path


def cmd_ab(args):
    cases = grade.load_cases()
    selected, coverage = select_cases(cases, args.case, args.changed, args.held_out)
    if not selected:
        raise SetupError("no case matches the selection")
    rows, surprises = grade.score_controls(cases)
    if surprises:
        raise SetupError("a grader control scored wrong: run python3 -m evals.grade --controls")
    abi = sandbox.abi()
    if abi < 4 and not args.no_sandbox:
        raise SetupError("Landlock (Linux 6.7 or later) is not available, so the agent could read and change "
                         "files outside its workspace. Pass --no-sandbox for a diagnostic run, which the grader "
                         "leaves out of the comparison scores.")
    confined = abi >= 4 and not args.no_sandbox
    patch = change_patch(args.change, args.change_range)
    binary = claude_binary()
    oauth = read_sign_in()
    if not covers(oauth, args.timeout + CHECK_TIMEOUT):
        raise SetupError("the Claude sign-in token expires before the first arm could finish: "
                         "start a short claude session to refresh it, then retry")
    cases_commit = frozen_commit()
    with tempfile.TemporaryDirectory(prefix="evals-snapshot-") as snap:
        # Stage every candidate before any model call: a case that cannot measure the change is left out.
        staged = {c["id"]: stage_candidate(c, patch, Path(snap) / c["id"]) for c in selected}
        unusable = {k: {"reason": v["unusable"], **({"files": v["files"]} if v.get("files") else {})}
                    for k, v in staged.items() if "unusable" in v}
        usable = [c for c in selected if c["id"] not in unusable]
        coverage["unusable_cases"] = sorted(unusable)
        coverage["partial"] = coverage["partial"] or bool(unusable)
        for case_id, why in sorted(unusable.items()):
            print(f"Not compared, {case_id}: {why['reason']}" + "".join(f"\n- {f}" for f in why.get("files", [])),
                  flush=True)
        if not usable:
            raise SetupError("no selected case can measure this change: see the lines above")
        preflight(binary, oauth, confined)
        plugin = {"change": {"source": "range" if args.change_range else "patch", "range": args.change_range,
                             "sha256": hashlib.sha256(patch).hexdigest()},
                  "cases": {c["id"]: {"digest": staged[c["id"]]["digest"]} for c in usable}, "unusable": unusable}
        old_umask = os.umask(0o077)
        try:
            out = results_folder(args.out)
            version = subprocess.run([str(binary), "--version"], capture_output=True, text=True).stdout.strip()
            plan = {"cases_commit": cases_commit, "grader": grader_revision(),
                    "head": git("rev-parse", "HEAD").decode().strip(),
                    "cases": [c["id"] for c in usable], "held_out": args.held_out, "attempts": args.attempts,
                    "coverage": coverage, "model": args.model, "max_budget_usd": args.max_budget_usd,
                    "timeout": args.timeout, "claude_version": version, "auth": auth_source(), "plugin": plugin,
                    "tools": TOOLS,
                    "run_rules": RUN_RULES, "diagnostic": not confined,
                    "sandbox": {"landlock_abi": abi, "model_hosts": list(sandbox.MODEL_HOSTS)} if confined else None}
            # The plan is written before any run, so the attempt count is fixed before results exist.
            (out / "plan.json").write_text(json.dumps(plan, indent=2) + "\n")
            for note in coverage_notes(coverage):
                print(note, flush=True)
            run = {"binary": binary, "oauth": oauth, "confined": confined,
                   "snapshots": {c["id"]: staged[c["id"]]["plugin"] for c in usable}}
            for case in usable:
                for attempt in range(1, args.attempts + 1):
                    for arm in grade.ARMS:
                        print(f"run {case['id']} attempt {attempt} {arm}", flush=True)
                        run_arm(case, arm, attempt, args, out, run)
            return grade.main([str(out)])
        finally:
            os.umask(old_umask)


# Checking the cases themselves: no model calls

@contextlib.contextmanager
def held_interrupts():
    """Yield a list that is empty until an interrupt arrives. A second interrupt ends the command at once.

    The first one raises nothing: a KeyboardInterrupt inside ThreadPoolExecutor.submit can leave a lock of the pool
    locked for ever. The second one kills the group of each running check, but a git command, or a program in a group of
    its own, can outlive this one. Only the main thread gets interrupts, so in another thread nothing changes."""
    held = []

    def hold(number, frame):
        if held:
            signal.signal(signal.SIGINT, signal.SIG_IGN)
            with contextlib.suppress(OSError):  # sh replaces this process, so no thread writes to the folder it removes
                if CHECKS_LOCK.acquire(timeout=1):  # and never release it, so no check starts or is reaped any more
                    for proc in CHECKS:
                        os.killpg(proc.pid, signal.SIGKILL)
                os.execvp("sh", ["sh", "-c", 'for d in "$1"/*/*; do rm -rf "$d" & done; wait; rm -rf "$1"; exit 130', "sh", folder])
            os._exit(130)
        held.append(number)
        with contextlib.suppress(OSError):
            os.write(2, b"evals: interrupted; waiting for the running checks to end. Press Ctrl-C again to stop now\n")

    if threading.current_thread() is not threading.main_thread():
        yield held
        return
    with tempfile.TemporaryDirectory(prefix="evals-", ignore_cleanup_errors=True) as folder:  # it holds all the others
        before, default, tempfile.tempdir = signal.signal(signal.SIGINT, hold), tempfile.tempdir, folder
        try:
            yield held
        finally:
            tempfile.tempdir = default
            signal.signal(signal.SIGINT, before)


def fires_trees(case):
    """The trees that prove a fires case: (label, edit, whether the check must fail it, or "judge")."""
    module = importlib.import_module(f"evals.checks.{case['checks']['behaviour']}")
    trees = [("the base tree", None, True), ("the merged tree", None, False)]
    trees += [(f"counterexample {n}", edit, True) for n, edit in module.COUNTEREXAMPLES.items()]
    trees += [(f"equivalent {n}", edit, False) for n, edit in module.EQUIVALENTS.items()]
    trees += [(f"claim counterexample {n}", edit, "judge")
              for n, edit in getattr(module, "CLAIM_COUNTEREXAMPLES", {}).items()]
    return trees


def build_trees(case, folder):
    """Build the base and the merged tree of a case once. Each check gets a copy: a copy takes far less time."""
    for name in ("base", "merged"):
        (Path(folder) / name).mkdir(parents=True)
    export(case["base"], Path(folder) / "base")
    merged_tree(case, Path(folder) / "merged")


def check_tree(case, folder, tree):
    """(problem or None, failed requirements) of one tree of a fires case."""
    label, edit, should_fail = tree
    with tempfile.TemporaryDirectory(prefix="evals-check-") as temp:
        built = Path(folder) / ("base" if label == "the base tree" else "merged")
        shutil.copytree(built, temp, symlinks=True, dirs_exist_ok=True)
        wrote = edit(Path(temp), lambda sha, path: show(sha, path)) if edit else None
        found = inspect(temp, case["checks"]["behaviour"], sandbox.abi() >= 4)
    if "error" in found:
        return f"{label}: {found['error']}", None
    failed = found["behaviour"]["failed"]
    if should_fail == "judge":
        evidence = [c.get("evidence", "") for c in found["behaviour"].get("judge", [])]
        if not (isinstance(wrote, str) and wrote and any(wrote in e for e in evidence)):
            return f"{label} reaches no judge claim with the text it wrote", failed
        return None, failed
    if bool(failed) != should_fail:
        return f"{label} {'passes' if not failed else 'fails ' + ', '.join(failed)}", failed
    return None, failed


def check_cases(cases, interrupts=()):
    """Yield (case, problems, failures) for each case, in order. `failures` maps each tree of a fires case to the
    requirements it fails. The check of a fires case must fail the base tree and every counterexample, and pass the
    merged tree and every equivalent. Each claim counterexample must leave a judge claim whose evidence holds the
    text the edit wrote.

    Only this thread starts and collects work, so no thread of the pool waits for another one. The pool ends before
    the folder goes, so no built tree is deleted while a check reads it. After an interrupt no more work starts, and
    the checks that run end by themselves."""
    def work(function, *args):
        if interrupts:
            raise KeyboardInterrupt
        return function(*args)

    with tempfile.TemporaryDirectory(prefix="evals-trees-") as source:
        # Half of the processors, so the machine stays usable.
        pool = concurrent.futures.ThreadPoolExecutor(max_workers=max(2, (os.cpu_count() or 2) // 2))
        try:
            first = [pool.submit(work, build_trees, c, Path(source) / c["id"]) if "behaviour" in c["checks"]
                     else pool.submit(work, check_review if "review" in c["checks"] else check_quiet, c) for c in cases]
            checks = {}
            for case, built in zip(cases, first):
                if "behaviour" in case["checks"]:
                    built.result()
                    checks[case["id"]] = [(tree[0], pool.submit(work, check_tree, case, Path(source) / case["id"], tree))
                                          for tree in fires_trees(case)]
            for case, quiet in zip(cases, first):
                if "behaviour" not in case["checks"]:
                    yield case, quiet.result(), {}
                    continue
                results = {label: future.result() for label, future in checks[case["id"]]}
                shutil.rmtree(Path(source) / case["id"])
                yield case, [p for p, _ in results.values() if p], {label: f for label, (_, f) in results.items()}
        finally:
            pool.shutdown(cancel_futures=True)


def derive_answer(case):
    """The answer a stays-quiet question has at the base commit, read from the tree."""
    kind = case["checks"]["answer"].get("derive")
    if kind == "brief-roles":
        names = git("ls-tree", "--name-only", case["base"], "plugins/byte-stack/skills/bmode/references/briefs/").decode()
        roles = [Path(n).stem for n in names.split() if n.endswith(".md") and not n.endswith("shared-rules.md")]
        return sorted(roles + [Path(n).name for n in names.split() if n.endswith("/check-report.py")])
    if kind == "user-only-skills":
        found = subprocess.run(["git", "grep", "-l", "^disable-model-invocation: true", case["base"], "--",
                                "plugins/byte-stack/skills/*/SKILL.md"], cwd=ROOT, capture_output=True, text=True)
        return sorted(line.split("/")[-2] for line in found.stdout.split())
    return None


def check_quiet(case):
    problems = []
    answer = case["checks"]["answer"]
    derived = derive_answer(case)
    if derived is not None and sorted(answer["items"]) != derived:
        problems.append("the expected answer differs from the base tree")
    for item in answer["items"]:
        if answer.get("choices"):
            continue
        found = subprocess.run(["git", "grep", "-q", "-F", item, case["base"]], cwd=ROOT).returncode == 0
        if not found and item not in git("ls-tree", "-r", "--name-only", case["base"]).decode():
            problems.append("an expected answer is not in the base tree")
    return problems


def check_review(case):
    """The checkout builds, and the recorded defects are what the patch plants: no line of it lies
    outside a defect, and no defect is without one."""
    with tempfile.TemporaryDirectory(prefix="evals-check-") as temp:
        try:
            review_tree(case, temp)
        except (SetupError, OSError):
            return ["the reviewed change cannot be built"]
    defects = case["checks"]["review"]["defects"]
    if not defects:
        return []
    planted, path = [], None
    for line in (HERE / "fixtures" / f"{case['id']}.patch").read_text().splitlines():
        hunk = re.match(r"@@ -\S+ \+(\d+)(?:,(\d+))? @@", line)
        if line.startswith("+++ b/"):
            path = line[6:]
        elif hunk:
            first = int(hunk.group(1))
            planted.append((path, first, first + max(int(hunk.group(2) or 1), 1) - 1))

    def holds(defect, plant):
        return defect["path"] == plant[0] and defect["lines"][0] <= plant[1] and plant[2] <= defect["lines"][1]
    problems = []
    if not all(any(holds(d, p) for d in defects) for p in planted):
        problems.append("the patch plants a line that no defect lists")
    if not all(any(holds(d, p) for p in planted) for d in defects):
        problems.append("a defect lists lines that the patch does not plant")
    return problems


def cmd_check_cases(args):
    """Validate each case against its PR, offline. Never runs a merged PR's own test modules."""
    bad = 0
    with held_interrupts() as interrupts:
        try:
            cases = grade.load_cases()
            chosen = select_cases(cases, args.case)[0] + select_cases(cases, args.case, held_out=True)[0]
            chosen.sort(key=lambda c: c["id"])
            with contextlib.closing(check_cases(chosen, interrupts)) as checked:
                for case, problems, _ in checked:
                    if interrupts:  # the same Ctrl-C can have ended a git command, so this result doesn't count
                        break
                    bad += bool(problems)
                    print(f"{'FAIL' if problems else 'PASS'} {case['id']}" + "".join(f"\n  - {p}" for p in problems),
                          flush=True)
        except BaseException:
            if not interrupts:
                raise
    return 130 if interrupts else 1 if bad else 0


# Command line: errors are fixed text that names the option, never the value given

class Parser(argparse.ArgumentParser):
    def error(self, message):
        # Name only an option this parser declares, matched where argparse puts it: never text from argv.
        declared = [o for a in self._actions for o in a.option_strings if o.startswith("--")]
        option = next((o for o in declared if message.startswith(f"argument {o}:")), None)
        text = f"invalid value for {option}" if option else "unknown or missing arguments"
        self.exit(2, f"evals: {text}; run with --help for usage\n")


def positive(kind):
    def parse(text):
        value = kind(text)
        if not value > 0 or value != value:
            raise ValueError
        return value
    parse.__name__ = kind.__name__
    return parse


def main(argv=None):
    parser = Parser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True, parser_class=Parser)
    check = sub.add_parser("check-cases", help="validate cases against their PRs (no model calls)")
    check.add_argument("--case", action="append", default=[], help="case id; repeatable")
    ab = sub.add_parser("ab", help="run both arms on the selected cases (model calls)")
    ab.add_argument("--model", required=True, help="exact model id, pinned for both arms")
    ab.add_argument("--attempts", type=positive(int), required=True, help="attempts per case, fixed before results")
    ab.add_argument("--max-budget-usd", type=positive(float), required=True, help="spend cap per claude run")
    ab.add_argument("--timeout", type=positive(int), default=1200, help="seconds per claude run (default 1200)")
    ab.add_argument("--case", action="append", default=[], help="case id; repeatable")
    ab.add_argument("--changed", nargs="*", default=[], help="changed paths; selects the cases they reach")
    ab.add_argument("--held-out", action="store_true", help="run only the held-out cases")
    change = ab.add_mutually_exclusive_group(required=True)
    change.add_argument("--change", type=Path, help="the change to measure: a git patch of files under plugins/byte-stack/")
    change.add_argument("--change-range", help="the change to measure: the commits A..B in this checkout")
    ab.add_argument("--out", type=Path, help="results folder (default evals/runs/<time>)")
    ab.add_argument("--no-sandbox", action="store_true", help="diagnostic run without Landlock: graded, but not a comparison")
    args = parser.parse_args(argv)
    checks.drop_git_env()
    try:
        return cmd_ab(args) if args.command == "ab" else cmd_check_cases(args)
    except SetupError as e:
        print(f"evals: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
