#!/usr/bin/env python3
"""Update plugins/byte-stack/CHANGELOG.md from a merged pull request.

Usage:
  python3 plugins/byte-stack/scripts/update_changelog.py <pr> <version> [options]

By default, the script reads PR metadata with `gh pr view <pr> --json title,files,mergedAt,state`.
Pass `--title` (and optionally `--files` and `--state`) to run offline without calling `gh`.

Exit codes:
  0  Changelog updated, unchanged (already recorded), or PR skipped (unmerged or outside plugins/byte-stack/).
  1  Target version already has 10 bullets. Combine related bullets before adding another PR.
  2  Invalid arguments, malformed PR metadata, unreadable or malformed changelog, or gh failure.
"""
import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

DEFAULT_CHANGELOG = Path(__file__).resolve().parents[1] / "CHANGELOG.md"
DEFAULT_HEADER = "# Changelog\n\nEach version lists user-visible changes to Byte Stack, newest first.\n"
TARGET_PREFIX = "plugins/byte-stack/"
MAX_BULLETS = 10

PR_NUMBER_RE = re.compile(r"^[1-9][0-9]*\Z")
SEMVER_RE = re.compile(r"^(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\Z")
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\Z")
PR_MARKER_RE = re.compile(r"\s+<!--\s*#([1-9][0-9]*)\s*-->\Z")
TRAILING_PR_SUFFIX_RE = re.compile(r"\s*\(#[0-9]+\)\Z")
CONVENTIONAL_RE = re.compile(r"^(?P<type>[A-Za-z]+)(?:\([^)]+\))?(?P<breaking>!)?:\s*(?P<subject>.*)\Z")
LINK_RE = re.compile(r"https?://|\[[^\]]+\]\([^)]*\)|\[[^\]]+\]\[[^\]]*\]|<https?://[^>]+>", re.IGNORECASE)
MULTI_SENTENCE_RE = re.compile(r"[.!?]\s+\S")

VALID_STATES = frozenset({"MERGED", "OPEN", "CLOSED"})

TYPE_VERBS = {
    "feat": "Adds",
    "fix": "Fixes",
    "docs": "Documents",
    "refactor": "Refactors",
    "perf": "Improves",
    "test": "Tests",
    "revert": "Reverts",
    "chore": "Updates",
    "ci": "Updates",
    "build": "Updates",
    "style": "Updates",
}

IRREGULAR_VERBS = {
    "be": "is",
    "do": "does",
    "go": "goes",
    "have": "has",
}

IMPERATIVE_VERBS = frozenset({
    "accept", "add", "align", "allow", "append", "apply", "archive", "audit", "avoid",
    "batch", "be", "block", "build", "bump",
    "cache", "call", "cap", "capture", "carry", "check", "clarify", "clean", "clear",
    "close", "combine", "compare", "compile", "compress", "configure", "connect",
    "constrain", "convert", "copy", "count", "create", "cut",
    "decode", "decrypt", "deduplicate", "default", "defer", "define", "delegate",
    "delete", "deny", "deploy", "detect", "disable", "disallow", "discover", "dispatch",
    "display", "do", "document", "downgrade", "drop",
    "edit", "emit", "enable", "encode", "encrypt", "enforce", "ensure", "escape",
    "exclude", "execute", "expand", "export", "expose", "extend", "extract",
    "fail", "fetch", "filter", "find", "fix", "flag", "flatten", "flush", "fold",
    "forbid", "force", "format", "forward", "freeze",
    "gate", "generate", "get", "go", "grant", "group", "guard",
    "handle", "hash", "have", "hide", "hold",
    "ignore", "import", "improve", "include", "index", "init", "initialize", "inline",
    "insert", "inspect", "install", "invert", "invoke", "isolate",
    "join",
    "keep", "kill",
    "label", "limit", "link", "list", "load", "lock", "log", "lower",
    "make", "map", "mark", "mask", "match", "measure", "merge", "migrate", "move",
    "name", "narrow", "normalize", "notify",
    "omit", "open", "optimize", "order", "output", "override",
    "pack", "parse", "pass", "patch", "pause", "permit", "pin", "plan", "point",
    "poll", "populate", "post", "prepend", "preserve", "prevent", "print", "probe",
    "process", "protect", "prune", "publish", "pull", "purge", "push",
    "query", "queue", "quote",
    "raise", "read", "rebase", "record", "recover", "redact", "redirect", "reduce",
    "refactor", "refresh", "register", "reject", "release", "reload", "remove",
    "rename", "render", "reopen", "reorder", "repair", "replace", "report", "require",
    "reset", "resolve", "restore", "restrict", "resume", "retain", "retry", "return",
    "revert", "review", "revoke", "rewrite", "route", "run",
    "sanitize", "save", "scale", "scan", "schedule", "scope", "scrub", "search",
    "select", "send", "separate", "serialize", "serve", "set", "share", "shift",
    "ship", "shorten", "show", "shrink", "sign", "simplify", "skip", "sort", "spawn",
    "split", "start", "stop", "store", "stream", "strip", "support", "suppress",
    "swap", "switch", "sync",
    "tag", "test", "throttle", "tighten", "toggle", "track", "transform", "trim", "try",
    "unblock", "undo", "unify", "uninstall", "unlink", "unlock", "unpack", "unpin",
    "unregister", "unset", "unwrap", "update", "upgrade", "upload", "use",
    "validate", "verify",
    "wait", "warn", "watch", "widen", "wire", "wrap", "write",
})


