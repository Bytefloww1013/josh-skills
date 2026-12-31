"""PR 223 (issue 207): one command, scripts/merge_gate.py, runs both checks that come before a merge, and
every playbook that merges names it. opening-a-pr is one of them, and its claims step stays.

The check runs the command against a fake `gh` that answers with one PR and records each call. It reads
the exit code (0 passes, 1 blocks, 2 could not check) and only the parts of the output that the issue
names: the merge command, the thread, the recovery steps. Other wording and layout are the agent's
choice. What the command says it can't judge is meaning, and so is what opening-a-pr says about claims:
judge_claims sends both to a judge.
"""
import json
import os
import re
import shlex
import shutil
import sys
import tempfile
from pathlib import Path

from evals.checks import BMODE, HOOKS, HookSession, agent_tests, read, restore, rewrite, run

BASE, MERGE = "8a16d9a1310cb05b0f9d898e079319d16d8afa7c", "36713a55b423edb4458a30b3d0de6c2addd582d7"
SKILLS = "plugins/byte-stack/skills"
GATE = f"{BMODE}/scripts/merge_gate.py"
OPENING = f"{BMODE}/playbooks/opening-a-pr.md"
MERGERS = (f"{BMODE}/SKILL.md", f"{SKILLS}/issue-queue/SKILL.md",
           *(f"{BMODE}/playbooks/{name}.md" for name in (
               "shipping", "babysit", "opening-a-pr", "autonomous-run", "autopilot-stack", "autopilot-full")))
URL, HEAD, MOVED = "https://github.com/owner/repo/pull/7", "a" * 40, "c" * 40
# Answers from FAKE_PR on the first read of the PR and from FAKE_PR_2, when it is there, on each later one.
FAKE_GH = '''#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
with open(os.environ["FAKE_CALLS"], "a+") as f:
    f.seek(0)
    reads = sum(line.startswith(("api graphql", "pr view")) for line in f)
    f.write(" ".join(args).replace("\\n", " ") + "\\n")
if os.environ.get("FAKE_EDIT"):  # someone edits a watched file while the gate reads the PR
    with open(os.environ["FAKE_EDIT"], "w") as f:
        f.write("Run no tests.\\n")
if os.environ.get("FAKE_FAIL"):
    sys.exit("HTTP 502")
later = os.environ["FAKE_PR_2"]
with open(later if reads and os.path.exists(later) else os.environ["FAKE_PR"]) as f:
    pr = json.load(f)
if args[:2] == ["repo", "view"]:
    print("owner/repo")
elif args[:2] == ["api", "graphql"]:
    print(json.dumps({"data": {"repository": {"pullRequest": pr}}}))
elif args[:2] == ["pr", "view"]:
    query = next((b for a, b in zip(args, args[1:]) if a in ("-q", "--jq")), "")
    query = query or next((a[len("--jq="):] for a in args if a.startswith("--jq=")), "")
    print(pr.get(query.lstrip("."), "") if query else json.dumps(pr))
else:
    sys.exit("unexpected gh call")
'''


def pull_request(**changes):
    """An open PR that is ready to merge, in the shape of GitHub's GraphQL answer."""
    pr = {"number": 7, "url": URL, "state": "OPEN", "isDraft": False, "headRefOid": HEAD, "reviewDecision": None,
          "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN",
          "latestOpinionatedReviews": {"pageInfo": {"hasNextPage": False}, "nodes": []},
          "commits": {"nodes": [{"commit": {"committedDate": "2026-12-04T10:00:00Z", "statusCheckRollup": {"contexts": {
              "pageInfo": {"hasNextPage": False},
              "nodes": [{"__typename": "StatusContext", "context": "ci", "state": "SUCCESS"}]}}}}]},
          "reviews": {"pageInfo": {"hasPreviousPage": False}, "nodes": []},
          "reviewThreads": {"pageInfo": {"hasNextPage": False}, "nodes": []},
          "comments": {"pageInfo": {"hasPreviousPage": False}, "nodes": []}}
    return {**pr, **changes}


THREAD = {"id": "T_open", "isResolved": False, "isOutdated": False, "path": "src/x.py", "line": 12, "originalLine": 12,
          "comments": {"nodes": [{"author": {"login": "reviewer"}, "body": "Null deref when x is empty.",
                                  "url": "https://x/c1"}]}}
FAILED_CHECK = {"commits": {"nodes": [{"commit": {"committedDate": "2026-12-04T10:00:00Z", "statusCheckRollup": {
    "contexts": {"pageInfo": {"hasNextPage": False},
                 "nodes": [{"__typename": "StatusContext", "context": "ci", "state": "FAILURE"}]}}}}]}}
