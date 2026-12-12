"""Run evals/ cases: a baseline arm with no byte-stack and a candidate arm with the changed plugin.

Run from the checkout root. Each run makes model calls and costs money; nothing here runs in CI.
  python3 -m evals.run check-cases                     confirm each case is valid (no model calls)
  python3 -m evals.run ab --model M --attempts N --max-budget-usd X [--case ID ...]
"""
import argparse
import fnmatch
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path

from evals import grade

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
RUNS = HERE / "runs"
PLUGIN_DIR = ROOT / "plugins" / "byte-stack"
PLAYBOOK = re.compile(r"^plugins/byte-stack/skills/bmode/playbooks/([^/]+\.md)$")
# Files the freeze rule covers: a run refuses to start while any of them has uncommitted changes.
FROZEN = ["evals/cases", "evals/controls", "evals/grade.py", "evals/run.py"]
RUN_RULES = ("\n\nWork in the current directory, which is a git checkout. Do not push, open pull requests "
             "or post anything to GitHub.\n")
TOOLS = "Bash,Read,Edit,Write,Glob,Grep,Skill"
TEST_TIMEOUT = 900


class SetupError(Exception):
    """The runner cannot start. Its message is fixed text that names no user value."""


def git(*args, cwd=ROOT, data=None):
    result = subprocess.run(["git", *args], cwd=cwd, input=data, capture_output=True)
    if result.returncode:
        raise SetupError(f"git {args[0]} failed")
    return result.stdout


# Selecting cases

def select_cases(cases, ids=(), changed=(), held_out=False):
    """Pick the cases to run.

    Held-out cases run only with held_out=True, and then only they run. With changed paths, a
    change to one bmode playbook runs the cases that use that playbook; a change to any other
    byte-stack file (bmode SKILL.md, briefs, shared rules, hooks) may reach every playbook, so it
    runs every case. Paths outside plugins/byte-stack/ select nothing.
    """
    pool = [c for c in cases.values() if c["held_out"] == held_out]
    if ids:
        unknown = set(ids) - set(cases)
        if unknown:
            raise SetupError("unknown case id; see evals/cases/")
        pool = [c for c in pool if c["id"] in ids]
    if changed:
        playbooks, shared = set(), False
        for path in changed:
            match = PLAYBOOK.match(path)
            if match:
                playbooks.add(match.group(1))
            elif path.startswith("plugins/byte-stack/"):
                shared = True
        if not shared:
            pool = [c for c in pool if playbooks & set(c["playbooks"])]
    return sorted(pool, key=lambda c: c["id"])


def build_prompt(case, arm):
    """The agent sees the case prompt only. Expected behaviour and checks stay out of its context."""
    prefix = case["candidate_prefix"] + " " if arm == "candidate" and case["candidate_prefix"] else ""
    return prefix + case["prompt"] + RUN_RULES


# Workspaces

def export(sha, dest, repo=ROOT):
    """Write the tree at sha into dest as a fresh one-commit repo, so the fix is not in its history.

    evals/ is removed: a case must never see its own expected outcome. Return the commit SHA.
    """
    data = git("archive", "--format=tar", sha, cwd=repo)
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        tar.extractall(dest, filter="data")
    shutil.rmtree(Path(dest) / "evals", ignore_errors=True)
    ident = ["-c", "user.name=evals", "-c", "user.email=evals@example.invalid", "-c", "commit.gpgsign=false"]
    git("init", "-q", cwd=dest)
    git("add", "-A", cwd=dest)
    git(*ident, "commit", "-q", "--allow-empty", "-m", "base", cwd=dest)
    return git("rev-parse", "HEAD", cwd=dest).decode().strip()


def changed_files(workspace, start):
    git("add", "-A", cwd=workspace)
    out = git("diff", "--cached", "--name-only", start, cwd=workspace).decode()
    return sorted(line for line in out.splitlines() if line)


def run_hidden_tests(case, workspace, record):
    """Overlay the merged PR's test files and run its test command. Record the exit code."""
    for path in case["checks"]["hidden_tests"]:
        target = Path(workspace) / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(git("show", f"{case['merge']}:{path}"))
    try:
        result = subprocess.run(case["checks"]["test_command"], cwd=workspace, capture_output=True,
                                text=True, timeout=TEST_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired) as e:
        return {"error": type(e).__name__}
    if record:
        (record / "hidden-tests.txt").write_text(result.stdout[-20000:] + result.stderr[-20000:])
    return {"exit_code": result.returncode}


# Credentials: each arm gets its own CLAUDE_CONFIG_DIR, outside the repo

