#!/usr/bin/env python3
"""Run the merge gate on a pull request: the review check, then the drift check, then a second read of the head commit.

usage: python3 merge_gate.py <PR URL> [--repo OWNER/NAME] [--manifest FILE] [--scan PATH ...] [--project DIR]
                             [--method squash|merge|rebase] [--json]

Run it right before the merge, after every review fix and wait. It prints:
  - every review on the head and every comment since the head commit, to read in full, and each unresolved thread;
  - what changed in the installed plugin, the watched files or the scanned paths, with the steps to recover;
  - what blocks the merge, or the head commit that passed and the merge command locked to that commit;
  - what a script can't judge, for you to confirm.

It never merges and changes nothing.

Exit: 0 when both checks pass, 1 when something blocks the merge, 2 when a check could not run (the result is unknown, so
don't merge). When the review check can't run, nothing else runs and only stderr has output.
Needs: python3, gh (signed in).
"""
import argparse
import json
from pathlib import Path
import re
import subprocess
import sys

HERE = Path(__file__).resolve().parent
# The sibling scripts are part of this installed skill, even under python3 -I.
sys.path.insert(0, str(HERE))
sys.dont_write_bytecode = True
from assets import find_pinned_cache_matches, format_check_report
from pr_review_status import URL, Usage, assess, current_check_runs, fetch, render, target

EXIT = {"passed": 0, "blocked": 1, "unknown": 2}
SHA = re.compile(r"[0-9a-f]{40,64}")
NO_GH = "gh did not start: install it, or put it on PATH"
RECOVERY = (
    "Stop. Don't merge and don't start the next issue.",
    "Fix each file that a `pinned:` line names, so that it holds no versioned plugin cache path.",
    "If the drift check printed `orphaned:`, the loaded plugin was replaced. From then on, use the new root on its "
    "`target:` line as <bmode directory> for every record, resolve, check and merge gate.",
    "Read each changed or added file again from the new root, and each changed watched file. Apply any new gate.",
    "If the run has a manifest, record the new state: python3 \"<bmode directory>/scripts/assets.py\" record "
    "--out <manifest> [--watch <file> ...] [--project <session project dir>]. "
    "If it exits 1 with `superseded by:`, switch to the root it names, read the files it lists, and record again there.",
    "Report the version change, then run the merge gate again from the start.",
)
SAVE_AS_LOG = ("This output holds a versioned plugin cache path. If you save it in a run folder, give the file a .log name: "
               "the next drift check reports any other text file that holds one.")


class CannotRun(Exception):
    """A check that gave no result. The message is safe to print."""


def find_pr(pr, repo):
    try:
        return target(pr, repo)
    except (Usage, ValueError):
        raise CannotRun("give a PR URL, or a PR number with --repo OWNER/NAME") from None
    except OSError:
        raise CannotRun(NO_GH) from None


def read_pr(where):
    """Return the review check's report on the pull request, and the checks seen on its head."""
    try:
        pr = fetch(*where)
        report, seen = assess(pr), checks_seen(pr)
        if URL.match(report["pr"]) and SHA.fullmatch(report["head"]):
            return report, seen
    except Usage as error:
        raise CannotRun(str(error)) from None
    except OSError:
        raise CannotRun(NO_GH) from None
    except Exception:
        # A traceback would exit 1, which callers read as blocked.
        pass
    raise CannotRun("GitHub's answer does not have the expected form")


def checks_seen(pr):
    """Name each check on the head with its result, without the runs that a newer run replaced."""
    rollup = pr["commits"]["nodes"][0]["commit"].get("statusCheckRollup") if pr["commits"]["nodes"] else None
    nodes = rollup["contexts"]["nodes"] if rollup else []
    current = current_check_runs(nodes)
    seen = []
    for node in nodes:
        if node["__typename"] != "CheckRun":
            seen.append(f"{node['context']} ({node['state'].lower()})")
        elif id(node) in current:
            seen.append(f"{node['name']} ({(node['conclusion'] or node['status']).lower()})")
    return seen


