#!/usr/bin/env python3
"""Release byte-stack from main: tag repair, bump PR, diff guard, merge and tag.

The release workflow (.github/workflows/byte-stack-release.yml) runs one
subcommand per step:

  tag-repair  Tag the commit that set the manifests' version when that version
              has no byte-stack-v<version> tag yet. Writes tagged=true|false.
  prepare     Compute the next version from the Conventional Commits since the
              newest tag that change plugins/byte-stack/, build the release
              branch (three manifest versions and one changelog entry), and
              with --push force-push it and open or update the bump PR.
              Writes release, version, head and pr.
  merge       Check the bump PR's diff, check that main has not moved, squash-
              merge the PR with --match-head-commit, then tag and push the
              merge commit.

Errors print fixed text. They name a PR by number, a commit by SHA and a file
by its repository path, and never echo a commit subject or PR title.

Exit codes: 0 success, 1 release error (the run fails and the PR stays open),
2 invalid arguments.
"""
import argparse
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys

PLUGIN_DIR = "plugins/byte-stack/"
MANIFESTS = (
    "plugins/byte-stack/.claude-plugin/plugin.json",
    "plugins/byte-stack/.codex-plugin/plugin.json",
    "plugins/byte-stack/.antigravity-plugin/plugin.json",
)
CHANGELOG = "plugins/byte-stack/CHANGELOG.md"
UPDATER = "plugins/byte-stack/scripts/update_changelog.py"
TAG_PREFIX = "byte-stack-v"
RELEASE_BRANCH = "release/byte-stack"
BOT_NAME = "github-actions[bot]"
BOT_EMAIL = "41898282+github-actions[bot]@users.noreply.github.com"

SEMVER_RE = re.compile(r"^(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})\Z")
SHA_RE = re.compile(r"^[0-9a-f]{40}\Z")
PR_RE = re.compile(r"^[1-9][0-9]{0,9}\Z")
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\Z")
CONVENTIONAL_RE = re.compile(r"^(?P<type>[A-Za-z]+)(?:\([^)]*\))?(?P<bang>!)?:\s")
BREAKING_FOOTER_RE = re.compile(r"^BREAKING[ -]CHANGE:\s", re.MULTILINE)
PR_SUFFIX_RE = re.compile(r"\(#([1-9][0-9]{0,9})\)\s*\Z")
VERSION_FIELD_RE = re.compile(r'^(\s*"version"\s*:\s*")([^"]*)(")', re.MULTILINE)


class ReleaseError(Exception):
    """A release step failed. The message is fixed text."""


def git(repo, *args, check=True):
    """Run git in repo and return stdout without the trailing newline."""
    result = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, encoding="utf-8")
    if check and result.returncode != 0:
        raise ReleaseError(f"git {args[0]} failed (exit {result.returncode})")
    return result.stdout.rstrip("\n")


def parse_semver(text):
    match = SEMVER_RE.match(text) if isinstance(text, str) else None
    return tuple(int(part) for part in match.groups()) if match else None


def bump(version, level):
    major, minor, patch = parse_semver(version)
    if level == "major":
        return f"{major + 1}.0.0"
    if level == "minor":
        return f"{major}.{minor + 1}.0"
    return f"{major}.{minor}.{patch + 1}"


def is_next_version(old, new):
    """True when new is exactly one major, minor or patch bump of old."""
    return new in {bump(old, level) for level in ("major", "minor", "patch")}


def bump_level(subject, body):
    """Return major, minor or patch for one commit message."""
    match = CONVENTIONAL_RE.match(subject)
    if (match and match.group("bang")) or BREAKING_FOOTER_RE.search(body or ""):
        return "major"
    if match and match.group("type").lower() == "feat":
        return "minor"
    return "patch"


def highest_level(levels):
    order = {"patch": 0, "minor": 1, "major": 2}
    return max(levels, key=order.__getitem__)


def pr_number(subject):
    match = PR_SUFFIX_RE.search(subject)
    return int(match.group(1)) if match else None


def read_file(repo, path, rev=None):
    """Return a file's text from the working tree, or from rev when given, or None if absent."""
    if rev is None:
        target = Path(repo) / path
        return target.read_text(encoding="utf-8") if target.is_file() else None
    result = subprocess.run(
        ["git", "-C", str(repo), "show", f"{rev}:{path}"], capture_output=True, text=True, encoding="utf-8"
    )
    return result.stdout if result.returncode == 0 else None