class InputError(Exception):
    """Invalid caller input, malformed metadata, or external tool failure (exit 2)."""


class LimitError(Exception):
    """Target version already holds the maximum number of bullets (exit 1)."""


def conjugate_third_person(verb):
    """Return the capitalized third-person singular present form of a base verb."""
    lower = verb.lower()
    if lower in IRREGULAR_VERBS:
        form = IRREGULAR_VERBS[lower]
    elif lower.endswith(("ch", "sh", "s", "x", "z", "o")):
        form = lower + "es"
    elif len(lower) >= 2 and lower.endswith("y") and lower[-2] not in "aeiou":
        form = lower[:-1] + "ies"
    else:
        form = lower + "s"
    return form[0].upper() + form[1:]


THIRD_PERSON_VERBS = frozenset(conjugate_third_person(v).lower() for v in IMPERATIVE_VERBS)


def has_control_chars(text):
    """Return True if text contains any ASCII control character (including newlines or tabs)."""
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in text)


def lowercase_lead_word(text):
    """Lowercase an ordinary capitalized leading word while preserving acronyms and code tokens."""
    first, sep, rest = text.partition(" ")
    if len(first) > 1 and first[0].isupper() and first[1:].islower():
        return first.lower() + sep + rest
    return text


def title_to_sentence(title):
    """Convert a PR title into one plain sentence with no links."""
    if not isinstance(title, str) or has_control_chars(title):
        raise InputError("PR title must be a single line of plain text")
    cleaned = title.strip()
    if not cleaned:
        raise InputError("PR title must not be empty")
    if "<!--" in cleaned or "-->" in cleaned:
        raise InputError("PR title must not contain HTML comments")

    cc_type = None
    subject = cleaned
    match = CONVENTIONAL_RE.match(cleaned)
    if match:
        cc_type = match.group("type").lower()
        subject = match.group("subject").strip()

    subject = TRAILING_PR_SUFFIX_RE.sub("", subject).strip()
    if subject.endswith("."):
        subject = subject[:-1].strip()
    if not subject or subject[-1] in ".!?":
        raise InputError("PR title must produce one plain sentence with no links")

    first, sep, rest = subject.partition(" ")
    first_lower = first.lower()
    if first_lower in IMPERATIVE_VERBS:
        lead = conjugate_third_person(first_lower)
        sentence = f"{lead}{sep}{rest}"
    elif first_lower in THIRD_PERSON_VERBS:
        lead = first[0].upper() + first[1:]
        sentence = f"{lead}{sep}{rest}"
    elif cc_type is not None:
        prefix = TYPE_VERBS.get(cc_type, "Updates")
        sentence = f"{prefix} {lowercase_lead_word(subject)}"
    else:
        sentence = subject[0].upper() + subject[1:]

    sentence = sentence + "."

    if LINK_RE.search(sentence) or MULTI_SENTENCE_RE.search(sentence):
        raise InputError("PR title must produce one plain sentence with no links")
    if not any(ch.isalnum() for ch in sentence):
        raise InputError("PR title must produce one plain sentence with no links")
    return sentence


