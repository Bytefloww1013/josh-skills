#!/usr/bin/env python3
"""Release byte-stack from main: tag repair, bump PR, diff guard, merge and tag.

The release workflow (.github/workflows/byte-stack-release.yml) runs one
subcommand per step:

  tag-repair  Tag the commit that set the manifests' version when that version
              has no byte-stack-v<version> tag yet, and refuse an existing tag
              on any other commit. It tags only a commit whose changelog opens
              with that version's entry and records every plugin PR since the
              previous tag. The version must match the planned bump. A bump
              squash must also pass the diff guard. With --push, publish
              the tag if origin lacks it, even if the tag exists locally.
              Writes tagged=true|false.
  prepare     Compute the next version from the Conventional Commits since the
              newest tag that change plugins/byte-stack/, build the release
              branch (three manifest versions and one changelog entry inserted
              into the old changelog bytes), and with --push force-push it and
              open or update the bump PR the release workflow opened.
              Writes release, version, head and pr.
  merge       Check the bump PR's diff and author, check that main has not
              moved, squash-merge the PR with --match-head-commit and a
              Release-Base trailer, then tag and push the squash commit.

If main moves between the last check and the squash, the squash still lands
and gets its tag: GitHub's merge pins only the PR head. That tag then holds
plugin commits its changelog entry leaves out. Its Release-Base trailer names
the commit the bump was computed from, and the next prepare also releases the
plugin commits between that commit and the squash commit's parent.

Errors print fixed text. They name a PR by number, a commit by SHA and a file
by its repository path, and never echo a commit subject or PR title.

Exit codes: 0 success, 1 release error (the run fails; before the squash the
PR stays open, after it the version stays untagged until tag-repair accepts
it), 2 invalid arguments.
"""
import argparse
import functools
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

PLUGIN_DIR = "plugins/byte-stack/"
MANIFESTS = (
    "plugins/byte-stack/.claude-plugin/plugin.json",
    "plugins/byte-stack/.codex-plugin/plugin.json",
    "plugins/byte-stack/.antigravity-plugin/plugin.json",
)
CHANGELOG = "plugins/byte-stack/CHANGELOG.md"
SOURCE = Path(__file__).resolve().parents[2]
# Builds byte-stack-changelog in SOURCE.
BUILD_UPDATER = ["cargo", "build", "--locked", "--quiet", "--package", "byte-stack-release", "--message-format=json"]
MAX_BULLETS = 10  # the most that byte-stack-changelog accepts for one version
TAG_PREFIX = "byte-stack-v"
RELEASE_BRANCH = "release/byte-stack"
BOT_LOGIN = "app/github-actions"  # how gh pr list and gh pr view print the GITHUB_TOKEN author
BOT_NAME = "github-actions[bot]"
BOT_EMAIL = "41898282+github-actions[bot]@users.noreply.github.com"

SEMVER_RE = re.compile(r"^(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})\Z")
SHA_RE = re.compile(r"^[0-9a-f]{40}\Z")
PR_RE = re.compile(r"^[1-9][0-9]{0,9}\Z")
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\Z")
CONVENTIONAL_RE = re.compile(r"^(?P<type>[A-Za-z]+)(?:\([^)]*\))?(?P<bang>!)?:\s")
BREAKING_TOKENS = ("BREAKING CHANGE:", "BREAKING-CHANGE:")
RELEASE_BASE_RE = re.compile(r"^Release-Base: ([0-9a-f]{40})$", re.MULTILINE)
PR_SUFFIX_RE = re.compile(r"\(#([1-9][0-9]{0,9})\)\s*\Z")
VERSION_FIELD_RE = re.compile(rb'^(\s*"version"\s*:\s*")([^"]*)(")', re.MULTILINE)
TEXT = {"text": True, "encoding": "utf-8"}
PR_FIELDS = "number,author,headRefName,baseRefName,isCrossRepository,headRepositoryOwner,headRepository"


class ReleaseError(Exception):
    """A release step failed. The message is fixed text."""


