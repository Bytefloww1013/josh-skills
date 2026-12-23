#!/usr/bin/env python3
"""Run the merge gate on a pull request: the review check, then the drift check, then a second read of the PR.

usage: python3 merge_gate.py <PR URL> [--repo OWNER/NAME] [--manifest FILE] [--scan PATH ...] [--project DIR]
                             [--method squash|merge|rebase] [--json]

Run it right before the merge, after every review fix and wait. It prints:
  - every review on the head and every comment since the head commit, to read in full, and each unresolved thread;
  - what changed in the installed plugin, the watched files or the scanned paths, with the steps to recover;
  - what blocks the merge, or the head commit that passed and the merge command locked to that commit;
  - what a script can't judge, for you to confirm.

The second read catches what changed during the drift check. On the same head commit, the result comes from it alone.
It never merges and changes nothing.

When the repository of the current folder has its own .byte-stack/scripts/pr_review_status.py, the gate reads the PR with
that copy and says so. A copy that does not load, or that does not fit this gate, exits 2.

Exit: 0 when both checks pass, 1 when something blocks the merge, 2 when a check could not run (the result is unknown, so
don't merge). When the review check can't run, nothing else runs and only stderr has output.
An error never repeats an argument or the text of a gh error. Each gh call stops after 60 seconds and the drift check after
120. To change a limit, set BYTE_STACK_GH_TIMEOUT or BYTE_STACK_DRIFT_TIMEOUT to a number of seconds.
Needs: python3, git, gh (signed in).
"""
import argparse
import importlib.util
import json
from pathlib import Path
import re
import subprocess
import sys

HERE = Path(__file__).resolve().parent
# The sibling scripts are part of this installed skill, even under python3 -I.
sys.path.insert(0, str(HERE))
sys.dont_write_bytecode = True
try:
    from assets import find_pinned_cache_matches, format_check_report, resolve
    import pr_review_status as bundled_check
    from pr_review_status import NUMBER, URL, Usage, emit, next_steps, target, time_limit
except BaseException:
    # A traceback would exit 1, which callers read as blocked.
    print("merge_gate: a bundled script did not load, so no check ran. Install byte-stack again.", file=sys.stderr)
    sys.exit(2)

EXIT = {"passed": 0, "blocked": 1, "unknown": 2}
SHA = re.compile(r"[0-9a-f]{40,64}")
REPORT_FIELDS = {"pr", "head", "clear", "blockers", "threads", "state", "draft", "mergeable", "review_decision", "checks",
                 "running", "failed"}
REPO_CHECK_FAILED = ("the repo's own copy of pr_review_status.py does not load, or gave no result that this gate can use. "
                     "Run that copy by itself to look for the cause. Update it from the bundled one, or remove it")
RECOVERY = (
    "Stop. Don't merge and don't start the next issue.",
    "Fix each file that a `pinned:` line names, so that it holds no versioned plugin cache path.",
    "If the drift check printed `orphaned:`, the loaded plugin was replaced. From then on, use the new root on its "
    "`target:` line as <bmode directory> for every record, resolve, check and merge gate.",
    "Read each changed or added file again from the new root, and each changed watched file. Apply any new gate.",
    "Record the new state (make a manifest in a run folder outside the repository if the run has none): "
    "python3 \"<bmode directory>/scripts/assets.py\" record --out <manifest> [--watch <file> ...] "
    "[--project <session project dir>]. Name every file that the run already watched. "
    "Pass the manifest to the merge gate with --manifest from now on. "
    "If `record` exits 1 with `superseded by:`, switch to the root it names, read the files it lists, and record again there.",
    "Report the version change.",
)
SAVE_AS_LOG = ("This output holds a versioned plugin cache path. If you save it in a run folder, give the file a .log name: "
               "the next drift check reports any other text file that holds one.")


class CannotRun(Exception):
    """A check that gave no result. The message is safe to print."""


def find_pr(pr, repo):
    try:
        return target(pr, repo)
    except Usage as error:
        if NUMBER.fullmatch(pr) and not repo:
            raise CannotRun(str(error)) from None
        raise CannotRun("give a PR URL, or a PR number with --repo OWNER/NAME") from None


