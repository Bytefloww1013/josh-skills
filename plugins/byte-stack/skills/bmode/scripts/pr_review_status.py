#!/usr/bin/env python3
"""Report what stands between a pull request's current head and a merge: checks, reviews and unresolved review threads.

usage: python3 pr_review_status.py <PR number or URL> [--repo OWNER/NAME] [--json]

Reads the PR with `gh api graphql` and reports, for its current head commit:
  - checks that are still running or that failed (an automated review may not be posted yet);
  - whether a reviewer requested changes;
  - every unresolved review thread, outdated or not, with its id, place, author and first line;
  - the body of every review submitted on the head, and the PR comments since the head commit, to read in full.

Exit: 0 when nothing blocks a merge, 1 when something does (each blocker is listed), 2 on an error (bad argument, gh failure,
or more threads, reviews or checks than one query returns). A 0 still means: read the review bodies printed above it.
Resolve a thread after its finding is fixed or answered:
  gh api graphql -f query='mutation($id:ID!){resolveReviewThread(input:{threadId:$id}){thread{isResolved}}}' -F id=<thread id>
Needs: python3, gh (signed in).
"""
import argparse
import json
import re
import subprocess
import sys

QUERY = """
query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $number) {
      number url state isDraft headRefOid reviewDecision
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
      reviewThreads(first: 100) {
        pageInfo { hasNextPage }
        nodes {
          id isResolved isOutdated path line originalLine
          comments(first: 1) { nodes { author { login } body url } }
        }
      }
      comments(last: 50) { nodes { author { login } body url createdAt } }
    }
  }
}
"""
RUNNING = {"QUEUED", "IN_PROGRESS", "WAITING", "PENDING", "REQUESTED"}
FAILED_RUN = {"FAILURE", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED", "STARTUP_FAILURE", "STALE"}
URL = re.compile(r"^https://github\.com/([\w.-]+)/([\w.-]+)/pull/(\d+)/?$")


class Usage(Exception):
    """A bad argument or an answer this script cannot judge."""


def target(pr, repo):
    """Return (owner, name, number) from a PR URL, or from a number plus --repo or the current checkout's repo."""
    match = URL.match(pr)
    if match:
        return match.group(1), match.group(2), int(match.group(3))
    if not pr.isdigit() or int(pr) < 1:
        raise Usage(f"expected a PR number or https://github.com/OWNER/NAME/pull/N URL, got {pr!r}")
    if not repo:
        repo = gh(["repo", "view", "--json", "nameWithOwner", "-q", ".nameWithOwner"]).strip()
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", repo):
        raise Usage(f"expected --repo OWNER/NAME, got {repo!r}")
    owner, name = repo.split("/")
    return owner, name, int(pr)


def gh(args):
    result = subprocess.run(["gh", *args], capture_output=True, text=True, encoding="utf-8")
    if result.returncode != 0:
        raise Usage(f"gh {' '.join(args[:2])}: {result.stderr.strip() or 'failed'}")
    return result.stdout


def fetch(owner, name, number):
    out = gh(["api", "graphql", "-f", f"query={QUERY}", "-F", f"owner={owner}", "-F", f"name={name}",
              "-F", f"number={number}"])
    pr = json.loads(out)["data"]["repository"]["pullRequest"]
    if pr is None:
        raise Usage(f"no pull request {owner}/{name}#{number}")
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
    """Return the report as a dict: head, blockers, threads, reviews and comments to read."""
    head = pr["headRefOid"]
    commit = pr["commits"]["nodes"][0]["commit"] if pr["commits"]["nodes"] else {}
    rollup = commit.get("statusCheckRollup") or {"contexts": {"nodes": [], "pageInfo": {"hasNextPage": False}}}
    for part, flag in ((rollup["contexts"], "hasNextPage"), (pr["reviews"], "hasPreviousPage"),
                       (pr["reviewThreads"], "hasNextPage")):
        if part["pageInfo"][flag]:
            raise Usage("this PR has more checks, reviews or threads than one query returns; review it on GitHub")

    blockers = []
    if pr["state"] != "OPEN":
        blockers.append(f"the PR is {pr['state'].lower()}")
    if pr["isDraft"]:
        blockers.append("the PR is a draft")
    running, failed = [], []
    nodes = rollup["contexts"]["nodes"]
    current = current_check_runs(nodes)
    for ctx in nodes:
        if ctx["__typename"] == "CheckRun":
            if id(ctx) not in current:
                continue
            if ctx["status"] in RUNNING:
                running.append(ctx["name"])
            elif ctx["conclusion"] in FAILED_RUN:
                failed.append(f"{ctx['name']} ({ctx['conclusion'].lower()})")
        elif ctx["state"] in ("PENDING", "EXPECTED"):
            running.append(ctx["context"])
        elif ctx["state"] in ("FAILURE", "ERROR"):
            failed.append(f"{ctx['context']} ({ctx['state'].lower()})")
    if running:
        blockers.append(f"checks still running: {', '.join(running)}")
    if failed:
        blockers.append(f"checks failed: {', '.join(failed)}")
    if pr["reviewDecision"] == "CHANGES_REQUESTED":
        blockers.append("a reviewer requested changes")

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
    since = commit.get("committedDate", "")
    comments = [
        {"author": (c["author"] or {}).get("login", "ghost"), "url": c["url"], "body": readable(c["body"])}
        for c in pr["comments"]["nodes"] if c["createdAt"] >= since
    ]
    return {"pr": pr["url"], "head": head, "clear": not blockers, "blockers": blockers, "threads": threads,
            "reviews_on_head": reviews, "comments_since_head": comments}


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
        lines.append("Fix or answer each finding, resolve its thread, push, wait for checks, then run this again.")
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("pr", help="PR number or URL")
    parser.add_argument("--repo", help="OWNER/NAME when the PR is a number (default: the current checkout's repo)")
    parser.add_argument("--json", action="store_true", help="print the report as JSON")
    args = parser.parse_args(argv)
    try:
        report = assess(fetch(*target(args.pr, args.repo)))
    except Usage as e:
        print(f"pr_review_status: {e}", file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2) if args.json else render(report))
    return 0 if report["clear"] else 1


if __name__ == "__main__":
    sys.exit(main())