def git(repo, *args, check=True, raw=False):
    """Run git in repo and return stdout without the trailing newline, as bytes when raw is set."""
    result = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, **({} if raw else TEXT))
    if check and result.returncode != 0:
        raise ReleaseError(f"git {args[0]} failed (exit {result.returncode})")
    return result.stdout if raw else result.stdout.rstrip("\n")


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
    """Return major, minor or patch for one commit message.

    A `!` before the subject's colon or any body line that starts with a breaking token gives major. The body
    is not parsed into footers: a token anywhere at the start of a line counts, inside a squash list or a list
    of examples too. A body that quotes the token as an example at the start of a line releases a major
    version it did not need. A footer scan that guesses where the footer starts can miss a real break instead.
    """
    match = CONVENTIONAL_RE.match(subject)
    breaking = any(line.startswith(BREAKING_TOKENS) for line in (body or "").splitlines())
    if breaking or (match and match.group("bang")):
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


def read_bytes(repo, path, rev=None):
    """Return a file's bytes from the working tree, or the blob at rev when given, or None if absent."""
    if rev is None:
        target = Path(repo) / path
        return target.read_bytes() if target.is_file() else None
    result = subprocess.run(["git", "-C", str(repo), "cat-file", "blob", f"{rev}:{path}"], capture_output=True)
    return result.stdout if result.returncode == 0 else None


def manifest_versions(repo, rev=None):
    """Return {manifest path: version or None}."""
    versions = {}
    for path in MANIFESTS:
        data = read_bytes(repo, path, rev)
        try:
            data = json.loads(data.decode("utf-8")) if data is not None else {}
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


def verified_tag_commit(repo, version, head):
    """Return the commit of tag byte-stack-v<version>, and raise unless it is the commit that set version."""
    tag = f"{TAG_PREFIX}{version}"
    sha = tag_commit(repo, tag)
    if sha != find_version_commit(repo, version, head):
        raise ReleaseError(
            f"tag {tag} is not the commit that set version {version} on the first-parent history of {head}. "
            "The release leaves the tag as it is: check it and move or delete it by hand"
        )
    return sha


def tag_repair_target(repo, head):
    """Return (version, sha) to tag when the manifest version has no tag, or None when it has a verified one."""
    version = shared_version(repo, head)
    newest = newest_tag(repo)
    if newest is not None and parse_semver(newest[0]) > parse_semver(version):
        raise ReleaseError(f"the newest tag {newest[1]} is above the manifest version {version}")
    if (version, f"{TAG_PREFIX}{version}") in release_tags(repo):
        verified_tag_commit(repo, version, head)
        return None
    sha = find_version_commit(repo, version, head)
    check_untagged_release(repo, version, sha)
    return version, sha


def check_untagged_release(repo, version, sha):
    """Raise unless sha, the commit that set version, holds a release that tag-repair may tag.

    Its changelog must open with the version entry. A release squash must pass the diff guard against its parent,
    as it would before the merge step tags it. Every plugin PR since the previous tag must be recorded, except
    the commits that landed while a release squash merged. The next release covers those.
    """
    data = read_bytes(repo, CHANGELOG, sha)
    sections = parse_changelog(data, sha) if data is not None else []
    if not sections or sections[0]["version"] != version:
        raise ReleaseError(
            f"commit {sha} sets version {version} but has no {version} entry at the top of {CHANGELOG}. "
            f"Tag repair leaves {version} untagged. Check the commit, then tag {sha} as {TAG_PREFIX}{version} by hand"
        )
    if git(repo, "log", "-1", "--format=%s", sha).startswith(release_subject_prefix(version)):
        guard_diff(repo, f"{sha}^", sha, version)
    previous = newest_tag(repo)
    if previous is None:
        return
    previous_sha = verified_tag_commit(repo, previous[0], sha)
    end = release_base(repo, version, sha) or git(repo, "rev-parse", f"{sha}^")
    plan = plan_since_tag(repo, previous[0], previous_sha, end)
    if plan is None or version != plan["next"]:
        reason = (f"no commit since tag {previous[1]} changes plugins/byte-stack/" if plan is None
                  else f"the commits since tag {previous[1]} call for {plan['next']}")
        raise ReleaseError(
            f"commit {sha} sets version {version}, but {reason}. Tag repair leaves {version} untagged. "
            f"Check the commit, then tag {sha} as {TAG_PREFIX}{version} by hand"
        )
    for entry in plan["commits"]:
        number = entry["pr"]
        if not records(sections, number):
            raise ReleaseError(
                f"the {version} changelog at {sha} does not record PR #{number}, which changed plugins/byte-stack/ "
                f"after tag {previous[1]}. Tag repair leaves {version} untagged. "
                f"Check the commit, then tag {sha} as {TAG_PREFIX}{version} by hand"
            )


def is_ancestor(repo, ancestor, descendant):
    return subprocess.run(["git", "-C", str(repo), "merge-base", "--is-ancestor", ancestor, descendant]).returncode == 0


