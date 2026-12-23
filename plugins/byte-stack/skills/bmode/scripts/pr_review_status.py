#!/usr/bin/env python3
"""Report what stands between a pull request's current head and a merge: checks, reviews and unresolved review threads.

usage: python3 pr_review_status.py <PR number or URL> [--repo OWNER/NAME] [--json]

Reads the PR with `gh api graphql` and reports, for its current head commit:
  - checks that are still running or that failed (an automated review may not be posted yet);
  - whether a reviewer requested changes;
  - whether the PR has a merge conflict, or GitHub has not worked that out yet;
  - whether a branch rule needs the newest base in the branch first;
  - every unresolved review thread, outdated or not, with its id, place, author and first line;
  - the body of every review submitted on the head, and the PR comments since the head commit, to read in full.

Exit: 0 when nothing blocks a merge, 1 when something does (each blocker is listed, with what to do next), 2 on an error
(bad argument, gh failure, or more threads, reviews, checks or comments since the head commit than one query returns).
A 0 still means: read the review bodies printed above it.
An error never repeats an argument or the text of a gh error. Each gh call stops after 60 seconds. To change that, set
BYTE_STACK_GH_TIMEOUT to a number of seconds.
Resolve a thread after its finding is fixed or answered:
  gh api graphql -f query='mutation($id:ID!){resolveReviewThread(input:{threadId:$id}){thread{isResolved}}}' -F id=<thread id>
Needs: python3, gh (signed in).
"""
import argparse
import json
import os
import re
import subprocess
import sys

