"""Run from any directory with python3 tests/test_byte_stack_version.py.

Checks that the byte-stack Claude Code, Codex and Antigravity manifests share one semantic version, and that
the version sits at the newest byte-stack-v* tag or exactly one major, minor or patch bump ahead of it. The tag
check skips when the checkout has no such tag, for example before the first release or in a shallow clone.
"""
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import unittest

# Git sets these for its own hooks, where they would point the Git calls below at another repository.
for _name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY"):
    os.environ.pop(_name, None)

ROOT = Path(__file__).resolve().parents[1]
MANIFESTS = (
    "plugins/byte-stack/.claude-plugin/plugin.json",
    "plugins/byte-stack/.codex-plugin/plugin.json",
    "plugins/byte-stack/.antigravity-plugin/plugin.json",
)
SEMVER_RE = re.compile(r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\Z")
TAG_PREFIX = "byte-stack-v"


def semver(text):
    match = SEMVER_RE.match(text)
    return tuple(int(part) for part in match.groups()) if match else None


def manifest_versions():
    return {path: json.loads((ROOT / path).read_text(encoding="utf-8")).get("version") for path in MANIFESTS}


def release_tags():
    """Return the semver tuples of byte-stack-v* tags, or None when git or the repository is unavailable."""
    if shutil.which("git") is None:
        return None
    result = subprocess.run(
        ["git", "-C", str(ROOT), "tag", "--list", f"{TAG_PREFIX}*"], capture_output=True, text=True
    )
    if result.returncode != 0:
        return None
    versions = [semver(name[len(TAG_PREFIX):]) for name in result.stdout.split()]
    return [version for version in versions if version is not None]


class ByteStackVersionTests(unittest.TestCase):
    def test_manifests_share_one_semver(self):
        versions = manifest_versions()
        self.assertEqual(len(set(versions.values())), 1, versions)
        (version,) = set(versions.values())
        self.assertIsInstance(version, str)
        self.assertIsNotNone(semver(version), version)

    def test_version_is_at_or_one_bump_ahead_of_newest_tag(self):
        tags = release_tags()
        if not tags:
            self.skipTest("no byte-stack-v* tag in this checkout")
        newest = max(tags)
        version = semver(manifest_versions()[MANIFESTS[0]])
        major, minor, patch = newest
        allowed = {newest, (major + 1, 0, 0), (major, minor + 1, 0), (major, minor, patch + 1)}
        self.assertLessEqual(newest, version, "the newest byte-stack-v* tag is above the manifest version")
        self.assertIn(version, allowed, f"manifest {version} is not the newest tag {newest} or one bump ahead")


if __name__ == "__main__":
    unittest.main()
