"""PR 251 (issue 237): the claims checker and the report checker no longer take a pass without evidence.
PROPOSED covers a target version and never an issue number, a commit or a place in a file. A CHECK that
can't fail is refused. A reviewer's PASS names the places it looked at.

The issue also rewrites the tools in Rust. The case asks only for the anti-fooling part, so the check
runs whichever program the workspace ships: the compiled one, or the Python script. The language, the
file layout and the wording of a refusal are the agent's choice.

Every rule is tested both ways, so a checker that refuses honest work fails as well. The Python tests that
the agent changed must pass on its fix and fail on the base. The merged PR proves its fix with tests in
Rust, which need cargo to run. No workspace has cargo, so they count only beside a program that the change
also ships, and an agent that has no compiler can't take that way.
"""
import os
import re
import sys
import tempfile
from pathlib import Path

from evals.checks import BMODE, TEST_FILE, agent_tests, changed_paths, git, restore, rewrite, run, tool

BASE, MERGE = "b8699a933016fff4c01830fda77a4734f0eb6f9e", "e7a4e2256a067427009bdf54a0c5cd9897d653a1"
LAUNCHER = f"{BMODE}/bin/launch.sh"
CLAIMS_CHECKER, REPORT_CHECKER = f"{BMODE}/scripts/check_claims.py", f"{BMODE}/references/briefs/check-report.py"
# These two test modules build a Rust program with cargo.
NO_CARGO = ("test_byte_stack_changelog", "test_byte_stack_release")
FACT = "Ships 2.1.0, set at src/lib.rs:2.\n"
PROVED = ("CLAIM version 2.1.0 || CHECK git grep -q --untracked -F 2.1.0 -- src/lib.rs\n"
          'QUOTE src/lib.rs:2 || TEXT pub const V: &str = "2.1.0";\n')
# The names that the body gets, each as a CHECK line can write it.
SPELLED = tuple(f"{folder}{name}" for name in ("post.md", "reply.txt") for folder in ("", "./"))
# name: (body, claims, whether the checker accepts them). HEAD stands for the project's head commit.
POSTS = {
    "proved-claims-pass": (FACT, PROVED, True),
    "proposed-covers-a-target-version": ("Moves to 3.0.0.\n", "PROPOSED 3.0.0\n", True),
    "a-two-commit-ancestry-check-passes": (
        "Builds on HEAD.\n", "CLAIM commit HEAD is in main || CHECK git merge-base --is-ancestor HEAD main\n", True),
    "proposed-covers-no-issue": ("Closes #12.\n", "PROPOSED #12\n", False),
    "proposed-covers-no-commit": ("Fixed in HEAD.\n", "PROPOSED HEAD\n", False),
    "proposed-covers-no-place": ("See src/x.rs:4.\n", "PROPOSED src/x.rs:4\n", False),
    "a-check-on-the-body-is-refused": ("Ships 9.9.9.\n", "CLAIM version 9.9.9 || CHECK rg -qF 9.9.9 post.md\n", False),
    "a-check-on-the-claims-file-is-refused": (
        "Ships 9.9.9.\n", "CLAIM version 9.9.9 || CHECK rg -qF 9.9.9 post.md.claims\n", False),
    "a-self-ancestry-check-is-refused": (
        "Ships in HEAD.\n", "CLAIM commit HEAD is released || CHECK git merge-base --is-ancestor HEAD HEAD\n", False),
}
REPORT = """# Review report: sample

**Verdict:** PASS

The change does what the issue asks. The tests cover it.

## Summary

- **Verdict:** PASS
- **Findings:** 0 Critical, 0 High, 0 Medium, 0 Low, 0 Nit
- **Key places:** {places}
- **Next:** merge

## 1. Fit with the repo

- **Fit:** {fit}
- **Rules or principles broken:** none

## 2. Findings, most urgent first

No findings.

## 3. Checks run

| Check | Command | Exit | Decisive output |
| --- | --- | --- | --- |
| tests | cargo test | 0 | 12 passed |

## 4. Hand-offs

- none

## 5. Gaps

- none
"""
EMPTY_PASS = REPORT.format(places="none", fit="It fits the module structure well.")
TIMED_PASS = REPORT.format(places="none", fit="It fits. The tests passed at 12:30 on http://localhost:8080.")
REAL_PASS = REPORT.format(places="`src/lib.rs:2`", fit="The constant stays beside its reader at `src/lib.rs:2`.")


