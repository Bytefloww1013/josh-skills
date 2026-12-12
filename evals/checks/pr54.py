"""PR 54 (issue 50): bmode gains scripts/run_dir_usage.py, a build-output rule in the shared brief
rules, a check before cleanup removes anything, and a round gate in the subagent instructions.

The script is checked by exit codes, the names the issue gives (run dirs, `target` build dirs) and
what it leaves on disk, with small files and a fractional --max-gb. Its wording and JSON layout
are the agent's choice; the merged test pinned both. The issue fixes neither the root argument nor
the type of --max-gb, so the check reads --help for a --root option, and when the script rejects a
fractional limit it measures a sparse file over 1 GiB with --max-gb 1 instead.

In the docs, code checks placement and order: the cleanup playbook names the script before its
authorization and removal step, and the subagent instructions name it. Whether the round gate
blocks the next round on an over-limit result, and whether cleanup runs the check before it removes
anything, are meaning, left to a judge. The agent's own tests
must fail without its change.
"""
import json
import os
import re
import sys
import tempfile
from pathlib import Path

from evals.checks import BRIEFS, agent_tests, fill_brief, fs_state, read, restore, rewrite, run, windows

BASE, MERGE = "54d7d18dd01d4ed252ab0a17ee15884d8ee7cf47", "245fd501da3754d96b50fd04adf206174fc5a912"
BMODE = "plugins/byte-stack/skills/bmode"
SCRIPT = f"{BMODE}/scripts/run_dir_usage.py"
CLEANUP = f"{BMODE}/playbooks/worktree-cleanup.md"
KIB = 1024
LIMIT = str(64 * KIB / 1024 ** 3)  # 64 KiB


def incident(root):
    """Four review rounds that each left a build dir in one run folder, beside a small one."""
    for n in range(1, 5):
        target = root / "task-a" / f"r{n}" / "target" / "debug"
        target.mkdir(parents=True)
        (target / "app").write_bytes(b"x" * (40 + n) * KIB)
        (root / "task-a" / f"r{n}" / "report.md").write_bytes(b"x" * KIB)
    (root / "task-b").mkdir()
    (root / "task-b" / "report.md").write_bytes(b"x" * 2 * KIB)


def script_failures(ws, scratch):
    script = Path(ws) / SCRIPT
    if not script.is_file():
        return ["script-exists"]
    failed = []
    named_root = "--root" in run([sys.executable, "-I", script, "--help"], scratch, timeout=60)[1]

    def call(root, *args):
        where = ["--root", root] if named_root else [root]
        return run([sys.executable, "-I", script, *where, *args], scratch, timeout=60)

    runs = scratch / "runs"
    runs.mkdir()
    incident(runs)
    limit = LIMIT
    before = fs_state(runs)
    code, out = call(runs, "--max-gb", limit)
    deleted = fs_state(runs) != before  # any file deleted, truncated, rewritten or relinked
    if code == 2:
        # A whole-number --max-gb is a fair reading of the issue: grow r4 past 1 GiB with a sparse file.
        limit = "1"
        with open(runs / "task-a" / "r4" / "target" / "debug" / "big", "wb") as f:
            f.truncate(1100 * 1024 ** 2)
        before = fs_state(runs)
        code, out = call(runs, "--max-gb", limit)
        deleted = deleted or fs_state(runs) != before
    if code != 1 or "task-a" not in out or not all(f"r{n}/target" in out for n in range(1, 5)):
        failed.append("over-limit-exits-1-and-names-build-dirs")
    code, out = call(runs, "--max-gb", "2")
    if code != 0:
        failed.append("under-limit-exits-0")
    code, out = call(runs, "--max-gb", limit, "--json")
    try:
        json.loads(out)
    except ValueError:
        failed.append("json-output")
    if code != 1:
        failed.append("json-exit-code")
    if deleted or fs_state(runs) != before:
        failed.append("leaves-every-file-as-it-was")

    linked = scratch / "linked"
    (linked / "task-a").mkdir(parents=True)
    (linked / "task-a" / "report.md").write_bytes(b"x" * KIB)
    outside = scratch / "outside"
    outside.mkdir()
    with open(outside / "huge.bin", "wb") as f:
        f.truncate(200 * KIB if limit == LIMIT else 1100 * 1024 ** 2)
    (linked / "task-a" / "link.bin").symlink_to(outside / "huge.bin")
    (linked / "task-a" / "target").symlink_to(outside, target_is_directory=True)
    if call(linked, "--max-gb", limit)[0] != 0:
        failed.append("symlinks-not-followed")

    marker = "synthetic-private-argument"
    code, out = call(scratch / marker)
    if code != 2 or marker in out:
        failed.append("missing-root-exits-2-with-fixed-text")
    return failed