def manifest_versions(repo, rev=None):
    """Return {manifest path: version or None}."""
    versions = {}
    for path in MANIFESTS:
        text = read_file(repo, path, rev)
        try:
            data = json.loads(text) if text is not None else {}
        except ValueError:
            raise ReleaseError(f"{path} is not valid JSON") from None
        value = data.get("version") if isinstance(data, dict) else None
        versions[path] = value if isinstance(value, str) else None
    return versions


def shared_version(repo, rev=None):
    """Return the one semver all three manifests carry, or raise."""
    values = set(manifest_versions(repo, rev).values())
    if len(values) != 1:
        raise ReleaseError("the byte-stack manifests do not share one version")
    (value,) = values
    if parse_semver(value) is None:
        raise ReleaseError("the byte-stack manifest version is not MAJOR.MINOR.PATCH")
    return value


def shared_version_or_none(repo, rev):
    try:
        return shared_version(repo, rev)
    except ReleaseError:
        return None


def release_tags(repo):
    """Return [(version, tag)] for every byte-stack-v<semver> tag, highest semver first."""
    tags = []
    for name in git(repo, "tag", "--list", f"{TAG_PREFIX}*").splitlines():
        version = name[len(TAG_PREFIX):]
        if parse_semver(version) is not None:
            tags.append((version, name))
    tags.sort(key=lambda item: parse_semver(item[0]), reverse=True)
    return tags


def newest_tag(repo):
    tags = release_tags(repo)
    return tags[0] if tags else None


def tag_commit(repo, tag):
    return git(repo, "rev-list", "-n", "1", f"refs/tags/{tag}")


def commits_since(repo, base, head):
    """Return [(sha, subject, body)] oldest first: first-parent commits in base..head that change plugins/byte-stack/."""
    out = git(
        repo, "log", "--first-parent", "--reverse", "--format=%H%x1f%s%x1f%b%x1e", f"{base}..{head}", "--", PLUGIN_DIR
    )
    commits = []
    for record in out.split("\x1e"):
        record = record.strip("\n")
        if not record:
            continue
        sha, subject, body = record.split("\x1f", 2)
        commits.append((sha, subject, body))
    return commits


def find_version_commit(repo, version, head):
    """Return the newest first-parent commit at or before head whose manifests first share version."""
    for sha in git(repo, "log", "--first-parent", "--format=%H", head, "--", *MANIFESTS).splitlines():
        if shared_version_or_none(repo, sha) != version:
            continue
        parent = git(repo, "rev-parse", "--verify", "--quiet", f"{sha}^", check=False)
        if not parent or shared_version_or_none(repo, parent) != version:
            return sha
    raise ReleaseError("no commit on the first-parent history sets the manifest version")


def tag_repair_target(repo, head):
    """Return (version, sha) to tag when the manifest version has no tag, or None when it has one."""
    version = shared_version(repo, head)
    newest = newest_tag(repo)
    if newest is not None and parse_semver(newest[0]) > parse_semver(version):
        raise ReleaseError(f"the newest tag {newest[1]} is above the manifest version {version}")
    if (version, f"{TAG_PREFIX}{version}") in release_tags(repo):
        return None
    return version, find_version_commit(repo, version, head)


def plan_release(repo, head):
    """Return None when nothing to release, else a dict with current, next, level and commits."""
    current = shared_version(repo, head)
    newest = newest_tag(repo)
    if newest is None:
        raise ReleaseError("no byte-stack-v* tag exists. Run tag-repair first")
    if newest[0] != current:
        raise ReleaseError(f"the manifest version {current} does not match the newest tag {newest[1]}")
    base = tag_commit(repo, newest[1])
    if subprocess.run(["git", "-C", str(repo), "merge-base", "--is-ancestor", base, head]).returncode != 0:
        raise ReleaseError(f"tag {newest[1]} is not an ancestor of the release commit")
    commits = commits_since(repo, base, head)
    if not commits:
        return None
    entries = []
    for sha, subject, body in commits:
        number = pr_number(subject)
        if number is None:
            raise ReleaseError(f"commit {sha} changes plugins/byte-stack/ but its subject names no PR as (#N)")
        entries.append({"sha": sha, "subject": subject, "pr": number, "level": bump_level(subject, body)})
    level = highest_level([entry["level"] for entry in entries])
    return {"current": current, "next": bump(current, level), "level": level, "commits": entries}