def release_subject_prefix(version):
    return f"chore(release): byte-stack {version} (#"


def release_base(repo, version, sha):
    """Return the Release-Base trailer of the release squash for version at sha, or None when sha is not one."""
    message = git(repo, "log", "-1", "--format=%B", sha)
    match = RELEASE_BASE_RE.search(message)
    if not match or not message.startswith(release_subject_prefix(version)):
        return None
    if not is_ancestor(repo, match.group(1), f"{sha}^"):
        raise ReleaseError(f"the Release-Base of the {version} release commit is not an ancestor of that commit")
    return match.group(1)


def missed_commits(repo, version, tag_sha):
    """Return the plugin commits that reached main while the squash for version was merging, oldest first.

    The squash commit's Release-Base trailer names the main commit the bump was computed from. When the
    squash landed on a later main, the commits between that commit and the squash's parent are in no release.
    """
    computed = release_base(repo, version, tag_sha)
    if computed is None:
        return []
    return commits_since(repo, computed, git(repo, "rev-parse", f"{tag_sha}^"))


def plan_release(repo, head):
    """Return None when nothing to release, else a dict with current, next, level and commits."""
    current = shared_version(repo, head)
    newest = newest_tag(repo)
    if newest is None:
        raise ReleaseError("no byte-stack-v* tag exists. Run tag-repair first")
    if newest[0] != current:
        raise ReleaseError(f"the manifest version {current} does not match the newest tag {newest[1]}")
    base = verified_tag_commit(repo, current, head)
    return plan_since_tag(repo, current, base, head)


def plan_since_tag(repo, current, base, head):
    """Plan the release through head, including commits missed by the release at base."""
    commits = missed_commits(repo, current, base) + commits_since(repo, base, head)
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


def with_version(data, path, version):
    """Return manifest bytes with the single version field set to version and every other byte kept."""
    if len(VERSION_FIELD_RE.findall(data)) != 1:
        raise ReleaseError(f"{path} must hold exactly one version field")
    return VERSION_FIELD_RE.sub(lambda m: m.group(1) + version.encode("ascii") + m.group(3), data)


def set_manifest_versions(repo, version):
    for path in MANIFESTS:
        target = Path(repo) / path
        target.write_bytes(with_version(target.read_bytes(), path, version))


def first_entry_offset(data):
    """Return the byte offset of the first version heading in the changelog."""
    if data.startswith(b"## "):
        return 0
    index = data.find(b"\n## ")
    if index < 0:
        raise ReleaseError(f"{CHANGELOG} has no version heading")
    return index + 1


def entry_bytes(version, bullets):
    """Return one changelog entry in the form byte-stack-changelog renders it, ending in a blank line."""
    return f"## {version}\n\n{chr(10).join(bullets)}\n\n".encode("utf-8")


@functools.cache
def updater():
    """Build byte-stack-changelog from the checkout that holds this script, and return its path."""
    try:
        result = subprocess.run(BUILD_UPDATER, cwd=SOURCE, stdout=subprocess.PIPE, **TEXT)
    except OSError:
        raise ReleaseError("cargo did not start. It builds the changelog updater") from None
    messages = [json.loads(line) for line in result.stdout.splitlines() if line.startswith("{")]
    built = [message["executable"] for message in messages
             if message.get("executable") and Path(message["executable"]).name == "byte-stack-changelog"]
    if result.returncode != 0 or len(built) != 1:
        raise ReleaseError(f"cargo did not build the changelog updater (exit {result.returncode})")
    return built[0]


def changelog_sections(data):
    """Return the version sections of changelog bytes, newest first, or None when the changelog is not valid.

    Each section has its version and bullets, and each bullet its line, its sentence and its prs as strings.
    """
    result = subprocess.run([updater(), "parse"], input=data, capture_output=True)
    return json.loads(result.stdout)["sections"] if result.returncode == 0 else None


def parse_changelog(data, rev):
    sections = changelog_sections(data)
    if sections is None:
        raise ReleaseError(f"{CHANGELOG} at {rev} is not a valid changelog")
    return sections


def records(sections, number):
    """True when a bullet in sections names PR number."""
    return any(str(number) in bullet["prs"] for section in sections for bullet in section["bullets"])