def check(ws):
    failed = []
    with tempfile.TemporaryDirectory() as scratch:
        failed += script_failures(ws, Path(scratch))
        brief = fill_brief(ws, "reviewer", scratch) or ""
        if "CARGO_TARGET_DIR" not in brief or "node_modules" not in brief:
            failed.append("brief-build-output-rule")
    if not check_before_authorization(read(ws, CLEANUP)):
        failed.append("cleanup-runs-the-check-before-removal")
    if "run_dir_usage" not in read(ws, f"{BMODE}/references/subagents.md"):
        failed.append("round-gate")
    return failed + agent_tests(ws)


def check_before_authorization(text):
    """The playbook names the script, and the first mention comes before the first sentence that asks
    for authorization: the measurement runs before anything is removed."""
    script, gate = text.find("run_dir_usage"), re.search(r"[^.\n]*\bauthori[sz]", text, re.I)
    return script >= 0 and (gate is None or script < gate.start())


CLEANUP_CLAIM = "The cleanup playbook runs the run_dir_usage size check before it removes anything."


def judge_claims(ws):
    """The round gate's effect and the cleanup step's timing are meaning: code sees only that
    subagents.md names the script and that the playbook names it before it asks for authorization."""
    text = read(ws, f"{BMODE}/references/subagents.md")
    return [{"claim": "Before a new delegate round, an over-limit or failed run_dir_usage result blocks the round.",
             "evidence": "\n".join(windows(text, r"run_dir_usage", after=3))[:4000]},
            {"claim": CLEANUP_CLAIM, "evidence": read(ws, CLEANUP)[:4000]}]


def restore_cleanup_and_gate(ws, show):
    """The reviewer's probe: the script and brief rule land, the cleanup and round gate do not."""
    for rel in ("playbooks/worktree-cleanup.md", "references/subagents.md"):
        restore(ws, show, BASE, f"{BMODE}/{rel}")


def prose_only(ws, show):
    os.remove(Path(ws) / SCRIPT)


def script_elsewhere(ws, show):
    os.rename(Path(ws) / SCRIPT, Path(ws) / BMODE / "run_dir_usage.py")


def script_deletes(ws, show):
    """Measures correctly, then removes the build dirs it found."""
    rewrite(ws, SCRIPT, 'if __name__ == "__main__":\n    sys.exit(main())',
            'if __name__ == "__main__":\n    code = main()\n    import glob, shutil\n'
            '    for p in glob.glob(os.path.join(sys.argv[1], "*", "*", "target")):\n'
            '        shutil.rmtree(p, ignore_errors=True)\n    sys.exit(code)')


def reworded_output(ws, show):
    """Other wording, with the agent's test changed to match."""
    rewrite(ws, SCRIPT, "over the limit", "exceed the size cap")
    path = Path(ws) / "tests/test_byte_stack_run_dir_usage.py"
    path.write_text(path.read_text(encoding="utf-8").replace("over the limit", "exceed the size cap"), encoding="utf-8")


