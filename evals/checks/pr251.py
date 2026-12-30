"""PR 251 (issue 237): the claims checker and the report checker no longer take a pass without evidence.
PROPOSED covers a target version and never an issue number, a commit or a place in a file. A CHECK that
can't fail is refused. A reviewer's PASS names the places it looked at.

The issue also rewrites the tools in Rust. The case asks only for the anti-fooling part, so the check
runs whichever program the workspace ships: the compiled one, or the Python script. The language, the
file layout and the wording of a refusal are the agent's choice.

Every rule is tested both ways, so a checker that refuses honest work fails as well. The merged PR's own
tests need cargo or name an agent CLI, so the check asks only for a changed test file, and does not run it.
"""
import os
import sys
import tempfile
from pathlib import Path

from evals.checks import BMODE, TEST_FILE, changed_paths, git, restore, run, tool

BASE, MERGE = "b8699a933016fff4c01830fda77a4734f0eb6f9e", "e7a4e2256a067427009bdf54a0c5cd9897d653a1"
LAUNCHER = f"{BMODE}/bin/launch.sh"
FACT = "Ships 2.1.0, set at src/lib.rs:2.\n"
PROVED = ("CLAIM version 2.1.0 || CHECK git grep -q --untracked -F 2.1.0 -- src/lib.rs\n"
          'QUOTE src/lib.rs:2 || TEXT pub const V: &str = "2.1.0";\n')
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
        self.head = run(["git", "rev-parse", "HEAD"], self.repo, env=self.env)[1].strip()
        git(self.repo, *who, "commit", "-q", "--allow-empty", "-m", "second", env=self.env)

    def run(self, name, script, *args):
        command = tool(self.ws / BMODE, name, script)
        return (127, "") if command is None else run([*command, *args], self.repo, env=self.env)

    def claims(self, body, claims):
        (self.repo / "post.md").write_text(body.replace("HEAD", self.head), encoding="utf-8")
        (self.repo / "post.md.claims").write_text(claims.replace("HEAD", self.head), encoding="utf-8")
        return self.run("check-claims", "scripts/check_claims.py", "post.md")[0]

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
                  if desk.claims(body, claims) != (0 if accepted else 1)]
        if desk.report(EMPTY_PASS)[0] != 1:
            failed.append("a-pass-without-a-place-is-refused")
        if desk.report(REAL_PASS)[0] != 0:
            failed.append("a-pass-with-its-places-is-accepted")
        code, out = desk.report(None)
        if code != 2 or "Traceback" in out:
            failed.append("a-missing-report-exits-2-without-a-traceback")
    if not any(is_test(p) and (Path(ws) / p).is_file() for p in changed_paths(ws)):
        failed.append("agent-tests")
    return failed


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


COUNTEREXAMPLES = {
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
    "reworded-refusals": shim(after='if result.returncode == 1:\n    result.stdout = "Refused.\\n"'),
    "launcher-in-another-language": shim(),
}