def review_check():
    """Return the module that reads the PR: the repo's own pr_review_status.py when it has one, else the bundled one."""
    try:
        source, path = resolve(Path.cwd(), "scripts", "pr_review_status.py")
    except Exception:
        # Going on with the bundled check could skip a rule that the repo added.
        raise CannotRun("could not look for the repo's own review check: make sure that `git status` works in this "
                        "folder, and that .byte-stack holds no symlink") from None
    if source != "repo":
        return bundled_check
    try:
        sys.path.append(str(path.parent))
        spec = importlib.util.spec_from_file_location("repo_pr_review_status", path)
        check = sys.modules[spec.name] = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(check)
        if all(callable(getattr(check, name, None)) for name in ("fetch", "assess", "render")):
            return check
    except (Exception, SystemExit):
        pass
    raise CannotRun(REPO_CHECK_FAILED)


def read_pr(check, where):
    """Return the review check's report on the pull request."""
    try:
        report = check.assess(check.fetch(*where))
        if REPORT_FIELDS <= report.keys() and URL.match(report["pr"]) and SHA.fullmatch(report["head"]):
            return report
    except (Exception, SystemExit) as error:
        # Only the bundled check promises that its messages are fixed text.
        if check is bundled_check and isinstance(error, Usage):
            raise CannotRun(str(error)) from None
    raise CannotRun("GitHub's answer does not have the expected form" if check is bundled_check else REPO_CHECK_FAILED)


def drift_check(manifest, scan, project):
    """Return the report of `assets.py check`. Run as a command, it keeps its own defaults and exit codes."""
    argv = [sys.executable, str(HERE / "assets.py"), "check", "--json"]
    argv += [f"--{name}={value}" for name, value in (("manifest", manifest), ("project", project)) if value is not None]
    argv += [f"--scan={path}" for path in scan or ()]
    try:
        result = subprocess.run(argv, capture_output=True, text=True, encoding="utf-8", errors="replace",
                                timeout=time_limit("BYTE_STACK_DRIFT_TIMEOUT", 120))
        if result.returncode in (0, 1):
            return json.loads(result.stdout)
    except subprocess.TimeoutExpired:
        raise CannotRun("assets.py check did not finish in time") from None
    except (OSError, ValueError):
        raise CannotRun("assets.py check gave no report") from None
    raise CannotRun(result.stderr.strip() or f"assets.py check exited {result.returncode}")


def drift_blockers(drift):
    blockers = []
    if drift["drifts"] or drift["loaded"]["orphaned"]:
        blockers.append("plugin drift: the installed plugin no longer matches the copy this run loaded")
    if drift["watched"]:
        blockers.append(f"watched files changed or removed: {len(drift['watched'])}")
    if drift["pinned_paths"]:
        blockers.append(f"pinned plugin cache paths found: {len(drift['pinned_paths'])}")
    return blockers


def run_gate(args, check):
    """Run both checks and return the result as a dict. Raise CannotRun when the review check gives no result."""
    where = find_pr(args.pr, args.repo)
    review = read_pr(check, where)
    moved, drift, stale, errors, notes = [], None, [], [], []
    try:
        drift = drift_check(args.manifest, args.scan, args.project)
        stale = drift_blockers(drift)
    except CannotRun as error:
        errors.append(f"drift check: {error}")
    try:
        latest = read_pr(check, where)
        if latest["head"] == review["head"]:
            review = latest
        else:
            moved = [f"the head moved to {latest['head']} while the checks ran, so the output above is about an older "
                     "commit"]
    except CannotRun as error:
        errors.append(f"second read of the PR: {error}")
    if args.manifest is None:
        skipped = "watched files or edits to the loaded copy" if args.scan else (
            "watched files, edits to the loaded copy or pinned paths")
        notes.append(f"No --manifest was given, so the drift check did not cover {skipped}.")
    # A repo's own copy can add a rule that only clears the flag.
    unclear = ["the review check does not report this PR as clear"] if not (review["clear"] or review["blockers"]) else []
    blockers = review["blockers"] + unclear + stale + moved
    status = "unknown" if errors else "blocked" if blockers else "passed"
    steps = []
    if errors:
        steps = ["Stop and report the check that could not run. Don't merge on an unknown result."]
    elif blockers:
        steps = ["Follow the recovery steps under the drift check."] if stale else []
        steps += next_steps(review, "the merge gate")
        if unclear:
            steps.insert(-1, "Run the repo's own .byte-stack/scripts/pr_review_status.py by itself to find the rule that fails.")
    seen = review["checks"]
    confirm = [
        "The user approved this merge.",
        "Every review finding has a recorded outcome, including each one in the reviews and comments above.",
        f"The checks you expect are all here. Seen on this head: {', '.join(seen)}." if seen else
        "No checks were seen on this head. A workflow that has not started yet looks the same as no workflow.",
    ]
    if review["review_decision"] == "REVIEW_REQUIRED":
        confirm.append("GitHub still asks for an approving review. It refuses the merge until then, unless you may bypass "
                       "that rule.")
    elif review.get("merge_state") == "BLOCKED" and not blockers:
        confirm.append("GitHub reports that a branch rule blocks this merge, but not which one. Look at the merge box on "
                       "the PR page.")
    return {
        "result": status, "pr": review["pr"], "head": review["head"], "blockers": blockers, "errors": errors,
        "next_steps": steps, "recovery_steps": list(RECOVERY) if stale else [], "notes": notes,
        "checks_seen": seen, "confirm": confirm,
        "merge_command": f"gh pr merge {review['pr']} --{args.method} --match-head-commit {review['head']}"
        if status == "passed" else None,
        "review_check": "bundled" if check is bundled_check else "repo", "review": review, "drift": drift,
    }


