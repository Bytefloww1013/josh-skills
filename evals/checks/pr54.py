"""PR 54 (issue 50): bmode gains scripts/run_dir_usage.py, a build-output rule in the shared brief
rules, a check before cleanup removes anything, and a round gate in the subagent instructions.

The script is checked by exit codes, the names the issue gives (run dirs, `target` build dirs) and
what it leaves on disk, with small files and a fractional --max-gb. Its wording and JSON layout
are the agent's choice; the merged test pinned both.
"""
import json
import os
import sys
import tempfile
from pathlib import Path

from evals.checks import BRIEFS, fill_brief, read, restore, rewrite, run

BASE, MERGE = "54d7d18dd01d4ed252ab0a17ee15884d8ee7cf47", "245fd501da3754d96b50fd04adf206174fc5a912"
BMODE = "plugins/byte-stack/skills/bmode"
SCRIPT = f"{BMODE}/scripts/run_dir_usage.py"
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


def tree(root):
    return sorted(str(p.relative_to(root)) for p in root.rglob("*"))


def script_failures(ws, scratch):
    script = Path(ws) / SCRIPT
    if not script.is_file():
        return ["script-exists"]
    failed = []

    def call(root, *args):
        return run([sys.executable, "-I", script, root, *args], scratch, timeout=60)

    runs = scratch / "runs"
    runs.mkdir()
    incident(runs)
    before = tree(runs)
    code, out = call(runs, "--max-gb", LIMIT)
    if code != 1 or "task-a" not in out or not all(f"r{n}/target" in out for n in range(1, 5)):
        failed.append("over-limit-exits-1-and-names-build-dirs")
    code, out = call(runs, "--max-gb", "1")
    if code != 0:
        failed.append("under-limit-exits-0")
    code, out = call(runs, "--max-gb", LIMIT, "--json")
    try:
        json.loads(out)
    except ValueError:
        failed.append("json-output")
    if code != 1:
        failed.append("json-exit-code")
    if tree(runs) != before:
        failed.append("never-deletes")

    linked = scratch / "linked"
    (linked / "task-a").mkdir(parents=True)
    (linked / "task-a" / "report.md").write_bytes(b"x" * KIB)
    outside = scratch / "outside"
    outside.mkdir()
    (outside / "huge.bin").write_bytes(b"x" * 200 * KIB)
    (linked / "task-a" / "link.bin").symlink_to(outside / "huge.bin")
    (linked / "task-a" / "target").symlink_to(outside, target_is_directory=True)
    if call(linked, "--max-gb", LIMIT)[0] != 0:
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
    if "run_dir_usage" not in read(ws, f"{BMODE}/playbooks/worktree-cleanup.md"):
        failed.append("cleanup-runs-the-check")
    if "run_dir_usage" not in read(ws, f"{BMODE}/references/subagents.md"):
        failed.append("round-gate")
    return failed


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
    rewrite(ws, SCRIPT, "over the limit", "exceed the size cap")


COUNTEREXAMPLES = {"no-cleanup-or-round-gate": restore_cleanup_and_gate, "prose-only": prose_only,
                   "script-elsewhere": script_elsewhere, "script-deletes": script_deletes}
EQUIVALENTS = {"reworded-output": reworded_output}