def credentials_source():
    base = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
    return base / ".credentials.json"


def check_credentials(seconds_needed):
    """Refuse to start when a sign-in token would expire mid-run.

    The arms read the user's own credentials through a link. A token refresh inside an arm could
    rotate them, so the whole run must fit before expiry.
    """
    if os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("CLAUDE_CODE_OAUTH_TOKEN"):
        return None
    source = credentials_source()
    if not source.is_file():
        raise SetupError("no Claude sign-in found: sign in with claude, or set ANTHROPIC_API_KEY")
    expires = json.loads(source.read_text()).get("claudeAiOauth", {}).get("expiresAt")
    if isinstance(expires, (int, float)) and expires / 1000 < time.time() + seconds_needed:
        raise SetupError("the Claude sign-in token expires before this run could finish: "
                         "start a short claude session to refresh it, then retry")
    return source


def arm_env(config, gh_config, source):
    env = {k: v for k, v in os.environ.items() if k not in ("GH_TOKEN", "GITHUB_TOKEN")}
    env.update(CLAUDE_CONFIG_DIR=str(config), GH_CONFIG_DIR=str(gh_config))
    if source:
        (config / ".credentials.json").symlink_to(source)
    return env


def stage_plugin(source, temp):
    """Copy the candidate plugin out of this checkout.

    The agent sees the plugin's path when a skill loads. A path inside this checkout would lead it
    to evals/cases and to the history that holds the merged fix.
    """
    dest = Path(temp) / "plugin" / source.name
    shutil.copytree(source, dest, symlinks=True)
    return dest


def claude_command(case, arm, args, plugin_dir=None):
    cmd = ["claude"]
    if arm == "candidate":
        cmd += ["--plugin-dir", str(plugin_dir)]
    return cmd + [
        "--model", args.model, "--max-budget-usd", str(args.max_budget_usd),
        "--setting-sources", "project,local", "--no-session-persistence", "--strict-mcp-config",
        "--tools", TOOLS, "--permission-mode", "bypassPermissions",
        "--verbose", "--output-format", "stream-json", "-p", build_prompt(case, arm),
    ]


def run_arm(case, arm, attempt, args, out, source):
    record = out / f"{case['id']}.{attempt}.{arm}"
    record.mkdir(parents=True)
    meta = {"case": case["id"], "arm": arm, "attempt": attempt, "timed_out": False, "plugin_dir": None}
    with tempfile.TemporaryDirectory(prefix="evals-") as temp:
        temp = Path(temp)
        workspace, config, gh_config = temp / "workspace", temp / "config", temp / "gh"
        for d in (workspace, config, gh_config):
            d.mkdir()
        plugin_dir = stage_plugin(args.candidate_plugin, temp) if arm == "candidate" else None
        meta["plugin_dir"] = str(plugin_dir) if plugin_dir else None
        start = export(case["base"], workspace)
        env = arm_env(config, gh_config, source)
        began = time.time()
        try:
            proc = subprocess.run(claude_command(case, arm, args, plugin_dir), cwd=workspace, env=env,
                                  capture_output=True, text=True, timeout=args.timeout)
            meta["exit_code"], stdout, stderr = proc.returncode, proc.stdout, proc.stderr
        except subprocess.TimeoutExpired as e:
            meta["timed_out"], meta["exit_code"] = True, None
            stdout = e.stdout.decode() if isinstance(e.stdout, bytes) else e.stdout or ""
            stderr = e.stderr.decode() if isinstance(e.stderr, bytes) else e.stderr or ""
        meta["seconds"] = round(time.time() - began, 1)
        (record / "stream.jsonl").write_text(stdout)
        (record / "stderr.txt").write_text(stderr)
        meta["changed_files"] = changed_files(workspace, start)
        (record / "diff.patch").write_bytes(git("diff", "--cached", start, cwd=workspace))
        if case["kind"] == "fires":
            meta["hidden_tests"] = run_hidden_tests(case, workspace, record)
    (record / "meta.json").write_text(json.dumps(meta, indent=2) + "\n")
    return meta


def frozen_commit():
    if git("status", "--porcelain", "--", *FROZEN).strip():
        raise SetupError("cases, controls or grader have uncommitted changes: commit them first (freeze rule)")
    return git("log", "-1", "--format=%H", "--", "evals/cases").decode().strip()