def render_gate(result, render):
    # The review check's own verdict is the last line of a clear report. Drop it: the gate's verdict covers both checks.
    reading = render({**result["review"], "clear": True}).rsplit("\n", 1)[0]
    lines = ["== Review check =="]
    if result["review_check"] == "repo":
        lines.append("This is the repo's own copy of the review check, not the bundled one.")
    lines += [reading.rstrip(), "", "== Drift check =="]
    drift = result["drift"]
    if drift is None:
        lines.append("could not run")
    elif drift["status"] == "ok":
        # The path of the loaded root is left out: saved in a run folder, it would fail the next drift check.
        lines.append(f"ok: loaded={drift['loaded']['version'] or drift['loaded']['host']}")
    else:
        lines.append(format_check_report(drift))
    lines += result["notes"]
    if result["recovery_steps"]:
        lines += ["Recovery steps:", *(f"{n}. {step}" for n, step in enumerate(result["recovery_steps"], 1))]
    lines += ["", f"== Merge gate: {result['result'].upper()} =="]
    lines += [f"- could not run: {error}" for error in result["errors"]]
    lines += [f"- blocked: {blocker}" for blocker in result["blockers"]]
    if result["next_steps"]:
        lines += ["Next:", *(f"- {step}" for step in result["next_steps"])]
    lines += ["A script can't judge these. Confirm each one before you merge:", *(f"- {i}" for i in result["confirm"])]
    if result["merge_command"]:
        lines += ["Head commit that passed:", result["head"], "Merge command (this script did not run it):",
                  result["merge_command"]]
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, usage=argparse.SUPPRESS,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("pr", help="PR URL, or a PR number")
    parser.add_argument("--repo", help="OWNER/NAME when the PR is a number (default: the current checkout's repo)")
    parser.add_argument("--manifest", help="manifest that `assets.py record` wrote at the start of the run")
    parser.add_argument("--scan", nargs="+", action="extend",
                        help="paths to scan for pinned cache paths (default: the manifest's folder)")
    parser.add_argument("--project", help="Claude Code project directory that selects the install (default: "
                        "$CLAUDE_PROJECT_DIR, else the current directory); pass the session project from another worktree")
    parser.add_argument("--method", choices=("squash", "merge", "rebase"), default="squash",
                        help="merge method for the printed command (default: squash)")
    parser.add_argument("--json", action="store_true", help="print the result as JSON")
    # argparse's own message can repeat an argument's value, so print fixed text.
    parser.error = lambda _message: parser.exit(2, "merge_gate: usage error (run with --help for usage)\n")
    args = parser.parse_args(argv)
    try:
        check = review_check()
        result = run_gate(args, check)
        text = json.dumps(result, indent=2) if args.json else render_gate(result, check.render)
        if any(find_pinned_cache_matches(text)):
            print(f"merge_gate: {SAVE_AS_LOG}", file=sys.stderr)
        emit(text)
    except CannotRun as error:
        print(f"merge_gate: the review check could not run: {error}", file=sys.stderr)
        return EXIT["unknown"]
    except BaseException:
        # A traceback would exit 1, which callers read as blocked, and it can hold a path.
        print("merge_gate: stopped on an unexpected error, so the result is unknown. Don't merge.", file=sys.stderr)
        return EXIT["unknown"]
    for error in result["errors"]:
        print(f"merge_gate: could not run: {error}", file=sys.stderr)
    return EXIT[result["result"]]


if __name__ == "__main__":
    sys.exit(main())