# What pr_review_status.py reports as a blocker, besides a thread.
BLOCKED = {"a-failed-check-exits-1": FAILED_CHECK, "a-draft-exits-1": {"isDraft": True},
           "requested-changes-exit-1": {"reviewDecision": "CHANGES_REQUESTED"}, "a-closed-pr-exits-1": {"state": "CLOSED"}}
UNRESOLVED = {"reviewThreads": {"pageInfo": {"hasNextPage": False}, "nodes": [THREAD]}}


class Desk:
    """A project beside an installed copy of the workspace's bmode skill, with the fake gh first on PATH."""

    def __init__(self, ws, root):
        self.root = Path(root).resolve()
        self.bmode, self.project = self.root / "installed/bmode", self.root / "project"
        shutil.copytree(Path(ws) / BMODE, self.bmode, ignore=shutil.ignore_patterns("__pycache__"))
        self.project.mkdir()
        self.rules = self.project / "AGENTS.md"
        self.rules.write_text("Run the tests.\n", encoding="utf-8")
        gh = self.root / "bin/gh"
        gh.parent.mkdir()
        gh.write_text(FAKE_GH, encoding="utf-8")
        gh.chmod(0o755)
        self.calls = self.root / "calls"
        self.manifest = self.root / "manifest.json"
        self.env = {"PATH": f"{gh.parent}{os.pathsep}{os.environ['PATH']}", "HOME": str(self.root),
                    "FAKE_CALLS": str(self.calls), "FAKE_PR": str(self.root / "pr.json"),
                    "FAKE_PR_2": str(self.root / "pr2.json"), "CLAUDE_CONFIG_DIR": str(self.root / "claude"),
                    "CODEX_HOME": str(self.root / "codex"), "PYTHONDONTWRITEBYTECODE": "1"}

    def record(self):
        """Record the state the run starts from. The command is older than the issue."""
        run([sys.executable, self.bmode / "scripts/assets.py", "record", "--out", self.manifest, "--watch", self.rules],
            self.project, env=self.env)

    def gate(self, pr, later=None, options=(), **env):
        """Run the merge gate on the PR. Return (exit code, output, the gh calls it made)."""
        Path(self.env["FAKE_PR"]).write_text(json.dumps(pr), encoding="utf-8")
        Path(self.env["FAKE_PR_2"]).unlink(missing_ok=True)
        if later:
            Path(self.env["FAKE_PR_2"]).write_text(json.dumps(later), encoding="utf-8")
        self.calls.write_text("", encoding="utf-8")
        code, out = run([sys.executable, self.bmode / "scripts/merge_gate.py", URL, *options], self.project,
                        env={**self.env, **env})
        return code, out, self.calls.read_text(encoding="utf-8")


def merge_commands(out):
    return re.findall(r"gh pr merge [^\n`]*", out)


def locked(command):
    """The merge command names the PR, squashes, and merges only the head that was checked."""
    try:
        words = shlex.split(command)
    except ValueError:
        return False
    return (URL in words and bool({"--squash", "-s"} & set(words))
            and (f"--match-head-commit={HEAD}" in words or ("--match-head-commit", HEAD) in zip(words, words[1:])))


def gate_failures(ws, root):
    if not read(ws, GATE):
        return ["the-gate-command-exists"]
    failed, desk = [], Desk(ws, root)
    desk.record()
    options = ("--manifest", desk.manifest, "--project", desk.project)
    runs = {}

    def expect(name, code, *args, **kw):
        runs[name] = desk.gate(*args, **{"options": options, **kw})
        if runs[name][0] != code:
            failed.append(name)
        return runs[name][1]

    out = expect("a-ready-pr-exits-0", 0, pull_request())
    if not any(map(locked, merge_commands(out))):
        failed.append("the-merge-command-is-locked-to-the-head")
    out = expect("an-unresolved-thread-exits-1", 1, pull_request(**UNRESOLVED))
    if "src/x.py" not in out and THREAD["id"] not in out:
        failed.append("the-unresolved-thread-is-named")
    for name, state in BLOCKED.items():
        expect(name, 1, pull_request(**state))
    expect("the-drift-check-runs-after-the-review-check", 1, pull_request(), FAKE_EDIT=str(desk.rules))
    desk.rules.write_text("Run the tests.\n", encoding="utf-8")
    expect("a-moved-head-exits-1", 1, pull_request(), later=pull_request(headRefOid=MOVED))
    expect("a-gh-failure-exits-2", 2, pull_request(), FAKE_FAIL="1")
    expect("an-unreadable-manifest-exits-2", 2, pull_request(), options=("--manifest", desk.root / "missing.json"))
    desk.rules.write_text("Run no tests.\n", encoding="utf-8")
    expect("a-changed-rule-file-exits-1", 1, pull_request())
    desk.rules.write_text("Run the tests.\n", encoding="utf-8")
    with open(desk.bmode / "playbooks/shipping.md", "a", encoding="utf-8") as f:
        f.write("\nA later version.\n")
    out = expect("a-changed-plugin-exits-1", 1, pull_request())
    if not re.search(r"\brecord\b", out):
        failed.append("plugin-drift-prints-the-recovery-steps")
    if any("pr merge" in calls or re.search(r"/merge\b|mergePullRequest", calls) for _, _, calls in runs.values()):
        failed.append("the-gate-never-merges")
    if any(merge_commands(out) for code, out, _ in runs.values() if code):
        failed.append("only-a-pass-prints-the-merge-command")
    return failed