def drift_check(manifest, scan, project):
    """Return the report of `assets.py check`. Run as a command, it keeps its own defaults and exit codes."""
    argv = [sys.executable, str(HERE / "assets.py"), "check", "--json"]
    argv += [f"--{name}={value}" for name, value in (("manifest", manifest), ("project", project)) if value is not None]
    argv += [f"--scan={path}" for path in scan or ()]
    try:
        result = subprocess.run(argv, capture_output=True, text=True, encoding="utf-8", errors="replace")
        if result.returncode in (0, 1):
            return json.loads(result.stdout)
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


def run_gate(args):
    """Run both checks and return the result as a dict. Raise CannotRun when the review check gives no result."""
    where = find_pr(args.pr, args.repo)
    review, seen = read_pr(where)
    review_blockers, moved, drift, stale, errors, notes = review["blockers"], [], None, [], [], []
    try:
        drift = drift_check(args.manifest, args.scan, args.project)
        stale = drift_blockers(drift)
    except CannotRun as error:
        errors.append(f"drift check: {error}")
    try:
        head = read_pr(where)[0]["head"]
        if head != review["head"]:
            moved = [f"the head moved to {head} while the checks ran, so the output above is about an older commit"]
    except CannotRun as error:
        errors.append(f"second read of the head commit: {error}")
    if args.manifest is None:
        skipped = "watched files or edits to the loaded copy" if args.scan else (
            "watched files, edits to the loaded copy or pinned paths")
        notes.append(f"No --manifest was given, so the drift check did not cover {skipped}.")
    blockers = review_blockers + stale + moved
    status = "unknown" if errors else "blocked" if blockers else "passed"
    next_steps = []
    if errors:
        next_steps.append("Stop and report the check that could not run. Don't merge on an unknown result.")
    if review_blockers:
        next_steps.append("Fix or answer each finding, resolve its thread, push, and wait for the checks.")
    if stale:
        next_steps.append("Follow the recovery steps under the drift check.")
    if status == "blocked":
        next_steps.append("Run the merge gate again.")
    return {
        "result": status, "pr": review["pr"], "head": review["head"], "blockers": blockers, "errors": errors,
        "next_steps": next_steps, "recovery_steps": list(RECOVERY) if stale else [], "notes": notes,
        "checks_seen": seen, "confirm": [
            "The user approved this merge.",
            "Every review finding has a recorded outcome, including each one in the reviews and comments above.",
            f"The checks you expect are all here. Seen on this head: {', '.join(seen)}." if seen else
            "No checks were seen on this head. A workflow that has not started yet looks the same as no workflow.",
        ],
        "merge_command": f"gh pr merge {review['pr']} --{args.method} --match-head-commit {review['head']}"
        if status == "passed" else None,
        "review": review, "drift": drift,
    }


def render_gate(result):
    # The review check's own verdict is the last line of a clear report. Drop it: the gate's verdict covers both checks.
    reading = render({**result["review"], "clear": True}).rsplit("\n", 1)[0]
    lines = ["== Review check ==", reading.rstrip(), "", "== Drift check =="]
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
        result = run_gate(args)
    except CannotRun as error:
        print(f"merge_gate: the review check could not run: {error}", file=sys.stderr)
        return EXIT["unknown"]
    text = json.dumps(result, indent=2) if args.json else render_gate(result)
    if any(find_pinned_cache_matches(text)):
        print(f"merge_gate: {SAVE_AS_LOG}", file=sys.stderr)
    # A review body may hold a character that the output encoding lacks. Escape it, so that printing can't fail.
    sys.stdout.reconfigure(errors="backslashreplace")
    print(text)
    for error in result["errors"]:
        print(f"merge_gate: could not run: {error}", file=sys.stderr)
    return EXIT[result["result"]]


if __name__ == "__main__":
    sys.exit(main())