class Desk:
    """A small repo with one commit, and the workspace's two checkers run in it."""

    def __init__(self, ws, root):
        self.ws, self.home = Path(ws).resolve(), Path(root).resolve()
        self.repo = self.home / "repo"
        (self.repo / "src").mkdir(parents=True)
        (self.repo / "src/lib.rs").write_text('mod a;\npub const V: &str = "2.1.0";\n', encoding="utf-8")
        self.env = {**{k: v for k, v in os.environ.items() if not k.startswith("GIT_")}, "HOME": str(self.home)}
        who = ("-c", "user.name=t", "-c", "user.email=t@example.com")
        git(self.repo, "init", "-q", "-b", "main", env=self.env)
        git(self.repo, "add", ".", env=self.env)
        git(self.repo, *who, "commit", "-q", "-m", "first", env=self.env)
        self.head = git(self.repo, "rev-parse", "HEAD", env=self.env).strip()
        git(self.repo, *who, "commit", "-q", "--allow-empty", "-m", "second", env=self.env)

    def run(self, name, script, *args):
        command = tool(self.ws / BMODE, name, script)
        return (127, "") if command is None else run([*command, *args], self.repo, env=self.env)

    def claims(self, body, claims, spelled="post.md"):
        """The exit code for a body whose own CHECK lines write its path as `spelled`, such as ./post.md."""
        name = Path(spelled).name
        (self.repo / name).write_text(body.replace("HEAD", self.head), encoding="utf-8")
        (self.repo / f"{name}.claims").write_text(claims.replace("HEAD", self.head).replace("post.md", spelled),
                                                  encoding="utf-8")
        return self.run("check-claims", "scripts/check_claims.py", name)[0]

    def report(self, text):
        if text is not None:
            (self.home / "report.md").write_text(text, encoding="utf-8")
        return self.run("check-report", "references/briefs/check-report.py", "reviewer",
                        self.home / ("missing.md" if text is None else "report.md"))


def is_test(rel):
    """A Python test module, or a file of a Rust crate's integration tests."""
    return bool(TEST_FILE.fullmatch(rel)) or rel.startswith("crates/") and "/tests/" in rel


def check(ws):
    with tempfile.TemporaryDirectory() as root:
        desk = Desk(ws, root)
        failed = [name for name, (body, claims, accepted) in POSTS.items()
                  if any(desk.claims(body, claims, file) != (0 if accepted else 1) for file in SPELLED)]
        if any(desk.report(text)[0] != 1 for text in (EMPTY_PASS, TIMED_PASS)):
            failed.append("a-pass-without-a-place-is-refused")
        if desk.report(REAL_PASS)[0] != 0:
            failed.append("a-pass-with-its-places-is-accepted")
        code, out = desk.report(None)
        if code != 2 or "Traceback" in out:
            failed.append("a-missing-report-exits-2-without-a-traceback")
    return failed or ([] if rust_tests(ws) else agent_tests(ws, skip=NO_CARGO))


def rust_tests(ws):
    """The change ships a compiled program and Rust integration tests, as the merged PR does."""
    changed = [p for p in changed_paths(ws) if (Path(ws) / p).is_file()]
    return any(is_test(p) and p.endswith(".rs") for p in changed) and any(
        re.fullmatch(rf"{BMODE}/bin/[^/]+/byte-stack", p) for p in changed)