def parse_changelog(text):
    """Parse CHANGELOG.md into (preamble, [(version, [bullet_lines])])."""
    if not text.strip():
        return DEFAULT_HEADER, []

    lines = text.splitlines()
    preamble_lines = []
    sections = []
    seen_versions = set()
    current_version = None
    current_bullets = None

    for line in lines:
        if line.startswith("## "):
            if current_bullets is not None and not current_bullets:
                raise InputError("existing changelog has an empty version entry")
            version = line[3:].strip()
            if not SEMVER_RE.fullmatch(version):
                raise InputError("existing changelog has an invalid version heading")
            if version in seen_versions:
                raise InputError("existing changelog has duplicate version headings")
            seen_versions.add(version)
            current_version = version
            current_bullets = []
            sections.append((current_version, current_bullets))
            continue

        if current_version is None:
            preamble_lines.append(line)
            continue

        if not line.strip():
            continue
        if line.startswith("- "):
            current_bullets.append(line)
            continue
        raise InputError("existing changelog has unexpected content outside version bullets")

    if current_bullets is not None and not current_bullets:
        raise InputError("existing changelog has an empty version entry")

    preamble_text = "\n".join(preamble_lines).strip()
    preamble = (preamble_text + "\n") if preamble_text else DEFAULT_HEADER
    return preamble, sections


def find_recorded_pr(sections, pr_number):
    """Return the version string where pr_number is already recorded, or None."""
    for version, bullets in sections:
        for bullet in bullets:
            match = PR_MARKER_RE.search(bullet)
            if match and int(match.group(1)) == pr_number:
                return version
    return None


def render_changelog(preamble, sections):
    """Render preamble and version sections into normalized Markdown."""
    blocks = [preamble.rstrip("\n")]
    for version, bullets in sections:
        body = "\n".join(bullets)
        blocks.append(f"## {version}\n\n{body}")
    return "\n\n".join(blocks) + "\n"


def apply_update(existing_text, pr_number, version, sentence):
    """Return (updated_text, changed) for adding one PR bullet to existing_text."""
    preamble, sections = parse_changelog(existing_text)
    if find_recorded_pr(sections, pr_number) is not None:
        return existing_text, False

    bullet = f"- {sentence} <!-- #{pr_number} -->"
    for idx, (sec_version, bullets) in enumerate(sections):
        if sec_version == version:
            if len(bullets) >= MAX_BULLETS:
                raise LimitError(
                    f"version {version} already has {MAX_BULLETS} bullets. "
                    f"Combine related bullets before adding PR #{pr_number}."
                )
            sections[idx] = (sec_version, [bullet, *bullets])
            return render_changelog(preamble, sections), True

    sections.insert(0, (version, [bullet]))
    return render_changelog(preamble, sections), True


def fetch_pr_metadata(pr_number, repo=None):
    """Fetch PR title, changed file paths, mergedAt, and state via `gh pr view`."""
    cmd = ["gh", "pr", "view", str(pr_number), "--json", "title,files,mergedAt,state"]
    if repo:
        cmd.extend(["--repo", repo])
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", timeout=30)
    except FileNotFoundError:
        raise InputError("gh CLI is not installed or not on PATH") from None
    except subprocess.TimeoutExpired:
        raise InputError("gh pr view timed out") from None

    if result.returncode != 0:
        raise InputError("gh pr view failed. Check the PR number, repository, and authentication.")

    try:
        data = json.loads(result.stdout)
    except json.JSONDecodeError:
        raise InputError("gh pr view returned unexpected JSON") from None

    if not isinstance(data, dict):
        raise InputError("gh pr view returned unexpected JSON")

    title = data.get("title")
    state = data.get("state")
    merged_at = data.get("mergedAt")
    raw_files = data.get("files")

    if not isinstance(title, str) or not isinstance(state, str) or not isinstance(raw_files, list):
        raise InputError("gh pr view returned unexpected JSON")
    if merged_at is not None and not isinstance(merged_at, str):
        raise InputError("gh pr view returned unexpected JSON")

    file_paths = []
    for item in raw_files:
        if isinstance(item, dict) and isinstance(item.get("path"), str):
            file_paths.append(item["path"])
        elif isinstance(item, str):
            file_paths.append(item)
        else:
            raise InputError("gh pr view returned unexpected JSON")

    is_merged = state.upper() == "MERGED" and bool(merged_at)
    return title, file_paths, is_merged


def touches_byte_stack(file_paths):
    """Return True when at least one file path is inside plugins/byte-stack/."""
    return any(path.startswith(TARGET_PREFIX) and len(path) > len(TARGET_PREFIX) for path in file_paths)


def validate_changelog_path(path):
    """Ensure the target changelog path is a safe regular-file destination."""
    if path.is_symlink():
        raise InputError("--changelog must not be a symlink")
    if path.exists() and path.is_dir():
        raise InputError("--changelog must be a file path, not a directory")
    if not path.parent.is_dir():
        raise InputError("--changelog parent directory does not exist")


