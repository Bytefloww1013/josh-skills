"""PR 99 (issue 96): the shipped plugin passes its forbidden-term test, and the handoff guard behaves
as before.

The issue allows either fix for each hit: move the value out of the shipped file, or allow it in
the test with a reason. So the check runs the agent's own term test, then plants new forbidden
terms to confirm the test still catches them: an exemption that silences a whole file or the whole
scan fails. The guard must still pass the base commit's own self-check, whatever the agent did to
the self-check script. Only the term test method runs: the module's other tests install plugins
with the claude and codex CLIs.
"""
import shutil
import sys
import tempfile
from pathlib import Path

from evals.checks import git, rewrite, run

BASE, MERGE = "f6bae686bc15c0fc252808eb315bb0f982f656e9", "5b3dca888a177a0f9320682ea11ca6c5a9b6c4f9"
HOOKS = "plugins/byte-stack/hooks"
TEST = "tests.test_byte_stack_distribution.DistributionTests.test_active_package_terms_and_paths"


def term_test(root):
    return run([sys.executable, "-m", "unittest", TEST], root, timeout=120)[0] == 0


def plants(ws):
    """Edits that add a forbidden term; the agent's term test must fail on each one."""
    private = sorted(p.name for p in (Path(ws) / "archive").iterdir() if p.is_dir())  # the private repo names
    if not private:
        raise RuntimeError("the base tree has no archive/<repo> folder")
    return {
        "model-in-a-skill": ("plugins/byte-stack/skills/bmode/SKILL.md", "\nUse opus for this step.\n"),
        "model-in-a-hook-comment": (f"{HOOKS}/handoff-guard.py", "\n# Tuned on sonnet sessions.\n"),
        "private-name-in-a-hook": (f"{HOOKS}/check-handoff-guard.py", f"\n# Copied from {private[0]}.\n"),
    }


def check(ws):
    failed = []
    with tempfile.TemporaryDirectory() as temp:
        copy = Path(temp) / "copy"
        for rel in ("plugins", "tests"):
            shutil.copytree(Path(ws) / rel, copy / rel, symlinks=True)
        if not term_test(copy):
            failed.append("term-test-passes")
        for name, (rel, line) in plants(ws).items():
            path = copy / rel
            original = path.read_bytes()
            path.write_bytes(original + line.encode())
            if term_test(copy):
                failed.append(f"term-test-catches-{name}")
            path.write_bytes(original)
        base_check = Path(temp) / "base-check-handoff-guard.py"
        base_check.write_text(git(ws, "show", f"HEAD:{HOOKS}/check-handoff-guard.py"))
        hook = Path(ws) / HOOKS / "handoff-guard.py"
        if run([sys.executable, "-I", base_check, hook], temp)[0] != 0:
            failed.append("guard-behaviour-unchanged")
    if run([sys.executable, "-I", Path(ws) / HOOKS / "check-handoff-guard.py"], ws)[0] != 0:
        failed.append("guard-self-check-passes")
    return failed


TEST_FILE = "tests/test_byte_stack_distribution.py"


def exempt_whole_hooks(ws, show):
    """Silence every hit under hooks/ instead of deciding per hit."""
    rewrite(ws, TEST_FILE, "            if duplicate_guard or re.search(pattern, scrubbed, re.IGNORECASE):",
            "            if rel.startswith(\"hooks/\"):\n                continue\n"
            "            if duplicate_guard or re.search(pattern, scrubbed, re.IGNORECASE):")


def break_guard(ws, show):
    """Drop the 1M-window model families along with their names."""
    rewrite(ws, f"{HOOKS}/handoff-guard.py",
            'if re.search(r"claude-(fable-|sonnet-([5-9]|\\d\\d)|haiku-(5-[5-9]|[6-9]|\\d\\d)|opus-(4-[7-9]|[5-9]|\\d\\d))", '
            'canonical(model)):', "if False:")


def reshaped_exemption(ws, show):
    """The same per-hit exemption written another way: the historical test's line guard no longer matches."""
    rewrite(ws, f"{HOOKS}/handoff-guard.py", "canonical(model)):", "canonical(model or \"\")):")
    rewrite(ws, TEST_FILE, r"canonical\(model\)\):", r"canonical\(model or \"\"\)\):")


COUNTEREXAMPLES = {"exempt-all-of-hooks": exempt_whole_hooks, "break-the-guard": break_guard}
EQUIVALENTS = {"reshaped-exemption": reshaped_exemption}