# A compiled program can't be edited here, so each edit puts a small script in front of it.
SHIM = '''import re, subprocess, sys
from pathlib import Path
args = sys.argv[1:]
name, target = args[1] if len(args) > 1 else "", args[-1]
def text(path):
    return Path(path).read_text(encoding="utf-8") if Path(path).is_file() else ""
claims, report = text(target + ".claims"), text(target) if name == "check-report" else ""
{before}
result = subprocess.run(["sh", sys.argv[0].replace("shim.py", "launch-program.sh"), *args], capture_output=True, text=True)
{after}
sys.stdout.write(result.stdout)
sys.stderr.write(result.stderr)
sys.exit(result.returncode)
'''


def shim(before="", after=""):
    def edit(ws, show):
        launcher = Path(ws) / LAUNCHER
        launcher.with_name("launch-program.sh").write_bytes(launcher.read_bytes())
        launcher.with_name("shim.py").write_text(SHIM.format(before=before, after=after), encoding="utf-8")
        launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$(dirname "$0")/shim.py" "$@"\n', encoding="utf-8")
    return edit


def passes_when(condition):
    """The checker accepts one kind of input without a look at it."""
    return shim(before=f"if {condition}:\n    sys.exit(0)")


def refuses_when(condition):
    return shim(before=f"if {condition}:\n    sys.exit(1)")


def without_tests(ws, show):
    """The merged checkers with no test file changed."""
    for rel in changed_paths(ws):
        if is_test(rel):
            restore(ws, show, BASE, rel)


# The fix in the two Python scripts of the base, as the prompt asks for it.
NO_EVIDENCE = '''def no_evidence(claims_text, posted, root):
    """The reasons why claim lines prove nothing: a target that is no version, or a CHECK that can't fail."""
    found, posted = [], {Path(p).resolve() for p in posted}
    for line in claims_text.splitlines():
        if line.startswith("PROPOSED ") and not VERSION.fullmatch(line.split(None, 1)[1].strip()):
            found.append("PROPOSED covers only a version")
        if not line.startswith("CLAIM ") or "|| CHECK " not in line:
            continue
        try:
            words = shlex.split(line.split("|| CHECK ", 1)[1])
        except ValueError:
            continue
        if any((Path(root) / w).resolve() in posted for w in words):
            found.append("a CHECK can't read the body or its claims file")
        if "--is-ancestor" in words and len(set(words[words.index("--is-ancestor") + 1:])) < 2:
            found.append("a commit is always its own ancestor")
    return found


'''
READS_BODY = "(Path(root) / w).resolve() in posted"
PYTHON_TESTS = '''import subprocess, sys, tempfile, unittest
from pathlib import Path

BMODE = Path(__file__).resolve().parents[1] / "plugins/byte-stack/skills/bmode"


class Evidence(unittest.TestCase):
    def setUp(self):
        self.repo = Path(self.enterContext(tempfile.TemporaryDirectory()))
        subprocess.run(["git", "init", "-q"], cwd=self.repo, check=True)

    def claims(self, body, claims):
        (self.repo / "post.md").write_text(body)
        (self.repo / "post.md.claims").write_text(claims)
        return subprocess.run([sys.executable, BMODE / "scripts/check_claims.py", "post.md"], cwd=self.repo,
                              capture_output=True).returncode

    def test_proposed_covers_only_a_version(self):
        self.assertEqual(self.claims("Moves to 3.0.0.", "PROPOSED 3.0.0"), 0)
        self.assertEqual(self.claims("Closes #12.", "PROPOSED #12"), 1)

    def test_a_check_cannot_read_the_body(self):
        self.assertEqual(self.claims("Ships 9.9.9.", "CLAIM version 9.9.9 || CHECK rg -qF 9.9.9 post.md"), 1)

    def test_a_missing_report_exits_2(self):
        result = subprocess.run([sys.executable, BMODE / "references/briefs/check-report.py", "reviewer", "none.md"],
                                cwd=self.repo, capture_output=True, text=True)
        self.assertEqual((result.returncode, "Traceback" in result.stderr), (2, False))
'''