def changed_plugin_files(repo, sha):
    """Return the paths under plugins/byte-stack/ that sha changes.

    -z keeps git from quoting a path. The raw bytes are filtered by the byte prefix and only matches are decoded
    with os.fsdecode, so a path that is not UTF-8 reaches the updater's arguments unchanged. Paths are never
    printed.
    """
    out = git(repo, "diff-tree", "--no-commit-id", "--name-only", "-r", "--no-renames", "-z", f"{sha}^", sha, raw=True)
    prefix = os.fsencode(PLUGIN_DIR)
    return [os.fsdecode(path) for path in out.split(b"\0") if path.startswith(prefix)]


def updater_sentence(repo, version, entry, old):
    """Return the sentence byte-stack-changelog writes for one PR, or None when it writes none.

    The updater gets the PR's original subject and runs on a scratch copy of the old changelog, so its exit
    code, its bullet cap and its output never touch the release branch.
    """
    with tempfile.TemporaryDirectory() as scratch:
        path = Path(scratch) / "CHANGELOG.md"
        path.write_bytes(old)
        cmd = [updater(), str(entry["pr"]), version, f"--title={entry['subject']}"]
        cmd += ["--changelog", str(path), "--files", *changed_plugin_files(repo, entry["sha"])]
        if subprocess.run(cmd, capture_output=True).returncode != 0:
            return None
        sections = changelog_sections(path.read_bytes())
    if not sections or sections[0]["version"] != version or len(sections[0]["bullets"]) != 1:
        return None
    return sections[0]["bullets"][0]["sentence"] if records(sections[:1], entry["pr"]) else None


def checked_bullet(version, sentence, numbers):
    """Return the bullet for PRs numbers: sentence when byte-stack-changelog accepts the bullet in a
    changelog, else a fixed sentence that names the PRs. sentence is None when the updater wrote none.

    This is the one fallback for every bullet, a PR's own or a shared one, so no title can stop a release.
    """
    marker = " ".join(f"#{number}" for number in numbers)
    if sentence is not None:
        bullet = f"- {sentence} <!-- {marker} -->"
        sections = changelog_sections(f"# Changelog\n\nIntro.\n\n## {version}\n\n{bullet}\n".encode("utf-8"))
        if sections and [found["line"] for section in sections for found in section["bullets"]] == [bullet]:
            return bullet
    if len(numbers) == 1:
        print(f"PR {marker}: byte-stack-changelog wrote no valid bullet for its title, so the bullet names the PR.")
        return f"- See PR {marker} for this change. <!-- {marker} -->"
    print(f"PRs {marker}: their joined titles do not form a valid bullet, so the shared bullet names the PRs.")
    return f"- See PRs {', '.join(marker.split())} for these changes. <!-- {marker} -->"


def lower_first(text):
    """Lowercase the first letter of a sentence that follows a semicolon, unless its first word looks like PR or
    an acronym."""
    word = text.split(" ", 1)[0]
    return text if word[1:] != word[1:].lower() else text[0].lower() + text[1:]