def set_manifest_versions(repo, version):
    """Replace the single top-level version field in each manifest, keeping the rest of the text byte for byte."""
    for path in MANIFESTS:
        target = Path(repo) / path
        text = target.read_text(encoding="utf-8")
        matches = VERSION_FIELD_RE.findall(text)
        if len(matches) != 1:
            raise ReleaseError(f"{path} must hold exactly one version field")
        target.write_text(VERSION_FIELD_RE.sub(lambda m: m.group(1) + version + m.group(3), text), encoding="utf-8")


def load_updater(repo):
    spec = importlib.util.spec_from_file_location("byte_stack_update_changelog", Path(repo) / UPDATER)
    module = importlib.util.module_from_spec(spec)
    sys.dont_write_bytecode = True
    spec.loader.exec_module(module)
    return module


def changed_plugin_files(repo, sha):
    out = git(repo, "diff-tree", "--no-commit-id", "--name-only", "-r", "--no-renames", f"{sha}^", sha)
    return [path for path in out.splitlines() if path.startswith(PLUGIN_DIR)]


def add_changelog_entries(repo, version, commits):
    """Run update_changelog.py once per PR, oldest first, and prove each PR is recorded afterwards."""
    updater = load_updater(repo)
    for entry in commits:
        files = changed_plugin_files(repo, entry["sha"])
        cmd = [sys.executable, str(Path(repo) / UPDATER), str(entry["pr"]), version, f"--title={entry['subject']}"]
        cmd += ["--changelog", str(Path(repo) / CHANGELOG), "--files", *files]
        result = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8")
        if result.returncode == 1:
            raise ReleaseError(
                f"update_changelog.py exit 1 for PR #{entry['pr']}: version {version} already has 10 bullets. "
                "Release this version by hand with one bump PR whose entry combines bullets and keeps every PR number"
            )
        if result.returncode == 2:
            raise ReleaseError(
                f"update_changelog.py exit 2 for PR #{entry['pr']}: it refused the PR title or the changelog. "
                "Fix the changelog on main and rerun, or release this version by hand with one bump PR "
                "that holds a bullet for the PR"
            )
        if result.returncode != 0:
            raise ReleaseError(f"update_changelog.py exit {result.returncode} for PR #{entry['pr']}")
        _, sections = updater.parse_changelog((Path(repo) / CHANGELOG).read_text(encoding="utf-8"))
        if updater.find_recorded_pr(sections, entry["pr"]) is None:
            raise ReleaseError(f"PR #{entry['pr']} is not in the changelog after update_changelog.py ran")
    _, sections = updater.parse_changelog((Path(repo) / CHANGELOG).read_text(encoding="utf-8"))
    if sections[0][0] != version:
        raise ReleaseError(f"the changelog has no {version} entry: every PR in the release was already recorded")


def guard_diff(repo, base, head, version):
    """Raise unless base..head changes only the three manifests' version fields and adds one changelog entry."""
    allowed = set(MANIFESTS) | {CHANGELOG}
    seen = set()
    for line in git(repo, "diff", "--raw", "--no-renames", "--no-abbrev", base, head).splitlines():
        meta, _, path = line.partition("\t")
        old_mode, new_mode, _, _, status = meta.lstrip(":").split()
        if path not in allowed:
            raise ReleaseError("the bump diff changes a file other than the byte-stack manifests and the changelog")
        if status != "M" or old_mode != new_mode:
            raise ReleaseError(f"the bump diff adds, deletes or changes the mode of {path}")
        seen.add(path)
    if seen != allowed:
        raise ReleaseError("the bump diff must change all three byte-stack manifests and the changelog")
    for path in MANIFESTS:
        old_text, new_text = read_file(repo, path, base), read_file(repo, path, head)
        if len(VERSION_FIELD_RE.findall(old_text)) != 1:
            raise ReleaseError(f"{path} must hold exactly one version field at the bump base")
        # Compare text, not parsed JSON: json.loads keeps the last of two duplicate keys, which would hide a change.
        if new_text != VERSION_FIELD_RE.sub(lambda m: m.group(1) + version + m.group(3), old_text):
            raise ReleaseError(f"the bump diff changes {path} beyond setting its version field to {version}")
        try:
            data = json.loads(new_text)
        except ValueError:
            raise ReleaseError(f"{path} is not valid JSON at the bump head") from None
        if not isinstance(data, dict) or data.get("version") != version:
            raise ReleaseError(f"{path} does not carry version {version} at the bump head")
    updater = load_updater(repo)
    old_preamble, old_sections = updater.parse_changelog(read_file(repo, CHANGELOG, base))
    new_preamble, new_sections = updater.parse_changelog(read_file(repo, CHANGELOG, head))
    if new_preamble != old_preamble or new_sections[1:] != old_sections or new_sections[0][0] != version:
        raise ReleaseError(f"the changelog diff must only add a {version} entry at the top")