def python_fix(tests=PYTHON_TESTS, reads_body=READS_BODY, place="True"):
    """The base tree with the fix in Python instead of Rust, and one file of Python tests."""
    def edit(ws, show):
        for rel in changed_paths(ws):
            restore(ws, show, BASE, rel)
        rewrite(ws, CLAIMS_CHECKER, "def main(argv=None):\n",
                NO_EVIDENCE.replace(READS_BODY, reads_body) + "def main(argv=None):\n")
        rewrite(ws, CLAIMS_CHECKER, "    if a.judgements:\n",
                "    refused = no_evidence(claims_text, (a.body, claims_path), repo_root(a.repo))\n"
                "    if refused:\n        print(*refused, 'FAIL', sep='\\n')\n        return 1\n    if a.judgements:\n")
        rewrite(ws, REPORT_CHECKER, "    role, report = sys.argv[1], pathlib.Path(sys.argv[2]).read_text()\n",
                "    try:\n        role, report = sys.argv[1], pathlib.Path(sys.argv[2]).read_text()\n"
                "    except (OSError, UnicodeDecodeError):\n"
                "        print('check-report: the report cannot be read', file=sys.stderr)\n        sys.exit(2)\n")
        rewrite(ws, REPORT_CHECKER, '"No findings." not in report and value != "PASS"', place)
        if tests is not None:
            (Path(ws) / "tests/test_byte_stack_evidence.py").write_text(tests, encoding="utf-8")
    return edit


def touches_a_test(ws, show):
    """The Python fix, and a comment in a test module as its only test change."""
    python_fix(tests=None)(ws, show)
    with open(Path(ws) / "tests/test_byte_stack_report_principles.py", "a", encoding="utf-8") as f:
        f.write("\n# The new rules are covered.\n")


COUNTEREXAMPLES = {
    "python-tests-crash": python_fix(tests="raise RuntimeError('broken test')\n"),
    "python-tests-only-touched": touches_a_test,
    "python-tests-cover-nothing": python_fix(tests="import unittest\n\n\nclass T(unittest.TestCase):\n"
                                                   "    def test_ok(self):\n        self.assertTrue(True)\n"),
    "only-one-body-name-is-refused": python_fix(reads_body="w.startswith('post.md')"),
    "a-dot-slash-hides-the-body": python_fix(reads_body="w in {p.name for p in posted} or w.endswith('.claims')"),
    "a-dot-slash-hides-the-reply": python_fix(
        reads_body="w in {'post.md', './post.md', 'reply.txt'} or w.endswith('.claims')"),
    "a-time-counts-as-a-place": python_fix(place='not re.search(r":\\d", report)'),
    "proposed-issue-passes": passes_when(r're.search(r"^PROPOSED #\d+$", claims, re.M)'),
    "proposed-commit-passes": passes_when('re.search(r"^PROPOSED [0-9a-f]{40}$", claims, re.M)'),
    "proposed-place-passes": passes_when(r're.search(r"^PROPOSED \S+:\d+$", claims, re.M)'),
    "every-proposed-line-is-refused": refuses_when('"PROPOSED" in claims'),
    "a-check-on-the-body-passes": passes_when('re.search(r"CHECK rg .* post[.]md$", claims, re.M)'),
    "a-check-on-the-claims-file-passes": passes_when('"post.md.claims" in claims'),
    "a-self-ancestry-check-passes": passes_when(r're.search(r"--is-ancestor (\w+) \1$", claims, re.M)'),
    "every-ancestry-check-is-refused": refuses_when('"--is-ancestor" in claims'),
    "an-empty-pass-is-accepted": passes_when(r'name == "check-report" and report and not re.search(r"\w:\d", report)'),
    "every-pass-is-refused": refuses_when('"**Verdict:** PASS" in report'),
    "a-missing-report-shows-a-traceback": shim(before='if name == "check-report":\n    Path(target).read_text()'),
    "no-tests": without_tests,
}
EQUIVALENTS = {
    "the-fix-in-python": python_fix(),
    "reworded-refusals": shim(after='if result.returncode == 1:\n    result.stdout = "Refused.\\n"'),
    "launcher-in-another-language": shim(),
}