def add_changelog_entries(repo, version, commits):
    """Add one entry for version holding a bullet per PR, and keep every byte of the old changelog.

    byte-stack-changelog runs once for every pending PR, oldest first, and writes its sentence. The entry is
    inserted into the old bytes before the first version heading. An entry holds at most MAX_BULLETS bullets.
    Past that, the newest PRs share the top bullet: their sentences joined with semicolons, and every PR number
    in its comment. Every bullet passes checked_bullet, which names the PRs when the updater wrote no sentence
    or the parser refuses the bullet.
    """
    path = Path(repo) / CHANGELOG
    old = path.read_bytes()
    old_sections = parse_changelog(old, "the bump base")
    top = old_sections[0]["version"]
    if top == version:
        raise ReleaseError(f"the changelog already has a {version} entry")
    if parse_semver(top) > parse_semver(version):
        raise ReleaseError(f"the changelog's newest entry {top} is above version {version}. Fix it on main and rerun")
    pending, seen = [], set()
    for entry in commits:
        if entry["pr"] not in seen and not records(old_sections, entry["pr"]):
            seen.add(entry["pr"])
            pending.append(entry)
    if not pending:
        raise ReleaseError(f"the changelog has no {version} entry: every PR in the release was already recorded")
    written = [(updater_sentence(repo, version, entry, old), [entry["pr"]]) for entry in pending]
    if len(written) > MAX_BULLETS:
        written, shared = written[:MAX_BULLETS - 1], written[MAX_BULLETS - 1:][::-1]
        sentences = [sentence for sentence, _ in shared]
        joined = None
        if None not in sentences:
            joined = "; ".join([sentences[0][:-1], *(lower_first(text[:-1]) for text in sentences[1:])]) + "."
        written.append((joined, [number for _, numbers in shared for number in numbers]))
    bullets = [checked_bullet(version, sentence, numbers) for sentence, numbers in reversed(written)]
    cut = first_entry_offset(old)
    new = old[:cut] + entry_bytes(version, bullets) + old[cut:]
    sections = parse_changelog(new, "the release branch")
    for entry in pending:
        if not records(sections[:1], entry["pr"]):
            raise ReleaseError(f"the {version} entry does not record PR #{entry['pr']}")
    path.write_bytes(new)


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
    # Compare blob bytes, not text or parsed JSON: text reads translate line endings, and json.loads keeps
    # the last of two duplicate keys, so either would hide a change.
    for path in MANIFESTS:
        old, new = read_bytes(repo, path, base), read_bytes(repo, path, head)
        if len(VERSION_FIELD_RE.findall(old)) != 1:
            raise ReleaseError(f"{path} must hold exactly one version field at the bump base")
        if new != with_version(old, path, version):
            raise ReleaseError(f"the bump diff changes {path} beyond setting its version field to {version}")
        try:
            data = json.loads(new.decode("utf-8"))
        except ValueError:
            raise ReleaseError(f"{path} is not valid JSON at the bump head") from None
        if not isinstance(data, dict) or data.get("version") != version:
            raise ReleaseError(f"{path} does not carry version {version} at the bump head")
    old, new = read_bytes(repo, CHANGELOG, base), read_bytes(repo, CHANGELOG, head)
    entry = parse_changelog(new, "the bump head")[0]
    lines = [bullet["line"] for bullet in entry["bullets"]]
    cut = first_entry_offset(old)
    if entry["version"] != version or new != old[:cut] + entry_bytes(version, lines) + old[cut:]:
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


def gh_json(*args):
    try:
        return json.loads(gh(*args))
    except ValueError:
        raise ReleaseError(f"gh {args[0]} {args[1]} printed no JSON") from None


def is_release_pr(pr, repo):
    """True when the release workflow opened pr from release/byte-stack in repo itself, against main."""
    owner, name = repo.lower().split("/")
    author = pr.get("author") or {}
    head_owner = (pr.get("headRepositoryOwner") or {}).get("login") or ""
    head_name = (pr.get("headRepository") or {}).get("name") or ""
    return (
        author.get("login") == BOT_LOGIN
        and author.get("is_bot") is True
        and pr.get("isCrossRepository") is False
        and head_owner.lower() == owner
        and head_name.lower() == name
        and pr.get("headRefName") == RELEASE_BRANCH
        and pr.get("baseRefName") == "main"
    )


def find_release_pr(repo):
    """Return the number of the open bump PR the workflow opened, or None; refuse a same-repo PR anyone else opened.

    gh pr list --head matches the branch name in any repository, so a fork's PR can share it.
    """
    candidates = gh_json(
        "pr", "list", "--repo", repo, "--head", RELEASE_BRANCH, "--base", "main", "--state", "open", "--json", PR_FIELDS,
    )
    if not isinstance(candidates, list):
        raise ReleaseError("gh pr list printed no list")
    ours = []
    for pr in candidates:
        number = pr.get("number")
        if not isinstance(number, int) or not PR_RE.match(str(number)):
            raise ReleaseError("gh pr list printed a PR without a number")
        if is_release_pr(pr, repo):
            ours.append(number)
        elif pr.get("isCrossRepository") is False:
            raise ReleaseError(
                f"PR #{number} is open from {RELEASE_BRANCH} but the release workflow did not open it. "
                "Close it, then rerun the release workflow"
            )
    if len(ours) > 1:
        raise ReleaseError(f"more than one bump PR is open from {RELEASE_BRANCH}")
    return str(ours[0]) if ours else None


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


def push_missing_tag(repo, tag):
    """Push a missing tag and refuse to replace a tag on another commit."""
    ref = f"refs/tags/{tag}"
    peeled = f"{ref}^{{}}"
    output = git(repo, "ls-remote", "--tags", "origin", ref, peeled)
    refs = {}
    for line in output.splitlines():
        sha, name = line.split("\t")
        refs[name] = sha
    remote = refs.get(peeled, refs.get(ref))
    if remote is None:
        git(repo, "push", "origin", ref)
        print(f"Pushed {tag} to origin.")
    elif remote != tag_commit(repo, tag):
        raise ReleaseError(f"tag {tag} on origin points to a different commit")
    else:
        print(f"Tag {tag} exists on origin.")