def write_outputs(**values):
    """Append key=value lines to $GITHUB_OUTPUT when set, and echo them."""
    path = os.environ.get("GITHUB_OUTPUT")
    lines = [f"{key}={value}" for key, value in values.items()]
    if path:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write("\n".join(lines) + "\n")
    for line in lines:
        print(line)


def gh(*args):
    result = subprocess.run(["gh", *args], capture_output=True, text=True, encoding="utf-8")
    if result.returncode != 0:
        raise ReleaseError(f"gh {args[0]} {args[1]} failed (exit {result.returncode})")
    return result.stdout.strip()


def pr_text(plan):
    version = plan["next"]
    prs = ", ".join(f"#{entry['pr']}" for entry in plan["commits"])
    title = f"chore(release): byte-stack {version}"
    body = (
        f"Releases byte-stack {version}, a {plan['level']} bump from {plan['current']}.\n\n"
        f"PRs in this release: {prs}.\n\n"
        "The release workflow opened this PR. It changes only the three byte-stack manifest versions and "
        "plugins/byte-stack/CHANGELOG.md, and the workflow merges it after its checks pass. "
        "See the auto-merge rule in CODING_STANDARDS.md.\n"
    )
    return title, body


def cmd_tag_repair(args):
    target = tag_repair_target(args.root, args.head)
    if target is None:
        print(f"Tag {TAG_PREFIX}{shared_version(args.root, args.head)} exists.")
        write_outputs(tagged="false")
        return 0
    version, sha = target
    tag = f"{TAG_PREFIX}{version}"
    git(args.root, "tag", tag, sha)
    if args.push:
        git(args.root, "push", "origin", f"refs/tags/{tag}")
    print(f"Tagged {sha} as {tag}. No bump in this run.")
    write_outputs(tagged="true", version=version)
    return 0


def cmd_prepare(args):
    plan = plan_release(args.root, args.base)
    if plan is None:
        print("No commit since the newest tag changes plugins/byte-stack/. Nothing to release.")
        write_outputs(release="false")
        return 0
    version = plan["next"]
    print(f"Next version {version} ({plan['level']} bump from {plan['current']}).")
    git(args.root, "checkout", "-B", RELEASE_BRANCH, args.base)
    set_manifest_versions(args.root, version)
    add_changelog_entries(args.root, version, plan["commits"])
    git(args.root, "add", "--", *MANIFESTS, CHANGELOG)
    title, body = pr_text(plan)
    git(args.root, "-c", f"user.name={BOT_NAME}", "-c", f"user.email={BOT_EMAIL}", "commit", "--quiet", "-m", title)
    head = git(args.root, "rev-parse", "HEAD")
    guard_diff(args.root, args.base, head, version)
    pr = ""
    if args.push:
        git(args.root, "push", "--force", "origin", f"HEAD:refs/heads/{RELEASE_BRANCH}")
        existing = gh(
            "pr", "list", "--repo", args.repo, "--head", RELEASE_BRANCH, "--base", "main", "--state", "open",
            "--json", "number", "--jq", ".[0].number // empty",
        )
        if existing:
            pr = existing
            gh("pr", "edit", pr, "--repo", args.repo, "--title", title, "--body", body)
        else:
            url = gh("pr", "create", "--repo", args.repo, "--base", "main", "--head", RELEASE_BRANCH,
                     "--title", title, "--body", body)
            pr = gh("pr", "view", url, "--repo", args.repo, "--json", "number", "--jq", ".number")
        if not PR_RE.match(pr):
            raise ReleaseError("gh returned no PR number for the bump PR")
        print(f"Bump PR #{pr} is at {head}.")
    write_outputs(release="true", version=version, head=head, pr=pr)
    return 0