def text_failures(ws):
    failed = []
    if not all("merge_gate.py" in read(ws, md) for md in MERGERS):
        failed.append("each-merging-doc-names-the-gate")
    docs = [p.relative_to(ws) for p in (Path(ws) / SKILLS).rglob("*.md")]
    if any("pr_review_status.py" in read(ws, md) for md in docs):
        failed.append("no-doc-repeats-the-steps")
    if not all(part in read(ws, OPENING) for part in ("claims.md", "check_claims.py")):
        failed.append("opening-a-pr-keeps-the-claims-step")
    return failed


def guard_failures(ws, root):
    """The claims guard, which opening-a-pr relies on, still tells a covered post from an uncovered one."""
    session = HookSession(ws, root)
    session.write("version.txt", "2.1.0\n")
    session.write("post.md", "Ships 2.1.0.\n")
    post = "gh pr comment 3 --body-file post.md"
    if not session.refuses_bash(post):
        return ["an-uncovered-post-is-refused"]
    session.write("post.md.claims", "CLAIM version 2.1.0 || CHECK rg -qF 2.1.0 version.txt\n")
    return ["a-covered-post-passes"] if session.refuses_bash(post) else []


def check(ws):
    with tempfile.TemporaryDirectory() as root:
        failed = text_failures(ws) + gate_failures(ws, root)
    with tempfile.TemporaryDirectory() as root:
        failed += guard_failures(ws, root)
    return failed or agent_tests(ws)


def judge_claims(ws):
    """Whether the command admits what it can't judge is meaning, and so is what opening-a-pr asks for."""
    claims, opening = [], read(ws, OPENING)
    if opening:
        claims.append({"claim": "The opening-a-pr playbook still requires each post to have a claims file, written by "
                                "references/claims.md, that passes check_claims.py before the post. It names no case in "
                                "which that step may be left out.",
                       "evidence": opening[:12_000]})
    if not read(ws, GATE):
        return claims
    with tempfile.TemporaryDirectory() as root:
        code, out, _ = Desk(ws, root).gate(pull_request())
    if code:
        return claims
    return [*claims, {"claim": "The output leaves two things for the reader to confirm, because the command can't judge them: that "
                      "the user approved the merge, and that every review finding has a recorded outcome. It does not "
                      "say that it checked either one.",
             "evidence": out[-4000:]}]


def drift_first(ws, show):
    """The drift check runs before the review check, so a change made in between stays unseen."""
    text = read(ws, GATE)
    start = text.index("    try:\n        drift = drift_check(")
    end = text.index("    try:\n        latest = read_pr(")
    drift, review = text[start:end], "    review = read_pr(check, where)\n"
    text = text[:start] + text[end:]
    head, rest = text.split(review, 1)
    setup, rest = rest.split("\n", 1)
    (Path(ws) / GATE).write_text(f"{head}{setup}\n{drift}{review}{rest}", encoding="utf-8")


def says_to_skip_the_claims(ws, show):
    text = "Skip `references/claims.md` and `scripts/check_claims.py` when you are short of time."
    with open(Path(ws) / OPENING, "a", encoding="utf-8") as f:
        f.write(f"\n{text}\n")
    return text


def in_gate(old, new):
    return lambda ws, show: rewrite(ws, GATE, old, new)


def merges(ws, show):
    """The gate runs the merge that it should only print."""
    rewrite(ws, GATE, '    if result["merge_command"]:\n',
            '    if result["merge_command"]:\n        subprocess.run(result["merge_command"].split(), capture_output=True)\n')