def cmd_tag_repair(args):
    target = tag_repair_target(args.root, args.head)
    version, sha = target or (shared_version(args.root, args.head), None)
    tag = f"{TAG_PREFIX}{version}"
    if sha is not None:
        git(args.root, "tag", tag, sha)
        print(f"Tagged {sha} as {tag}.")
    elif not args.push:
        print(f"Tag {tag} exists.")
    if args.push:
        push_missing_tag(args.root, tag)
    if sha is None:
        write_outputs(tagged="false")
    else:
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
        pr = find_release_pr(args.repo)
        git(args.root, "push", "--force", "origin", f"HEAD:refs/heads/{RELEASE_BRANCH}")
        if pr:
            gh("pr", "edit", pr, "--repo", args.repo, "--title", title, "--body", body)
        else:
            url = gh("pr", "create", "--repo", args.repo, "--base", "main", "--head", RELEASE_BRANCH,
                     "--title", title, "--body", body)
            created = gh_json("pr", "view", url, "--repo", args.repo, "--json", PR_FIELDS)
            if not isinstance(created, dict) or not is_release_pr(created, args.repo):
                raise ReleaseError("the PR gh created is not a bump PR from the release workflow")
            pr = str(created.get("number"))
        if not PR_RE.match(pr):
            raise ReleaseError("gh returned no PR number for the bump PR")
        print(f"Bump PR #{pr} is at {head}.")
    write_outputs(release="true", version=version, head=head, pr=pr)
    return 0


def cmd_merge(args):
    guard_diff(args.root, args.base, args.head, args.version)
    view = gh_json("pr", "view", args.pr, "--repo", args.repo, "--json", f"{PR_FIELDS},headRefOid,state")
    if not (
        isinstance(view, dict) and is_release_pr(view, args.repo) and str(view.get("number")) == args.pr
        and view.get("headRefOid") == args.head and view.get("state") == "OPEN"
    ):
        raise ReleaseError(f"PR #{args.pr} is not the open bump PR at the checked head")
    remote_main = git(args.root, "ls-remote", "origin", "refs/heads/main").split("\t", 1)[0]
    if remote_main != args.base:
        raise ReleaseError(
            "main moved after the bump was computed. The run for the newer push recomputes it; the PR stays open"
        )
    # GitHub pins only the PR head here, so main can still move before the squash lands. The trailer lets the
    # next prepare find the commits that landed in between (missed_commits).
    gh("pr", "merge", args.pr, "--repo", args.repo, "--squash", "--match-head-commit", args.head,
       "--subject", f"chore(release): byte-stack {args.version} (#{args.pr})", "--body", f"Release-Base: {args.base}")
    merged = gh_json("pr", "view", args.pr, "--repo", args.repo, "--json", "mergeCommit")
    merge_sha = ((merged.get("mergeCommit") if isinstance(merged, dict) else None) or {}).get("oid") or ""
    if not SHA_RE.match(merge_sha):
        raise ReleaseError(f"gh returned no merge commit for PR #{args.pr}")
    git(args.root, "fetch", "--quiet", "origin", "main")
    parent = git(args.root, "rev-parse", f"{merge_sha}^")
    if not is_ancestor(args.root, args.base, parent) or not is_ancestor(args.root, merge_sha, "FETCH_HEAD"):
        raise ReleaseError(f"the merge commit of PR #{args.pr} is not on main after the computed commit")
    guard_diff(args.root, parent, merge_sha, args.version)
    tag = f"{TAG_PREFIX}{args.version}"
    git(args.root, "tag", tag, merge_sha)
    git(args.root, "push", "origin", f"refs/tags/{tag}")
    print(f"Merged PR #{args.pr} and tagged {merge_sha} as {tag}.")
    if parent != args.base:
        print(f"main moved during the merge. The next release also covers plugin commits after {args.base}.")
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
    repair.add_argument("--push", action="store_true", help="Push the tag if origin lacks it.")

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
    # Git sets these for its own hooks, where they would point git and gh at another repository than --root.
    for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY"):
        os.environ.pop(name, None)
    handler = {"tag-repair": cmd_tag_repair, "prepare": cmd_prepare, "merge": cmd_merge}[args.command]
    try:
        return handler(args)
    except ReleaseError as err:
        print(f"byte_stack_release: {err}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
