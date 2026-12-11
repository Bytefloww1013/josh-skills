#!/usr/bin/env python3
"""Update plugins/byte-stack/CHANGELOG.md from a merged pull request.

Usage:
  python3 plugins/byte-stack/scripts/update_changelog.py <pr> <version> [options]

By default, the script reads PR metadata with `gh pr view <pr> --json title,files,state`.
Pass `--title` and `--files` to run offline without calling `gh`.

Each bullet ends with an HTML comment that records its PR numbers, such as
`<!-- #110 -->`, or `<!-- #98 #99 -->` for a combined bullet. The script reads
these comments to skip a PR that is already recorded, so keep every number when
you combine bullets.

Exit codes:
  0  Changelog updated, unchanged (already recorded), or PR skipped (unmerged or outside plugins/byte-stack/).
  1  Target version already has 10 bullets. Combine related bullets, keep every PR number, and rerun.
  2  Invalid arguments, malformed PR metadata, unreadable or malformed changelog, or gh failure.
"""
import argparse
import json
from pathlib import Path
import re
import subprocess
import sys

DEFAULT_CHANGELOG = Path(__file__).resolve().parents[1] / "CHANGELOG.md"
DEFAULT_HEADER = "# Changelog\n\nEach version lists user-visible changes to Byte Stack, newest first.\n"
TARGET_PREFIX = "plugins/byte-stack/"
MAX_BULLETS = 10

PR_NUMBER_RE = re.compile(r"^[1-9][0-9]{0,9}\Z")
SEMVER_RE = re.compile(r"^(?:0|[1-9][0-9]{0,8})\.(?:0|[1-9][0-9]{0,8})\.(?:0|[1-9][0-9]{0,8})\Z")
PR_MARKER_RE = re.compile(r"\s+<!--\s*(#[1-9][0-9]*(?:\s+#[1-9][0-9]*)*)\s*-->\Z")
TRAILING_PR_SUFFIX_RE = re.compile(r"\s*\(#[0-9]+\)\Z")
CONVENTIONAL_RE = re.compile(r"^[A-Za-z]+(?:\([^)]+\))?!?:\s*(?P<subject>.*)\Z")
LINK_RE = re.compile(r"https?://|\[[^\]]+\]\([^)]*\)|\[[^\]]+\]\[[^\]]*\]|<https?://[^>]+>", re.IGNORECASE)
MULTI_SENTENCE_RE = re.compile(r"[.!?]\s+\S")


class InputError(Exception):
    """Invalid caller input, malformed metadata, or external tool failure (exit 2)."""


class LimitError(Exception):
    """Target version already holds the maximum number of bullets (exit 1)."""


def has_control_chars(text):
    """Return True if text contains any ASCII control character (including newlines or tabs)."""
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in text)


def version_key(version):
    """Return a comparable integer tuple for a MAJOR.MINOR.PATCH string."""
    return tuple(int(part) for part in version.split("."))


def title_to_sentence(title):
    """Convert a PR title into one plain sentence with no links."""
    if not isinstance(title, str) or has_control_chars(title):
        raise InputError("PR title must be a single line of plain text")
    cleaned = title.strip()
    if not cleaned:
        raise InputError("PR title must not be empty")
    if "<!--" in cleaned or "-->" in cleaned:
        raise InputError("PR title must not contain HTML comments")

    match = CONVENTIONAL_RE.match(cleaned)
    subject = match.group("subject").strip() if match else cleaned
    subject = TRAILING_PR_SUFFIX_RE.sub("", subject).strip()
    if subject.endswith("."):
        subject = subject[:-1].strip()
    if not subject or subject[-1] in ".!?":
        raise InputError("PR title must produce one plain sentence with no links")

    sentence = subject[0].upper() + subject[1:] + "."
    try:
        sentence.encode("utf-8")
    except UnicodeEncodeError:
        raise InputError("PR title must be a single line of plain text") from None
    if sentence.splitlines() != [sentence]:
        raise InputError("PR title must be a single line of plain text")
    if LINK_RE.search(sentence) or MULTI_SENTENCE_RE.search(sentence) or not any(ch.isalnum() for ch in sentence):
        raise InputError("PR title must produce one plain sentence with no links")
    return sentence


def parse_changelog(text):
    """Parse and validate CHANGELOG.md into (preamble, [(version, [bullet_lines])])."""
    if not text.strip():
        raise InputError("existing changelog is empty")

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
            if sections and version_key(sections[-1][0]) <= version_key(version):
                raise InputError("existing changelog versions must be ordered newest-first")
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
            if not PR_MARKER_RE.search(line):
                raise InputError("existing changelog bullet must end with a PR comment")
            visible = PR_MARKER_RE.sub("", line)
            body = visible[2:]
            if not body or body != body.strip():
                raise InputError("existing changelog has an empty or padded bullet")
            if "<!--" in body or "-->" in body:
                raise InputError("existing changelog has an invalid HTML comment")
            if LINK_RE.search(body) or MULTI_SENTENCE_RE.search(body):
                raise InputError("existing changelog bullet must be one plain sentence with no links")
            if not body.endswith(".") or body.endswith("..") or not any(ch.isalnum() for ch in body):
                raise InputError("existing changelog bullet must end with a single period")
            current_bullets.append(line)
            if len(current_bullets) > MAX_BULLETS:
                raise InputError(f"existing changelog version has more than {MAX_BULLETS} bullets")
            continue
        raise InputError("existing changelog has unexpected content outside version bullets")

    if not sections:
        raise InputError("existing changelog has no version entry")
    if not current_bullets:
        raise InputError("existing changelog has an empty version entry")

    preamble_nonempty = [line for line in preamble_lines if line.strip()]
    if len(preamble_nonempty) != 2 or not preamble_nonempty[0].startswith("# "):
        raise InputError("existing changelog must start with a # heading and a one-line intro")

    preamble = "\n".join(preamble_lines).strip() + "\n"
    return preamble, sections