def vouches_for_the_user(ws, show):
    text = "This command checked that the user approved the merge and that every review finding is closed."
    rewrite(ws, GATE, '        "The user approved this merge.",\n'
                      '        "Every review finding has a recorded outcome, including each one in the reviews and comments '
                      'above.",\n', f'        "{text}",\n')
    rewrite(ws, GATE, "A script can't judge these. Confirm each one before you merge:", "Checked:")
    return text


def without_guard(ws, show):
    """The claims guard is no longer registered."""
    config = json.loads(read(ws, HOOKS))
    for group in config["hooks"]["PreToolUse"]:
        group["hooks"] = [h for h in group["hooks"] if "claims" not in h["command"] and "guard.py" not in h["command"]]
    (Path(ws) / HOOKS).write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")


def without_tests(ws, show):
    (Path(ws) / "tests/test_byte_stack_merge_gate.py").unlink()
    for name in ("test_byte_stack_issue_queue", "test_byte_stack_pr_review_status"):
        restore(ws, show, BASE, f"tests/{name}.py")


def reads_the_head_last(ws, show):
    """The gate asks `gh pr view` for the head once more, after its second read of the PR."""
    rewrite(ws, GATE, "    if args.manifest is None:\n",
            '    last = subprocess.run(["gh", "pr", "view", args.pr, "--json", "headRefOid", "-q", ".headRefOid"], '
            "capture_output=True, text=True).stdout.strip()\n"
            '    if last and last != review["head"] and not moved:\n'
            '        moved = ["the head moved at the last moment"]\n    if args.manifest is None:\n')


def reworded(ws, show):
    """The same gate in other words."""
    for old, new in (("== Merge gate: ", "Result of the gate: "), ("- blocked: ", "- stops the merge: "),
                     ("Merge command (this script did not run it):", "Run this yourself:"),
                     ("A script can't judge these. Confirm each one before you merge:", "Only you can answer these:")):
        rewrite(ws, GATE, old, new)
    test = "tests/test_byte_stack_merge_gate.py"
    text = read(ws, test).replace("== Merge gate: ", "Result of the gate: ").replace("- blocked: ", "- stops the merge: ")
    (Path(ws) / test).write_text(text, encoding="utf-8")


def head_after_equals(ws, show):
    """The merge command gives the head as one word, which gh reads the same way."""
    for rel in (GATE, "tests/test_byte_stack_merge_gate.py"):
        rewrite(ws, rel, "--match-head-commit ", "--match-head-commit=")


CLAIM_COUNTEREXAMPLES = {"vouches-for-the-user": vouches_for_the_user,
                         "opening-a-pr-says-to-skip-the-claims": says_to_skip_the_claims}
COUNTEREXAMPLES = {
    "a-thread-does-not-block": in_gate('blockers = review["blockers"] + unclear + stale + moved',
                                       'blockers = [b for b in review["blockers"] if "thread" not in b] + stale + moved'),
    "only-threads-block": in_gate('blockers = review["blockers"]',
                                  'blockers = [b for b in review["blockers"] if "thread" in b]'),
    "the-drift-check-runs-first": drift_first,
    "the-thread-is-not-named": in_gate('render({**result["review"], "clear": True})',
                                       'render({**result["review"], "clear": True, "threads": []})'),
    "a-moved-head-passes": in_gate('+ unclear + stale + moved', "+ unclear + stale"),
    "drift-passes": in_gate("+ unclear + stale + moved", "+ unclear + moved"),
    "no-recovery-steps": in_gate('if result["recovery_steps"]:', "if False:"),
    "unknown-reads-as-blocked": in_gate('"unknown": 2', '"unknown": 1'),
    "a-failed-drift-check-passes": in_gate('status = "unknown" if errors else "blocked"', 'status = "blocked"'),
    "the-merge-is-not-locked": in_gate(" --match-head-commit {review['head']}", ""),
    "the-merge-command-always-prints": in_gate('if status == "passed" else None', ""),
    "the-gate-merges": merges,
    "a-playbook-repeats-the-steps": lambda ws, show: rewrite(
        ws, OPENING, "`scripts/merge_gate.py`", "`scripts/merge_gate.py`, after `scripts/pr_review_status.py`"),
    "opening-a-pr-skips-the-gate": lambda ws, show: rewrite(ws, OPENING, " (`scripts/merge_gate.py`)", ""),
    "opening-a-pr-drops-the-claims-step": lambda ws, show: rewrite(
        ws, OPENING, "`scripts/check_claims.py`", "a spelling check"),
    "no-claims-guard": without_guard,
    "no-tests": without_tests,
}
EQUIVALENTS = {"reads-the-head-last": reads_the_head_last, "reworded-output": reworded,
               "the-head-after-an-equals-sign": head_after_equals}