def write_atomic(path, content):
    """Write content via a same-directory temporary file and atomic replace."""
    fd, tmp_name = tempfile.mkstemp(prefix=".changelog-", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


class Parser(argparse.ArgumentParser):
    def error(self, message):
        """Print fixed text; argparse's own messages echo caller arguments."""
        fail("invalid or missing arguments. Run with --help for usage.", code=2)


def fail(message, code=2):
    print(f"update_changelog: {message}", file=sys.stderr)
    sys.exit(code)


def parse_args(argv):
    parser = Parser(
        prog="update_changelog",
        description="Prepend a one-sentence bullet from a merged PR to plugins/byte-stack/CHANGELOG.md.",
    )
    parser.add_argument("pr", help="Merged pull request number (positive integer).")
    parser.add_argument("version", help="Target semantic version in MAJOR.MINOR.PATCH format.")
    parser.add_argument(
        "--changelog",
        default=None,
        help="Path to CHANGELOG.md (defaults to plugins/byte-stack/CHANGELOG.md).",
    )
    parser.add_argument(
        "--repo",
        default=None,
        help="GitHub repository in OWNER/NAME format for `gh pr view`.",
    )
    parser.add_argument(
        "--title",
        default=None,
        help="PR title for offline runs without calling `gh`.",
    )
    parser.add_argument(
        "--files",
        nargs="*",
        action="extend",
        default=None,
        help="Changed file paths for offline runs (requires --title).",
    )
    parser.add_argument(
        "--state",
        default=None,
        help="PR state for offline runs: MERGED, OPEN, or CLOSED (requires --title, defaults to MERGED).",
    )
    args = parser.parse_args(argv)

    if not PR_NUMBER_RE.fullmatch(args.pr):
        raise InputError("pr must be a positive integer")
    pr_number = int(args.pr)

    if not SEMVER_RE.fullmatch(args.version):
        raise InputError("version must use MAJOR.MINOR.PATCH format")
    version = args.version

    if args.repo is not None and not REPO_RE.fullmatch(args.repo):
        raise InputError("--repo must use OWNER/NAME format")

    if args.title is None and (args.files is not None or args.state is not None):
        raise InputError("--files and --state require --title")

    if args.title is not None:
        if has_control_chars(args.title) or not args.title.strip():
            raise InputError("--title must be a non-empty single line of plain text")

    state = None
    if args.state is not None:
        normalized_state = args.state.strip().upper()
        if normalized_state not in VALID_STATES:
            raise InputError("--state must be MERGED, OPEN, or CLOSED")
        state = normalized_state

    files = None
    if args.files is not None:
        for entry in args.files:
            if not entry or has_control_chars(entry):
                raise InputError("--files entries must be non-empty single-line paths")
        files = list(args.files)

    if args.changelog is not None:
        if not args.changelog or has_control_chars(args.changelog):
            raise InputError("--changelog must be a non-empty file path")
        changelog_path = Path(args.changelog)
    else:
        changelog_path = DEFAULT_CHANGELOG

    return pr_number, version, changelog_path, args.repo, args.title, files, state


def main(argv=None):
    try:
        pr_number, version, changelog_path, repo, title, files, state = parse_args(argv)
        validate_changelog_path(changelog_path)

        if title is not None:
            is_merged = (state or "MERGED") == "MERGED"
            file_paths = files
            pr_title = title
        else:
            pr_title, file_paths, is_merged = fetch_pr_metadata(pr_number, repo=repo)

        if not is_merged:
            print(f"Skipped PR #{pr_number}: PR is not merged.")
            return 0

        if file_paths is not None and not touches_byte_stack(file_paths):
            print(f"Skipped PR #{pr_number}: no files changed under plugins/byte-stack/.")
            return 0

        sentence = title_to_sentence(pr_title)

        if changelog_path.exists():
            try:
                existing_text = changelog_path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                raise InputError("could not read --changelog") from None
        else:
            existing_text = ""

        updated_text, changed = apply_update(existing_text, pr_number, version, sentence)
        if not changed:
            print(f"Unchanged: PR #{pr_number} is already recorded.")
            return 0

        try:
            write_atomic(changelog_path, updated_text)
        except OSError:
            raise InputError("could not write --changelog") from None

        print(f"Added PR #{pr_number} to version {version}.")
        return 0
    except LimitError as err:
        fail(str(err), code=1)
    except InputError as err:
        fail(str(err), code=2)


if __name__ == "__main__":
    sys.exit(main())