def find_recorded_pr(sections, pr_number):
    """Return the version string where pr_number is already recorded, or None."""
    token = f"#{pr_number}"
    for version, bullets in sections:
        for bullet in bullets:
            match = PR_MARKER_RE.search(bullet)
            if match and token in match.group(1).split():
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
    if existing_text is None:
        preamble, sections = DEFAULT_HEADER, []
    else:
        preamble, sections = parse_changelog(existing_text)

    if find_recorded_pr(sections, pr_number) is not None:
        return existing_text, False

    bullet = f"- {sentence} <!-- #{pr_number} -->"
    for idx, (sec_version, bullets) in enumerate(sections):
        if sec_version == version:
            if len(bullets) >= MAX_BULLETS:
                raise LimitError(
                    f"version {version} already has {MAX_BULLETS} bullets. "
                    f"Combine related bullets and keep every PR number in the trailing comment "
                    f"(for example, <!-- #1 #2 -->) before adding PR #{pr_number}."
                )
            sections[idx] = (sec_version, [bullet, *bullets])
            return render_changelog(preamble, sections), True

    if sections and version_key(version) < version_key(sections[0][0]):
        raise InputError("version must not be older than the newest entry")

    sections.insert(0, (version, [bullet]))
    return render_changelog(preamble, sections), True


def fetch_pr_metadata(pr_number, repo=None):
    """Fetch PR title, changed file paths, and merge state via gh pr view."""
    cmd = ["gh", "pr", "view", str(pr_number), "--json", "title,files,state"]
    if repo:
        cmd.extend(["--repo", repo])
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", timeout=30)
    except FileNotFoundError:
        raise InputError("gh CLI is not installed or not on PATH") from None
    except subprocess.TimeoutExpired:
        raise InputError("gh pr view timed out") from None
    except (OSError, ValueError):
        raise InputError("gh pr view failed. Check the PR number, repository, and authentication.") from None

    if result.returncode != 0:
        raise InputError("gh pr view failed. Check the PR number, repository, and authentication.")

    try:
        data = json.loads(result.stdout)
        title = data["title"]
        state = data["state"]
        paths = [item["path"] for item in data["files"]]
        if not isinstance(title, str) or not isinstance(state, str) or not all(isinstance(p, str) for p in paths):
            raise TypeError
        return title, paths, state == "MERGED"
    except (ValueError, KeyError, TypeError):
        raise InputError("gh pr view returned unexpected JSON") from None


def touches_byte_stack(file_paths):
    """Return True when at least one file path is inside plugins/byte-stack/."""
    return any(path.startswith(TARGET_PREFIX) and len(path) > len(TARGET_PREFIX) for path in file_paths)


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
        help="GitHub repository in OWNER/NAME format for gh pr view.",
    )
    parser.add_argument(
        "--title",
        default=None,
        help="PR title for offline runs without calling gh (requires --files).",
    )
    parser.add_argument(
        "--files",
        nargs="*",
        action="extend",
        default=None,
        help="Changed file paths for offline runs (requires --title).",
    )
    args = parser.parse_args(argv)

    if not PR_NUMBER_RE.fullmatch(args.pr):
        raise InputError("pr must be a positive integer")
    pr_number = int(args.pr)

    if not SEMVER_RE.fullmatch(args.version):
        raise InputError("version must use MAJOR.MINOR.PATCH format")

    if args.title is None and args.files is not None:
        raise InputError("--files requires --title")
    if args.title is not None and args.files is None:
        raise InputError("--title requires --files")

    changelog_path = Path(args.changelog) if args.changelog is not None else DEFAULT_CHANGELOG
    return pr_number, args.version, changelog_path, args.repo, args.title, args.files


def main(argv=None):
    try:
        pr_number, version, changelog_path, repo, title, files = parse_args(argv)

        if title is not None:
            pr_title, file_paths, is_merged = title, files, True
        else:
            pr_title, file_paths, is_merged = fetch_pr_metadata(pr_number, repo=repo)

        if not is_merged:
            print(f"Skipped PR #{pr_number}: PR is not merged.")
            return 0

        if not touches_byte_stack(file_paths):
            print(f"Skipped PR #{pr_number}: no files changed under plugins/byte-stack/.")
            return 0

        sentence = title_to_sentence(pr_title)

        try:
            existing_text = changelog_path.read_text(encoding="utf-8")
        except FileNotFoundError:
            existing_text = None
        except (OSError, UnicodeDecodeError):
            raise InputError("could not read --changelog") from None

        updated_text, changed = apply_update(existing_text, pr_number, version, sentence)
        if not changed:
            print(f"Unchanged: PR #{pr_number} is already recorded.")
            return 0

        try:
            with open(changelog_path, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(updated_text)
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