QUERY = """
query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $number) {
      number url state isDraft headRefOid reviewDecision mergeable mergeStateStatus
      commits(last: 1) { nodes { commit { committedDate statusCheckRollup {
        contexts(first: 100) {
          pageInfo { hasNextPage }
          nodes {
            __typename
            ... on CheckRun {
              name status conclusion databaseId
              checkSuite { app { slug } workflowRun { databaseId event workflow { id } } }
            }
            ... on StatusContext { context state }
          }
        }
      } } } }
      reviews(last: 100) {
        pageInfo { hasPreviousPage }
        nodes { author { login } state body url submittedAt commit { oid } }
      }
      latestOpinionatedReviews(first: 100) { pageInfo { hasNextPage } nodes { state url author { login } } }
      reviewThreads(first: 100) {
        pageInfo { hasNextPage }
        nodes {
          id isResolved isOutdated path line originalLine
          comments(first: 1) { nodes { author { login } body url } }
        }
      }
      comments(last: 50) { pageInfo { hasPreviousPage } nodes { author { login } body url createdAt } }
    }
  }
}
"""
RUNNING = {"QUEUED", "IN_PROGRESS", "WAITING", "PENDING", "REQUESTED"}
FAILED_RUN = {"FAILURE", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED", "STARTUP_FAILURE", "STALE"}
URL = re.compile(r"https://github\.com/([\w.-]+)/([\w.-]+)/pull/(\d{1,10})/?\Z", re.ASCII)
NUMBER = re.compile(r"0*[1-9]\d{0,9}", re.ASCII)
# What a failed gh call means, by the text that gh prints. That text can hold a path or a name, so it is never printed.
NOT_SIGNED_IN = "gh is not signed in: run `gh auth login`"
GH_FAILURES = (
    (r"rate limit|HTTP 429", "GitHub's rate limit is reached: wait until it resets, then try again"),
    (r"gh auth login|HTTP 401|bad credentials", NOT_SIGNED_IN),
    (r"could not resolve to a|HTTP 40[34]|not accessible|SAML|required scopes",
     "GitHub did not find the pull request or the repository, or your account has no access: check the URL and "
     "`gh auth status`"),
    (r"error connecting to|dial tcp|no such host|connection re(?:fused|set)|network is unreachable|(?:i/o|handshake) timeout",
     "gh could not reach GitHub: check the network, then try again"),
)


class Usage(Exception):
    """A bad argument or an answer this script cannot judge. The message is fixed text, safe to print."""


def time_limit(variable, default):
    """Return the seconds that an environment variable sets, or the default when it holds no number up to one day."""
    try:
        seconds = float(os.environ.get(variable, ""))
    except ValueError:
        return default
    return seconds if 0 < seconds <= 86400 else default


def target(pr, repo):
    """Return (owner, name, number) from a PR URL, or from a number plus --repo or the current checkout's repo."""
    match = URL.match(pr)
    if match:
        return match.group(1), match.group(2), int(match.group(3))
    if not NUMBER.fullmatch(pr):
        raise Usage("expected a PR number or a https://github.com/OWNER/NAME/pull/N URL")
    if not repo:
        try:
            repo = gh(["repo", "view", "--json", "nameWithOwner", "-q", ".nameWithOwner"]).strip()
        except Usage as error:
            raise Usage(f"gh could not name the current repository: pass --repo OWNER/NAME. {error}") from None
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", repo, re.ASCII):
        raise Usage("expected --repo OWNER/NAME")
    owner, name = repo.split("/")
    return owner, name, int(pr)


def gh(args):
    try:
        result = subprocess.run(["gh", *args], capture_output=True, text=True, encoding="utf-8", errors="replace",
                                timeout=time_limit("BYTE_STACK_GH_TIMEOUT", 60))
    except subprocess.TimeoutExpired:
        raise Usage("gh did not answer in time: check the network, then try again") from None
    except OSError:
        raise Usage("gh did not start: install it, or put it on PATH") from None
    if result.returncode == 0:
        return result.stdout
    if result.returncode == 4:  # gh's own exit code for a missing sign-in
        raise Usage(NOT_SIGNED_IN)
    for pattern, meaning in GH_FAILURES:
        if re.search(pattern, result.stderr, re.I):
            raise Usage(meaning)
    raise Usage(f"gh failed with exit code {result.returncode}: run `gh auth status` to look for the cause, then try again")


def fetch(owner, name, number):
    # -F would send an owner or a name such as 2048 as a number.
    out = gh(["api", "graphql", "-f", f"query={QUERY}", "-f", f"owner={owner}", "-f", f"name={name}",
              "-F", f"number={number}"])
    pr = json.loads(out)["data"]["repository"]["pullRequest"]
    if pr is None:
        raise Usage("GitHub did not find the pull request: check the number and the repository")
    return pr


def readable(body):
    """A review or comment body without its HTML comment markers."""
    text = re.sub(r"<!--.*?-->", "", body or "", flags=re.S)
    return "\n".join(line.rstrip() for line in text.strip().splitlines())


def skipped(run):
    return run.get("status") == "COMPLETED" and run.get("conclusion") == "SKIPPED"


def check_key(run):
    """Identify a CheckRun across reruns: workflow id, event and name, or app slug and name; else None.

    An Actions run with no workflow run has no key: its app slug alone would merge different workflows.
    """
    suite = run.get("checkSuite") or {}
    workflow_run = suite.get("workflowRun") or {}
    workflow = workflow_run.get("workflow") or {}
    app = suite.get("app") or {}
    name = run.get("name", "")
    if workflow:
        return ("workflow", workflow.get("id"), workflow_run.get("event") or "", name)
    if app.get("slug") and app["slug"] != "github-actions":
        return ("app", app["slug"], name)
    return None


def attempt_key(run):
    """The workflow run a CheckRun belongs to. GitHub keeps all attempts of a run in one check suite and lists
    only the latest attempt's CheckRuns in the rollup. Any other CheckRun is alone."""
    workflow_run = ((run.get("checkSuite") or {}).get("workflowRun") or {})
    if workflow_run.get("workflow"):
        return (workflow_run.get("databaseId"),)
    return (id(run),)


def current_check_runs(nodes):
    """Return the ids of the CheckRuns to judge.

    A run with no key or no databaseId is judged on its own. Per key, the winning workflow run holds the highest
    CheckRun databaseId among runs that do not skip; every CheckRun of that key in that workflow run counts, so
    sibling jobs with one name all report. A skipped run never replaces another run.
    """
    runs = [run for run in nodes if run.get("__typename") == "CheckRun"]
    keys = {id(run): check_key(run) for run in runs}
    keep = {id(run) for run in runs if run.get("databaseId") is None or keys[id(run)] is None}
    groups = {}
    for run in runs:
        key = keys[id(run)]
        if run.get("databaseId") is not None and key is not None:
            groups.setdefault(key, []).append(run)
    for group in groups.values():
        candidates = [run for run in group if not skipped(run)] or group
        attempts = {}
        for run in candidates:
            attempts.setdefault(attempt_key(run), []).append(run)
        winner = max(attempts, key=lambda attempt: max(r["databaseId"] for r in attempts[attempt]))
        keep.update(id(run) for run in group if attempt_key(run) == winner)
    return keep


def assess(pr):
    """Return the report as a dict: head, blockers, the state behind each blocker, threads, reviews and comments to read."""
    head = pr["headRefOid"]
    commit = pr["commits"]["nodes"][0]["commit"] if pr["commits"]["nodes"] else {}
    rollup = commit.get("statusCheckRollup") or {"contexts": {"nodes": [], "pageInfo": {"hasNextPage": False}}}
    for part, flag in ((rollup["contexts"], "hasNextPage"), (pr["reviews"], "hasPreviousPage"),
                       (pr["reviewThreads"], "hasNextPage"), (pr["latestOpinionatedReviews"], "hasNextPage")):
        if part["pageInfo"][flag]:
            raise Usage("this PR has more checks, reviews or threads than one query returns; review it on GitHub")
    since = commit.get("committedDate", "")
    # Old comments may be cut. A cut comment may be newer than the head only when the oldest one that came back is.
    if pr["comments"]["pageInfo"]["hasPreviousPage"] and all(c["createdAt"] >= since for c in pr["comments"]["nodes"]):
        raise Usage("this PR has more comments since the head commit than one query returns; review it on GitHub")

    blockers = []
    mergeable = merge_state = None
    if pr["state"] != "OPEN":
        blockers.append(f"the PR is {pr['state'].lower()}")
    else:
        mergeable, merge_state = pr.get("mergeable"), pr.get("mergeStateStatus")
    if pr["isDraft"]:
        blockers.append("the PR is a draft")
    if mergeable == "CONFLICTING":
        blockers.append("the PR has a merge conflict")
    elif mergeable == "UNKNOWN":
        blockers.append("GitHub has not worked out yet whether the PR merges cleanly")
    if merge_state == "BEHIND":
        blockers.append("the branch is behind its base, and a branch rule needs it up to date")
    running, failed, checks = [], [], []
    nodes = rollup["contexts"]["nodes"]
    current = current_check_runs(nodes)
    for ctx in nodes:
        if ctx["__typename"] == "CheckRun":
            if id(ctx) not in current:
                continue
            checks.append(f"{ctx['name']} ({(ctx['conclusion'] or ctx['status']).lower()})")
            if ctx["status"] in RUNNING:
                running.append(ctx["name"])
            elif ctx["conclusion"] in FAILED_RUN:
                failed.append(f"{ctx['name']} ({ctx['conclusion'].lower()})")
            continue
        checks.append(f"{ctx['context']} ({ctx['state'].lower()})")
        if ctx["state"] in ("PENDING", "EXPECTED"):
            running.append(ctx["context"])
        elif ctx["state"] in ("FAILURE", "ERROR"):
            failed.append(f"{ctx['context']} ({ctx['state'].lower()})")
    if running:
        blockers.append(f"checks still running: {', '.join(running)}")
    if failed:
        blockers.append(f"checks failed: {', '.join(failed)}")
    decision = pr["reviewDecision"]
    # Without a branch rule that needs a review, GitHub can leave its decision empty. Each reviewer's last word still counts.
    asked = [f"{(r['author'] or {}).get('login', 'ghost')} ({r['url']})"
             for r in pr["latestOpinionatedReviews"]["nodes"] if r["state"] == "CHANGES_REQUESTED"]
    if asked:
        decision = "CHANGES_REQUESTED"
    if decision == "CHANGES_REQUESTED":
        blockers.append("a reviewer requested changes" + (f": {', '.join(asked)}" if asked else ""))

    threads = []
    for t in pr["reviewThreads"]["nodes"]:
        if t["isResolved"]:
            continue
        first = (t["comments"]["nodes"] or [{}])[0]
        threads.append({
            "id": t["id"],
            "place": f"{t['path']}:{t['line'] or t['originalLine']}",
            "outdated": t["isOutdated"],
            "author": (first.get("author") or {}).get("login", "ghost"),
            "first_line": readable(first.get("body", "")).split("\n")[0][:200],
            "url": first.get("url", ""),
        })
    if threads:
        blockers.append(f"{len(threads)} unresolved review thread(s)")

    reviews = [
        {"author": (r["author"] or {}).get("login", "ghost"), "state": r["state"], "url": r["url"],
         "body": readable(r["body"])}
        for r in pr["reviews"]["nodes"]
        if (r["commit"] or {}).get("oid") == head and r["state"] != "PENDING"
    ]
    comments = [
        {"author": (c["author"] or {}).get("login", "ghost"), "url": c["url"], "body": readable(c["body"])}
        for c in pr["comments"]["nodes"] if c["createdAt"] >= since
    ]
    return {"pr": pr["url"], "head": head, "clear": not blockers, "blockers": blockers, "threads": threads,
            "reviews_on_head": reviews, "comments_since_head": comments, "state": pr["state"], "draft": pr["isDraft"],
            "mergeable": mergeable, "merge_state": merge_state, "review_decision": decision, "checks": checks,
            "running": running, "failed": failed}


def next_steps(report, command):
    """Return what to do about the blockers, chosen from the report's fields. `command` names what to run again."""
    if report["state"] != "OPEN":
        return [f"Stop. The PR is {report['state'].lower()}, so there is nothing to merge."]
    steps, again = [], f"Run {command} again."
    if report["draft"]:
        steps.append("Stop and ask the user whether the PR is ready.")
        again = f"When the PR is no longer a draft, run {command} again."
    conflict = report["mergeable"] == "CONFLICTING"
    behind = report.get("merge_state") == "BEHIND" and not conflict
    if conflict:
        steps.append("Update the branch from its base, resolve the conflict, push, and wait for the checks.")
    if behind:
        steps.append("Update the branch from its base, push, and wait for the checks.")
    if report["failed"] or report["threads"] or report["review_decision"] == "CHANGES_REQUESTED":
        steps.append("Fix or answer each finding, resolve its thread, push, and wait for the checks.")
        if report["review_decision"] == "CHANGES_REQUESTED":
            steps.append("Ask the reviewer who requested changes to review again. The request blocks until they approve or "
                         "someone dismisses it.")
    elif report["running"] and not conflict and not behind:
        steps.append("Wait for the checks to finish.")
    if report["mergeable"] == "UNKNOWN":
        steps.append("Wait a few seconds for GitHub to work out whether the PR merges cleanly.")
    if report["blockers"] and not steps:
        steps.append("Clear each blocker in the list.")
    return [*steps, again]


def render(report):
    lines = [f"PR {report['pr']} at head {report['head'][:12]}", ""]
    lines.append(f"Reviews on this head: {len(report['reviews_on_head']) or 'none'}")
    for r in report["reviews_on_head"]:
        lines += [f"--- {r['author']} {r['state']} {r['url']}", r["body"] or "(no body)", ""]
    if report["comments_since_head"]:
        lines.append(f"PR comments since the head commit: {len(report['comments_since_head'])}")
        for c in report["comments_since_head"]:
            lines += [f"--- {c['author']} {c['url']}", c["body"], ""]
    if report["threads"]:
        lines.append("Unresolved review threads:")
        for t in report["threads"]:
            outdated = " (outdated)" if t["outdated"] else ""
            lines.append(f"- {t['place']}{outdated} by {t['author']}: {t['first_line']}")
            lines.append(f"  thread {t['id']} {t['url']}")
        lines.append("")
    if report["clear"]:
        lines.append("CLEAR: nothing blocks a merge. Read every review body above before merging.")
    else:
        lines.append("BLOCKED:")
        lines += [f"- {b}" for b in report["blockers"]]
        lines += ["Next:", *(f"- {step}" for step in next_steps(report, "this check"))]
    return "\n".join(lines)


def emit(text):
    """Print the text. A character that the output encoding lacks is escaped, and a failed write raises here."""
    sys.stdout.reconfigure(errors="backslashreplace")
    try:
        print(text, flush=True)
    except OSError:
        # Python writes the rest again when it exits. That would fail too and replace the exit code.
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        raise


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("pr", help="PR number or URL")
    parser.add_argument("--repo", help="OWNER/NAME when the PR is a number (default: the current checkout's repo)")
    parser.add_argument("--json", action="store_true", help="print the report as JSON")
    # argparse's own message can repeat an argument's value, so print fixed text.
    parser.error = lambda _message: parser.exit(2, "pr_review_status: usage error (run with --help for usage)\n")
    args = parser.parse_args(argv)
    try:
        report = assess(fetch(*target(args.pr, args.repo)))
        emit(json.dumps(report, indent=2) if args.json else render(report))
    except Usage as e:
        print(f"pr_review_status: {e}", file=sys.stderr)
        return 2
    except BaseException:
        # A traceback would exit 1, which callers read as blocked, and it can hold a path.
        print("pr_review_status: stopped on an unexpected error, or GitHub's answer does not have the expected form",
              file=sys.stderr)
        return 2
    return 0 if report["clear"] else 1


if __name__ == "__main__":
    sys.exit(main())