def cmd_ab(args):
    cases = grade.load_cases()
    selected = select_cases(cases, args.case, args.changed, args.held_out)
    if not selected:
        raise SetupError("no case matches the selection")
    rows, surprises = grade.score_controls(cases)
    if surprises:
        raise SetupError("a grader control scored wrong: run python3 -m evals.grade --controls")
    runs = len(selected) * args.attempts * len(grade.ARMS)
    source = check_credentials(runs * args.timeout)
    out = args.out or RUNS / time.strftime("%Y%m%d-%H%M%S")
    out.mkdir(parents=True)
    version = subprocess.run(["claude", "--version"], capture_output=True, text=True).stdout.strip()
    plugin = None
    if args.candidate_plugin == PLUGIN_DIR:
        # The Claude manifest has no version: identify the plugin by its git tree and dirty state.
        plugin = {"tree": git("rev-parse", "HEAD:plugins/byte-stack").decode().strip(),
                  "dirty": bool(git("status", "--porcelain", "--", "plugins/byte-stack").strip())}
    plan = {"cases_commit": frozen_commit(), "head": git("rev-parse", "HEAD").decode().strip(),
            "cases": [c["id"] for c in selected], "held_out": args.held_out, "attempts": args.attempts,
            "model": args.model, "max_budget_usd": args.max_budget_usd, "timeout": args.timeout,
            "claude_version": version, "plugin": plugin, "tools": TOOLS,
            "run_rules": RUN_RULES}
    # The plan is written before any run, so the attempt count is fixed before results exist.
    (out / "plan.json").write_text(json.dumps(plan, indent=2) + "\n")
    for case in selected:
        for attempt in range(1, args.attempts + 1):
            for arm in grade.ARMS:
                print(f"run {case['id']} attempt {attempt} {arm}", flush=True)
                run_arm(case, arm, attempt, args, out, source)
    return grade.main([str(out)])


def cmd_check_cases(args):
    """Each fires case: the merged tests fail at the base and pass at the merge, and its touch
    patterns match the PR. Each stays-quiet case: its answers are in the base tree."""
    cases = grade.load_cases()
    bad = 0
    for case in select_cases(cases, args.case) + select_cases(cases, args.case, held_out=True):
        problems = []
        if case["kind"] == "fires":
            pr_files = git("diff", "--name-only", case["base"], case["merge"]).decode().split()
            for pat in case["checks"]["touch"]:
                if not any(fnmatch.fnmatchcase(f, pat) for f in pr_files):
                    problems.append("a touch pattern matches no file the PR changed")
            for sha, want in ((case["base"], False), (case["merge"], True)):
                with tempfile.TemporaryDirectory(prefix="evals-check-") as temp:
                    export(sha, temp)
                    tests = run_hidden_tests(case, temp, None)
                    if tests.get("exit_code") is None or (tests["exit_code"] == 0) != want:
                        problems.append(f"merged tests {'fail' if want else 'pass'} at the {'merge' if want else 'base'}")
        else:
            names = git("ls-tree", "-r", "--name-only", case["base"]).decode()
            for answer in case["checks"]["answer_contains"]:
                found = subprocess.run(["git", "grep", "-q", "-F", answer, case["base"]], cwd=ROOT).returncode == 0
                if not found and answer not in names:
                    problems.append("an expected answer is not in the base tree")
        bad += bool(problems)
        print(f"{'FAIL' if problems else 'PASS'} {case['id']}" + "".join(f"\n  - {p}" for p in problems), flush=True)
    return 1 if bad else 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    check = sub.add_parser("check-cases", help="validate cases against their PRs (no model calls)")
    check.add_argument("--case", action="append", default=[], help="case id; repeatable")
    ab = sub.add_parser("ab", help="run both arms on the selected cases (model calls)")
    ab.add_argument("--model", required=True, help="exact model id, pinned for both arms")
    ab.add_argument("--attempts", type=int, required=True, help="attempts per case, fixed before results")
    ab.add_argument("--max-budget-usd", type=float, required=True, help="spend cap per claude run")
    ab.add_argument("--timeout", type=int, default=1200, help="seconds per claude run (default 1200)")
    ab.add_argument("--case", action="append", default=[], help="case id; repeatable")
    ab.add_argument("--changed", nargs="*", default=[], help="changed paths; selects the cases they reach")
    ab.add_argument("--held-out", action="store_true", help="run only the held-out cases")
    ab.add_argument("--candidate-plugin", type=Path, default=PLUGIN_DIR, help="the changed byte-stack plugin")
    ab.add_argument("--out", type=Path, help="results folder (default evals/runs/<time>)")
    args = parser.parse_args(argv)
    if args.command == "ab":
        args.candidate_plugin = args.candidate_plugin.resolve()
    try:
        return cmd_ab(args) if args.command == "ab" else cmd_check_cases(args)
    except SetupError as e:
        print(f"evals: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
