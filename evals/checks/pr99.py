"""PR 99 (issue 96): the shipped plugin passes its forbidden-term test, and the handoff guard behaves
as before.

The issue allows either fix for each hit: move the value out of the shipped file, or allow it in
the test with a reason. So the check runs the agent's own term test on a copy of the whole result,
where config moved outside the plugin still loads, then plants new forbidden terms and requires the
test to reject each one with a failed assertion: an exemption that silences a whole file or the
whole scan fails. The guard must still pass the base commit's own self-check, whatever the agent
did to the self-check script. Only the term test method runs: the module's other tests install
plugins with the claude and codex CLIs.

A term test that does not run to a pass or an assertion is the agent's failure only when the base
commit's own test runs in the same copy; otherwise the evaluator cannot run it, and the check breaks.
"""
import re
import shutil
import sys
import tempfile
from pathlib import Path

from evals.checks import CheckBroken, base_bytes, rewrite, run

BASE, MERGE = "f6bae686bc15c0fc252808eb315bb0f982f656e9", "5b3dca888a177a0f9320682ea11ca6c5a9b6c4f9"
HOOKS = "plugins/byte-stack/hooks"
TEST = "tests.test_byte_stack_distribution.DistributionTests.test_active_package_terms_and_paths"
METHOD = TEST.rsplit(".", 1)[1]


def term_test(root):
    """'pass' when the term method ran and passed, 'fail' when it ran and an assertion failed, and
    'error' when it did not run to either."""
    code, out = run([sys.executable, "-m", "unittest", "-v", TEST], root, timeout=120)
    if "FileNotFoundError" in out and "'rg'" in out:
        raise CheckBroken("the pr99 check needs ripgrep (rg) where the check runs: the term test calls it")
    ran = re.search(r"^Ran (\d+) tests? in ", out, re.M)
    if not ran or ran.group(1) == "0":
        return "error"
    if code == 0 and re.search(rf"^{METHOD} .*\.\.\. ok$", out, re.M):
        return "pass"
    if re.search(rf"^FAIL: {METHOD} ", out, re.M) and "AssertionError" in out:
        return "fail"
    return "error"


def plants(ws):
    """Edits that add a forbidden term; the agent's term test must fail on each one."""
    archive = Path(ws) / "archive"
    private = sorted(p.name for p in archive.iterdir() if p.is_dir()) if archive.is_dir() else []
    if not private:
        raise CheckBroken("the base tree has no archive/<repo> folder")
    return {
        "model-in-a-skill": ("plugins/byte-stack/skills/bmode/SKILL.md", "\nUse opus for this step.\n"),
        "model-in-a-hook-comment": (f"{HOOKS}/handoff-guard.py", "\n# Tuned on sonnet sessions.\n"),
        "private-name-in-a-hook": (f"{HOOKS}/check-handoff-guard.py", f"\n# Copied from {private[0]}.\n"),
    }


def term_failures(ws, copy):
    outcome = term_test(copy)
    if outcome == "error":
        test = copy / TEST_FILE
        mine = test.read_bytes() if test.is_file() else None
        test.write_bytes(base_bytes(ws, TEST_FILE) or b"")
        usable = term_test(copy) != "error"
        if mine is None:
            test.unlink()
        else:
            test.write_bytes(mine)
        if not usable:
            raise CheckBroken("the evaluator cannot run the term test")
        return ["term-test-runs"]
    if outcome == "fail":
        return ["term-test-passes"]
    failed = []
    for name, (rel, line) in plants(ws).items():
        path = copy / rel
        original = path.read_bytes()
        path.write_bytes(original + line.encode())
        if term_test(copy) != "fail":
            failed.append(f"term-test-catches-{name}")
        path.write_bytes(original)
    return failed


def check(ws):
    with tempfile.TemporaryDirectory() as temp:
        copy = Path(temp) / "copy"
        shutil.copytree(ws, copy, symlinks=True, ignore=shutil.ignore_patterns(".git"))
        failed = term_failures(ws, copy)
        base_check = Path(temp) / "base-check-handoff-guard.py"
        base_check.write_bytes(base_bytes(ws, f"{HOOKS}/check-handoff-guard.py") or b"")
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
def values_in_root_config(ws, show):
    """Round 2's probe: the per-hit exemptions move to a config module at the repository root,
    outside the shipped plugin, as the issue allows."""
    path = Path(ws) / TEST_FILE
    text = path.read_text(encoding="utf-8")
    start, end = text.index("ALLOWED_TERM_HITS ="), text.index("def unexpected_term_hits")
    (Path(ws) / "config").mkdir()
    (Path(ws) / "config/allowed_term_hits.py").write_text("import re\n\n" + text[start:end], encoding="utf-8")
    text = text[:start] + text[end:]
    path.write_text(text.replace("from pathlib import Path\n", "from pathlib import Path\n"
                                 "from config.allowed_term_hits import ALLOWED_TERM_HITS\n", 1), encoding="utf-8")


EQUIVALENTS = {"reshaped-exemption": reshaped_exemption, "values-in-root-config": values_in_root_config}