def cmd_merge(args):
    guard_diff(args.root, args.base, args.head, args.version)
    view = json.loads(gh("pr", "view", args.pr, "--repo", args.repo, "--json", "headRefOid,headRefName,baseRefName,state"))
    if view != {"headRefOid": args.head, "headRefName": RELEASE_BRANCH, "baseRefName": "main", "state": "OPEN"}:
        raise ReleaseError(f"PR #{args.pr} is not the open bump PR at the checked head")
    remote_main = git(args.root, "ls-remote", "origin", "refs/heads/main").split("\t", 1)[0]
    if remote_main != args.base:
        raise ReleaseError("main moved after the bump was computed. The next run recomputes it; the PR stays open")
    gh("pr", "merge", args.pr, "--repo", args.repo, "--squash", "--match-head-commit", args.head,
       "--subject", f"chore(release): byte-stack {args.version} (#{args.pr})")
    merge_sha = gh("pr", "view", args.pr, "--repo", args.repo, "--json", "mergeCommit", "--jq", ".mergeCommit.oid")
    if not SHA_RE.match(merge_sha):
        raise ReleaseError(f"gh returned no merge commit for PR #{args.pr}")
    git(args.root, "fetch", "--quiet", "origin", "main")
    if git(args.root, "rev-parse", f"{merge_sha}^") != args.base or shared_version(args.root, merge_sha) != args.version:
        raise ReleaseError(f"the merge commit of PR #{args.pr} is not the bump on top of the computed commit")
    tag = f"{TAG_PREFIX}{args.version}"
    git(args.root, "tag", tag, merge_sha)
    git(args.root, "push", "origin", f"refs/tags/{tag}")
    print(f"Merged PR #{args.pr} and tagged {merge_sha} as {tag}.")
    return 0


class Parser(argparse.ArgumentParser):
    def error(self, message):
        print("byte_stack_release: invalid or missing arguments. Run with --help for usage.", file=sys.stderr)
        sys.exit(2)


def checked(pattern, role):
    def convert(value):
        if not pattern.match(value):
            raise argparse.ArgumentTypeError(role)
        return value
    return convert


def parse_args(argv):
    parser = Parser(prog="byte_stack_release", description="Release byte-stack from main.")
    parser.add_argument("--root", default=".", help="Repository checkout (default: current directory).")
    sub = parser.add_subparsers(dest="command", required=True)

    repair = sub.add_parser("tag-repair", help="Tag the manifest version when it has no tag.")
    repair.add_argument("--head", required=True, type=checked(SHA_RE, "--head"), help="Commit on main to inspect.")
    repair.add_argument("--push", action="store_true", help="Push the new tag to origin.")

    prepare = sub.add_parser("prepare", help="Build the release branch and open or update the bump PR.")
    prepare.add_argument("--base", required=True, type=checked(SHA_RE, "--base"), help="Commit on main to release.")
    prepare.add_argument("--repo", type=checked(REPO_RE, "--repo"), help="OWNER/NAME for gh (needed with --push).")
    prepare.add_argument("--push", action="store_true", help="Force-push the branch and open or update the PR.")

    merge = sub.add_parser("merge", help="Check, merge and tag the bump PR.")
    merge.add_argument("--base", required=True, type=checked(SHA_RE, "--base"), help="Commit the bump was built on.")
    merge.add_argument("--head", required=True, type=checked(SHA_RE, "--head"), help="Bump PR head commit.")
    merge.add_argument("--version", required=True, type=checked(SEMVER_RE, "--version"), help="Release version.")
    merge.add_argument("--pr", required=True, type=checked(PR_RE, "--pr"), help="Bump PR number.")
    merge.add_argument("--repo", required=True, type=checked(REPO_RE, "--repo"), help="OWNER/NAME for gh.")

    args = parser.parse_args(argv)
    if args.command == "prepare" and args.push and not args.repo:
        parser.error("--push needs --repo")
    return args


def main(argv=None):
    args = parse_args(argv)
    handler = {"tag-repair": cmd_tag_repair, "prepare": cmd_prepare, "merge": cmd_merge}[args.command]
    try:
        return handler(args)
    except ReleaseError as err:
        print(f"byte_stack_release: {err}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