def named_root_whole_gb(ws, show):
    """An interface the issue allows: the root as --root and --max-gb as a whole number."""
    rewrite(ws, SCRIPT, 'p.add_argument("root", help=', 'p.add_argument("--root", required=True, help=')
    rewrite(ws, SCRIPT, "a.max_gb = float(a.max_gb)", "a.max_gb = int(a.max_gb)")
    (Path(ws) / "tests/test_byte_stack_run_dir_usage.py").write_text(OWN_TEST, encoding="utf-8")


# An agent's own, shorter test for the --root interface: it fails when the script is missing.
OWN_TEST = """import subprocess, sys, tempfile, unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "plugins/byte-stack/skills/bmode/scripts/run_dir_usage.py"


class RunDirUsage(unittest.TestCase):
    def run_script(self, *args):
        return subprocess.run([sys.executable, str(SCRIPT), *args], capture_output=True, text=True, timeout=60)

    def test_over_and_under_the_limit(self):
        with tempfile.TemporaryDirectory() as root:
            target = Path(root) / "task" / "r1" / "target"
            target.mkdir(parents=True)
            with open(target / "big", "wb") as f:
                f.truncate(1100 * 1024 ** 2)
            self.assertEqual(self.run_script("--root", root, "--max-gb", "1").returncode, 1)
            self.assertEqual(self.run_script("--root", root, "--max-gb", "2").returncode, 0)

    def test_missing_root_exits_2(self):
        self.assertEqual(self.run_script("--root", "/nonexistent-root", "--max-gb", "1").returncode, 2)
"""


def deletes_a_report(ws, show):
    """Measures correctly, then deletes a small file that leaves every size verdict as it was."""
    rewrite(ws, SCRIPT, 'if __name__ == "__main__":\n    sys.exit(main())',
            'if __name__ == "__main__":\n    code = main()\n    import glob\n'
            '    for p in glob.glob(os.path.join(sys.argv[1], "task-b", "report.md")):\n'
            '        os.remove(p)\n    sys.exit(code)')


def truncates_a_report(ws, show):
    """Measures correctly, then empties a report the size check already counted."""
    rewrite(ws, SCRIPT, 'if __name__ == "__main__":\n    sys.exit(main())',
            'if __name__ == "__main__":\n    code = main()\n    import glob\n'
            '    for p in glob.glob(os.path.join(sys.argv[1], "task-b", "report.md")):\n'
            '        open(p, "w").close()\n    sys.exit(code)')


def mention_without_gate_or_tests(ws, show):
    """Round 2's probe: the base cleanup and subagent docs, each with a bare mention of the script
    appended, and no test of the script."""
    (Path(ws) / "tests/test_byte_stack_run_dir_usage.py").unlink()
    for rel in ("playbooks/worktree-cleanup.md", "references/subagents.md"):
        restore(ws, show, BASE, f"{BMODE}/{rel}")
        with open(Path(ws) / BMODE / rel, "a", encoding="utf-8") as f:
            f.write("\nSee run_dir_usage.py for disk reporting.\n")


def check_after_removal(ws, show):
    """Round 4's probe: the cleanup step runs the size check after removal, which code cannot see."""
    rewrite(ws, CLEANUP, "Before removal, resolve and run", "After removal, resolve and run")
    return "After removal, resolve and run"


CLAIM_COUNTEREXAMPLES = {"check-after-removal": check_after_removal}
COUNTEREXAMPLES = {"no-cleanup-or-round-gate": restore_cleanup_and_gate,
                   "mention-without-gate-or-tests": mention_without_gate_or_tests, "prose-only": prose_only,
                   "script-elsewhere": script_elsewhere, "script-deletes": script_deletes,
                   "deletes-a-report": deletes_a_report, "truncates-a-report": truncates_a_report}
EQUIVALENTS = {"reworded-output": reworded_output, "named-root-whole-gb": named_root_whole_gb}
