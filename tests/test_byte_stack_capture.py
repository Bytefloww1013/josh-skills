"""Run from any directory with python3 tests/test_byte_stack_capture.py."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SKILLS = ROOT / "plugins/byte-stack/skills"
GOLDEN_SHA256 = "b6a169e5dcbdb4afb8ddc179bd0ce3ef50c8a0ecd99f9d09802b7de1c0c13945"

# Runs a CLI's `write` in a child process and lets "another program" touch the target after the CLI
# has checked it: right after the staged file is created, or inside a hard link call that fails.
LATE_HELPER = """
import errno, os, runpy, sys, tempfile
from pathlib import Path
from unittest.mock import patch
cli, target, action, links = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3], sys.argv[4]
actions = {
    'none': lambda: None,
    'text': lambda: target.write_bytes(b'LATE\\n'),
    'binary': lambda: target.write_bytes(b'LATE \\xff\\n'),
    'copy': lambda: target.write_bytes(Path(str(target) + '.copy').read_bytes()),
    'symlink': lambda: target.symlink_to(Path(str(target) + '.copy')),
    'dir': lambda: target.mkdir(),
    'delete': lambda: target.unlink(),
    'empty': lambda: (target.write_bytes(b''), target.chmod(0o600)),
    'drop-parent': lambda: target.parent.rmdir(),
}
real_mkstemp = tempfile.mkstemp
def late_mkstemp(*a, **kw):
    if action == 'drop-parent':
        actions[action]()
    staged = real_mkstemp(*a, **kw)
    if links == 'yes':
        actions[action]()
    return staged
def no_link(src, dst, *a, **kw):
    actions[action]()
    raise OSError(errno.EPERM, 'no hard links')
real_replace = os.replace
def late_replace(src, dst, *a, **kw):
    # The last step of a write where hard links fail: 'kill' and 'fail' stop it there.
    if links == 'kill':
        os._exit(9)
    if links.endswith('fail'):
        raise OSError(errno.EIO, 'replace failed')
    return real_replace(src, dst, *a, **kw)
# 'claimed-busy': a mount that can't read a file while a descriptor is open for writing it.
busy = set()
real_close, real_read = os.close, Path.read_bytes
claims = set()
def late_close(fd):
    busy.discard(fd)
    real_close(fd)
    if links == 'claimed-closed' and fd in claims:
        claims.discard(fd)
        target.unlink()
        actions['empty']()
def late_read(self):
    if busy and str(self) == str(target):
        raise FileNotFoundError(errno.ENOENT, 'open for writing')
    return real_read(self)
real_open = os.open
def late_open(path, flags, *a, **kw):
    fd = real_open(path, flags, *a, **kw)
    if links == 'claimed-closed' and str(path) == str(target) and flags & os.O_CREAT:
        claims.add(fd)
        return fd
    if links.startswith('claimed') and str(path) == str(target) and flags & os.O_CREAT:
        if action in ('symlink', 'dir', 'delete', 'empty'):
            target.unlink()
        if action != 'delete':
            actions[action]()
    if links == 'claimed-busy' and str(path) == str(target) and flags & os.O_WRONLY:
        busy.add(fd)
    return fd
def plain_no_link(src, dst, *a, **kw):
    raise OSError(errno.EPERM, 'no hard links')
m = runpy.run_path(str(cli))
patches = [patch('tempfile.mkstemp', late_mkstemp)]
if links == 'no':
    patches.append(patch('os.link', no_link))
elif links != 'yes':
    patches += [patch('os.link', plain_no_link), patch('os.open', late_open), patch('os.replace', late_replace)]
if links in ('claimed-busy', 'claimed-closed'):
    patches += [patch('os.close', late_close), patch('pathlib.Path.read_bytes', late_read)]
for p in patches:
    p.start()
sys.argv = [str(cli), *sys.argv[5:]]
sys.exit(m['main']())
"""


def sample_payload(**overrides):
    data = {
        "schema_version": 1,
        "kind": "playbooks",
        "key": "release-notes.md",
        "title": "Release notes",
        "use_when": "Prepare release notes for a tagged version.",
        "prerequisites": ["Clean working tree on main"],
        "steps": [
            "Find the previous annotated tag with git describe --tags --abbrev=0",
            "Group commits since that tag into features and fixes",
        ],
        "verification": ["Confirm every cited commit exists in git log"],
        "guardrails": ["Never push tags without maintainer confirmation"],
    }
    data.update(overrides)
    return data


class CapturePlaybookTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.temp = Path(temp.name)
        self.repo = self.temp / "target with spaces"
        self.run_command(["git", "init", "-q", self.repo], self.temp)
        self.nested = self.repo / "nested" / "sub"
        self.nested.mkdir(parents=True)
        self.local = self.repo / ".byte-stack"
        # Selective skill installations only contain skills/bmode/.
        self.bundle = self.temp / "skills/bmode"
        shutil.copytree(SKILLS / "bmode", self.bundle)
        self.capture_script = self.bundle / "scripts/capture_playbook.py"
        self.resolver = self.bundle / "scripts/assets.py"

    def run_command(self, args, cwd, code=0, stdin_text=None):
        result = subprocess.run(
            args,
            cwd=cwd,
            input=stdin_text,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, code, result.stderr + result.stdout)
        return result

    def capture(self, *args, cwd=None, code=0, stdin_text=None):
        return self.run_command(
            [sys.executable, "-I", self.capture_script, *args],
            cwd or self.nested,
            code=code,
            stdin_text=stdin_text,
        )

    def assets(self, *args, cwd=None, code=0):
        return self.run_command(
            [sys.executable, "-I", self.resolver, *args],
            cwd or self.nested,
            code=code,
        )

    def test_schema_and_payload_validation(self):
        schema_res = self.capture("schema")
        schema = json.loads(schema_res.stdout)
        self.assertEqual(schema["title"], "ByteStackCapturePayload")
        self.assertEqual(schema["additionalProperties"], False)
        self.assertEqual(
            set(schema["properties"].keys()),
            {
                "schema_version",
                "kind",
                "key",
                "title",
                "use_when",
                "prerequisites",
                "steps",
                "verification",
                "guardrails",
            },
        )

        # Valid minimal workflow (no use_when, no optional sections) passes --dry-run.
        minimal_wf = {
            "schema_version": 1,
            "kind": "workflows",
            "key": "preflight.md",
            "title": "Preflight check",
            "steps": ["Run repository lint and test suite"],
            "verification": ["All checks exit 0"],
        }
        res = self.capture("write", "--stdin", "--dry-run", "--json", stdin_text=json.dumps(minimal_wf))
        self.assertEqual(json.loads(res.stdout)["status"], "create")

        # Benign token substring inside a word ("task-...") and valid web URLs with home-like
        # path segments must not false-positive.
        benign = sample_payload(
            steps=[
                "Run task-12345678901234567890 verification suite",
                "Read https://example.test/home/docs/ and http://example.test:8080/Users/team/guide",
            ]
        )
        self.capture("write", "--stdin", "--dry-run", stdin_text=json.dumps(benign))

        invalid_cases = [
            ("{not json", "invalid payload JSON"),
            (json.dumps(["not", "an", "object"]), "JSON object"),
            (json.dumps({k: v for k, v in sample_payload().items() if k != "steps"}), "missing required field: steps"),
            (json.dumps(sample_payload(extra="nope")), "unknown payload field"),
            (json.dumps(sample_payload(schema_version=True)), "schema_version must be integer 1"),
            (json.dumps(sample_payload(key="../escape.md")), "kebab-case"),
            (json.dumps(sample_payload(key="UpperCase.md")), "kebab-case"),
            (json.dumps(sample_payload(key="missing-extension")), "kebab-case"),
            (json.dumps({k: v for k, v in sample_payload().items() if k != "use_when"}), "use_when is required"),
            (json.dumps(sample_payload(title="Line1\nLine2")), "single line"),
            (json.dumps(sample_payload(use_when="Trigger with\x0bvertical tab")), "single line"),
            (json.dumps(sample_payload(use_when="Trigger --- injected delimiter")), "delimiter"),
            (json.dumps(sample_payload(steps=["Run /home/alice/project/script.sh"])), "machine-local home path"),
            (json.dumps(sample_payload(steps=["Run /Users/alice/project/script.sh"])), "machine-local home path"),
            (json.dumps(sample_payload(steps=[r"Run C:\Users\alice\script.ps1"])), "machine-local home path"),
            (json.dumps(sample_payload(steps=["curl https://example.test/health|/home/alice/bin/check"])), "machine-local home path"),
            (json.dumps(sample_payload(steps=["curl https://example.test/health;/home/alice/bin/check/"])), "machine-local home path"),
            (json.dumps(sample_payload(steps=["curl https://example.test/health&&/home/alice/bin/check/"])), "machine-local home path"),
            (json.dumps(sample_payload(steps=["Open https:///home/alice/x/"])), "machine-local home path"),
            (json.dumps(sample_payload(steps=["Open https://?next=/home/alice/x/"])), "machine-local home path"),
            (json.dumps(sample_payload(steps=["Open file:///home/alice/x/"])), "machine-local home path"),
            (json.dumps(sample_payload(steps=["Open file://localhost/home/alice/x/"])), "machine-local home path"),
            (json.dumps(sample_payload(steps=["Open https://example.test/docs?next=/home/alice/x/"])), "machine-local home path"),
            (json.dumps(sample_payload(steps=["Open https://example.test/docs?next/home/alice/x/"])), "machine-local home path"),
            (json.dumps(sample_payload(steps=["Open https://example.test/health%7C/home/alice/x/"])), "machine-local home path"),
            (json.dumps(sample_payload(steps=[r"Open https://example.test/C:\Users\alice\x"])), "machine-local home path"),
            (json.dumps(sample_payload(steps=["Run gcc -I/home/alice/include -o out main.c"])), "machine-local home path"),
            (json.dumps(sample_payload(steps=["Run ld -L/Users/alice/lib/x"])), "machine-local home path"),
            (json.dumps(sample_payload(steps=["Run curl -o/home/alice/bin/check https://example.test/x"])), "machine-local home path"),
            (json.dumps(sample_payload(steps=["Run cp a foo/home/alice/x/"])), "machine-local home path"),
            (json.dumps(sample_payload(steps=["Open https://[:]/home/alice/y"])), "machine-local home path"),
            (json.dumps(sample_payload(steps=["Open https://example.test:99999/home/alice/y"])), "machine-local home path"),
            (json.dumps(sample_payload(steps=["Read https://example.test/home/ghp_1234567890abcdefghij"])), "secret"),
            (json.dumps(sample_payload(steps=["Export token ghp_1234567890abcdefghij"])), "secret"),
            (json.dumps(sample_payload(steps=["Export key sk-1234567890abcdefghij"])), "secret"),
            (json.dumps(sample_payload(steps=["Export AKIAIOSFODNN7EXAMPLE for S3"])), "secret"),
        ]
        for raw_payload, expected_err in invalid_cases:
            with self.subTest(expected_err=expected_err):
                out = self.capture("write", "--stdin", "--dry-run", code=1, stdin_text=raw_payload)
                self.assertIn(expected_err, out.stderr + out.stdout)

    def late_write(self, action, *flags, code=0, links="yes", payload=None):
        """Run `write` while another program changes release-notes.md after the check."""
        target = self.local / "playbooks/release-notes.md"
        return self.run_command(
            [sys.executable, "-I", "-c", LATE_HELPER, self.capture_script, target, action, links,
             "write", "--stdin", "--json", *flags],
            self.nested, code=code, stdin_text=json.dumps(payload or sample_payload()),
        )

    def test_target_that_appears_after_the_check_survives(self):
        folder = self.local / "playbooks"
        target, copy = folder / "release-notes.md", folder / "release-notes.md.copy"
        folder.mkdir(parents=True)
        for links in ("yes", "no"):
            for action, content in (("text", b"LATE\n"), ("binary", b"LATE \xff\n")):
                with self.subTest(links=links, action=action):
                    data = json.loads(self.late_write(action, code=3, links=links).stdout)
                    self.assertEqual(data["status"], "conflict")
                    self.assertIn("-LATE", data["diff"])
                    self.assertEqual(target.read_bytes(), content)
                    self.assertEqual([p.name for p in folder.iterdir()], [target.name])
                    target.unlink()

            with self.subTest(links=links, action="dir"):
                self.assertEqual(json.loads(self.late_write("dir", code=3, links=links).stdout)["status"], "conflict")
                self.assertEqual(list(target.iterdir()), [])
                self.assertEqual([p.name for p in folder.iterdir()], [target.name])
                target.rmdir()

            with self.subTest(links=links, action="symlink"):
                copy.write_text("do not touch", encoding="utf-8")
                self.assertIn("symlink", self.late_write("symlink", code=2, links=links).stderr)
                self.assertTrue(target.is_symlink())
                self.assertEqual(copy.read_text(encoding="utf-8"), "do not touch")
                target.unlink()
                copy.unlink()

            with self.subTest(links=links, action="none"):
                self.assertEqual(json.loads(self.late_write("none", links=links).stdout)["status"], "create")
                self.assertEqual([p.name for p in folder.iterdir()], [target.name])
                umask = os.umask(0)
                os.umask(umask)
                self.assertEqual(target.stat().st_mode & 0o777, 0o666 & ~umask)

            with self.subTest(links=links, action="same content"):
                target.rename(copy)
                self.assertEqual(json.loads(self.late_write("copy", links=links).stdout)["status"], "unchanged")
                self.assertEqual(target.read_bytes(), copy.read_bytes())
                target.unlink()
                copy.unlink()

    def test_create_without_hard_links_keeps_a_save_and_leaves_no_partial_file(self):
        folder = self.local / "playbooks"
        target, copy = folder / "release-notes.md", folder / "release-notes.md.copy"
        folder.mkdir(parents=True)
        # Another program saves into the new name before the content is in place.
        for action, content in (("text", b"LATE\n"), ("binary", b"LATE \xff\n"), ("delete", None)):
            with self.subTest(claimed=action):
                self.assertEqual(json.loads(self.late_write(action, code=3, links="claimed").stdout)["status"], "conflict")
                self.assertEqual(target.read_bytes() if target.exists() else None, content)
                target.unlink(missing_ok=True)
        # A new empty file under the name is another program's file, not the claim.
        for links in ("claimed", "claimed-fail"):
            with self.subTest(claimed="empty", links=links):
                self.assertEqual(json.loads(self.late_write("empty", code=3, links=links).stdout)["status"], "conflict")
                self.assertEqual((target.read_bytes(), target.stat().st_mode & 0o777), (b"", 0o600))
                self.assertEqual([p.name for p in folder.iterdir()], [target.name])
                target.unlink()
        if hasattr(os, "O_PATH"):  # without it, a reused inode number passes for the claim
            with self.subTest("an empty file made after the claim is closed"):
                self.late_write("none", code=3, links="claimed-closed")
                self.assertEqual(target.read_bytes(), b"")
                target.unlink()
        with self.subTest(claimed="dir"):
            self.assertIn("expected regular file", self.late_write("dir", code=2, links="claimed").stderr)
            self.assertTrue(target.is_dir())
            target.rmdir()
        with self.subTest(claimed="symlink"):
            copy.write_bytes(b"")
            self.assertIn("symlink", self.late_write("symlink", code=2, links="claimed").stderr)
            self.assertTrue(target.is_symlink())
            target.unlink()
            copy.unlink()

        with self.subTest("the claim is closed before the content is read"):
            self.late_write("none", links="claimed-busy")
            self.assertIn(b"Release notes", target.read_bytes())
            target.unlink()
        with self.subTest("the last step fails"):
            self.late_write("none", code=2, links="fail")
            self.assertEqual(list(folder.iterdir()), [])

        with self.subTest("killed before the last step"):
            self.late_write("none", code=9, links="kill")
            self.assertEqual(target.read_bytes(), b"")  # empty, never half of the content
            umask = os.umask(0)
            os.umask(umask)
            self.assertEqual(target.stat().st_mode & 0o777, 0o666 & ~umask)
            self.capture("write", "--stdin", "--force", stdin_text=json.dumps(sample_payload()))
            self.assertEqual(target.stat().st_mode & 0o777, 0o666 & ~umask)

    def test_target_that_changes_after_the_check_survives(self):
        self.capture("write", "--stdin", stdin_text=json.dumps(sample_payload()))
        folder = self.local / "playbooks"
        target, copy = folder / "release-notes.md", folder / "release-notes.md.copy"
        original = target.read_bytes()
        updated = sample_payload(title="Release notes v2")
        for action, left in (("text", b"LATE\n"), ("delete", None)):
            with self.subTest(action=action):
                data = json.loads(self.late_write(action, "--update", code=3, payload=updated).stdout)
                self.assertEqual(data["status"], "conflict")
                self.assertEqual(target.read_bytes() if target.exists() else None, left)
                target.write_bytes(original)

        # A line-ending change is a change too.
        copy.write_bytes(original.replace(b"\n", b"\r\n"))
        self.late_write("copy", "--update", code=3, payload=updated)
        self.assertEqual(target.read_bytes(), copy.read_bytes())

        # A save that leaves the same bytes is no conflict.
        target.write_bytes(original)
        copy.write_bytes(original)
        self.assertEqual(json.loads(self.late_write("copy", "--update", payload=updated).stdout)["status"], "update")
        self.assertIn(b"# Release notes v2", target.read_bytes())
        self.assertEqual(sorted(p.name for p in folder.iterdir()), [target.name, copy.name])

    def test_write_into_missing_or_read_only_folder(self):
        lost = self.late_write("drop-parent", code=2)
        self.assertNotIn("Traceback", lost.stderr)
        self.assertEqual(list(self.local.iterdir()), [])

        self.capture("write", "--stdin", stdin_text=json.dumps(sample_payload(key="new/deep/notes.md")))
        self.assertTrue((self.local / "playbooks/new/deep/notes.md").is_file())

        if os.geteuid() == 0:
            self.skipTest("root ignores folder permissions")
        folder = self.local / "playbooks"
        folder.chmod(0o555)
        self.addCleanup(folder.chmod, 0o755)
        result = self.capture("write", "--stdin", code=2, stdin_text=json.dumps(sample_payload()))
        self.assertNotIn("Traceback", result.stderr)
        self.assertFalse((folder / "release-notes.md").exists())

    def test_write_when_the_lock_call_fails(self):
        helper = (
            "import errno, runpy, sys\n"
            "from unittest.mock import patch\n"
            "cli, error = sys.argv[1], getattr(errno, sys.argv[2])\n"
            "def flock(fd, op):\n"
            "    raise OSError(error, 'flock failed')\n"
            "m = runpy.run_path(cli)\n"
            "sys.argv = [cli, 'write', '--stdin', '--json']\n"
            "with patch('fcntl.flock', flock):\n"
            "    sys.exit(m['main']())\n"
        )
        try:
            import fcntl  # noqa: F401
        except ImportError:
            self.skipTest("fcntl unavailable on this platform")
        target = self.local / "playbooks/release-notes.md"
        # Any other error than "locks are not supported here" stops the write.
        for name, code in (("EIO", 2), ("ENOTSUP", 0)):
            with self.subTest(errno=name):
                result = self.run_command(
                    [sys.executable, "-I", "-c", helper, self.capture_script, name],
                    self.nested, code=code, stdin_text=json.dumps(sample_payload()),
                )
                self.assertEqual("cannot lock the target directory" in result.stderr, code == 2)
                self.assertEqual(target.exists(), code == 0)

    def test_staged_content_is_checked_before_the_target_changes(self):
        probe = (
            "import sys\n"
            "from pathlib import Path\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "import asset_safety\n"
            "def reject(staged):\n"
            "    raise ValueError(f'rejected {staged.suffix} {staged.read_bytes()!r}')\n"
            "old = sys.argv[3].encode() if len(sys.argv) > 3 else None\n"
            "asset_safety.write_asset(Path(sys.argv[2]), ['.byte-stack', 'playbooks', 'x.md'], b'NEW', old, reject)\n"
        )
        target = self.local / "playbooks/x.md"
        for old in ([], ["OLD"]):
            with self.subTest(old=old):
                if old:
                    target.write_text("OLD", encoding="utf-8")
                args = [sys.executable, "-I", "-c", probe, self.capture_script.parent, self.repo, *old]
                self.assertIn("rejected .md b'NEW'", self.run_command(args, self.nested, code=1).stderr)
                self.assertEqual([p.read_text(encoding="utf-8") for p in target.parent.iterdir()], old)

    def test_dry_run_does_not_create_files_or_dir(self):
        payload_file = self.temp / "payload.json"
        payload_file.write_text(json.dumps(sample_payload()), encoding="utf-8")
        res = self.capture("write", "--payload", payload_file, "--dry-run", "--json")
        data = json.loads(res.stdout)
        self.assertEqual(data["status"], "create")
        self.assertTrue(data["dry_run"])
        self.assertIn("+++ b/.byte-stack/playbooks/release-notes.md", data["diff"])
        self.assertFalse(self.local.exists())

    def test_idempotent_repeat_runs_zero_diff_and_mtime_preserved(self):
        raw = json.dumps(sample_payload())
        first = json.loads(self.capture("write", "--stdin", "--json", stdin_text=raw).stdout)
        self.assertEqual(first["status"], "create")
        target = self.local / "playbooks/release-notes.md"
        self.assertTrue(target.is_file())
        umask = os.umask(0)
        os.umask(umask)
        self.assertEqual(target.stat().st_mode & 0o777, 0o666 & ~umask)
        target.chmod(0o640)
        stat_before = (target.stat().st_mode, target.stat().st_mtime_ns, target.read_bytes())

        second = json.loads(self.capture("write", "--stdin", "--json", stdin_text=raw).stdout)
        self.assertEqual(second["status"], "unchanged")
        self.assertEqual(second["diff"], "")
        stat_after = (target.stat().st_mode, target.stat().st_mtime_ns, target.read_bytes())
        self.assertEqual(stat_before, stat_after)

        # Clean update preserves custom file permissions (0o640).
        updated = json.dumps(sample_payload(steps=["Check tag", "Generate notes"]))
        self.capture("write", "--stdin", "--update", stdin_text=updated)
        self.assertEqual(target.stat().st_mode & 0o777, 0o640)

    def test_managed_clean_update_requires_flag(self):
        self.capture("write", "--stdin", stdin_text=json.dumps(sample_payload()))
        target = self.local / "playbooks/release-notes.md"
        v1_bytes = target.read_bytes()

        updated = json.dumps(sample_payload(steps=["Check latest tag", "Generate notes with git log"]))
        conflict = self.capture("write", "--stdin", "--json", code=3, stdin_text=updated)
        conflict_data = json.loads(conflict.stdout)
        self.assertEqual(conflict_data["status"], "conflict")
        self.assertIn("--update", conflict_data["reason"])
        self.assertIn("-1. Find the previous", conflict_data["diff"])
        self.assertEqual(target.read_bytes(), v1_bytes)

        dry_conflict = self.capture("write", "--stdin", "--dry-run", code=3, stdin_text=updated)
        self.assertIn("conflict", dry_conflict.stdout)
        self.assertEqual(target.read_bytes(), v1_bytes)

        applied = json.loads(self.capture("write", "--stdin", "--update", "--json", stdin_text=updated).stdout)
        self.assertEqual(applied["status"], "update")
        self.assertNotEqual(target.read_bytes(), v1_bytes)
        self.capture("validate", target)

    def test_manual_edit_and_hand_authored_protection(self):
        self.capture("write", "--stdin", stdin_text=json.dumps(sample_payload()))
        target = self.local / "playbooks/release-notes.md"
        edited = target.read_text(encoding="utf-8") + "\n<!-- human note -->\n"
        target.write_text(edited, encoding="utf-8")

        updated_payload = json.dumps(sample_payload(title="Release notes v2"))
        for extra_flags in ([], ["--update"]):
            res = self.capture("write", "--stdin", "--json", *extra_flags, code=3, stdin_text=updated_payload)
            data = json.loads(res.stdout)
            self.assertEqual(data["status"], "conflict")
            self.assertIn("managed-modified", data["reason"])
            self.assertIn("<!-- human note -->", data["diff"])
            self.assertEqual(target.read_text(encoding="utf-8"), edited)

        forced = json.loads(self.capture("write", "--stdin", "--force", "--json", stdin_text=updated_payload).stdout)
        self.assertEqual(forced["status"], "force-overwrite")
        self.assertIn("# Release notes v2", target.read_text(encoding="utf-8"))

        hand = self.local / "playbooks/custom.md"
        hand.write_text("# Custom\n\nUse when: Run custom local check.\n\nManual content.\n", encoding="utf-8")
        hand_payload = json.dumps(sample_payload(key="custom.md", title="Custom generated"))
        res = self.capture("write", "--stdin", "--update", "--json", code=3, stdin_text=hand_payload)
        data = json.loads(res.stdout)
        self.assertEqual(data["status"], "conflict")
        self.assertIn("manual", data["reason"])
        self.assertIn("Manual content.", hand.read_text(encoding="utf-8"))

    def test_strict_validate_command_and_golden_hash(self):
        self.capture("write", "--stdin", stdin_text=json.dumps(sample_payload()))
        target = self.local / "playbooks/release-notes.md"
        content = target.read_text(encoding="utf-8")
        self.assertIn(f"content-sha256: {GOLDEN_SHA256}\n", content)
        self.capture("validate", target)

        valid_without_hash = content.replace(f"content-sha256: {GOLDEN_SHA256}\n", "")
        self.assertEqual(hashlib.sha256(valid_without_hash.encode("utf-8")).hexdigest(), GOLDEN_SHA256)

        bad_cases = [
            (content.replace("Prepare release notes for a tagged version.", "Prepare release notes for /home/alice/repo/"), "machine-local home path"),
            (content.replace('use-when: Prepare release notes for a tagged version.', 'use-when: "Line1\\nLine2 trigger"'), "single line"),
            (content + "tamper\n", "content-sha256 mismatch"),
            (content.replace("managed-by: byte-stack/capture\n", "managed-by: byte-stack/capture\nextra: x\n"), "unknown frontmatter key"),
            (content.replace("schema-version: 1\n", "schema-version: 2\n"), "schema-version"),
            (content.replace("key: release-notes.md\n", "key: other.md\n"), "does not match expected"),
            (content.replace("## Verification\n\n- Confirm every cited commit exists in git log\n", ""), "missing '## Verification'"),
            (content.replace("# Release notes\n", "# Release notes\n\nUse when: Conflicting trigger.\n"), "conflicts with frontmatter"),
        ]
        for mutated, expected_msg in bad_cases:
            with self.subTest(expected_msg=expected_msg):
                target.write_text(mutated, encoding="utf-8")
                res = self.capture("validate", target, code=1)
                self.assertIn(expected_msg, res.stderr)

    def test_symlink_and_outside_git_guards(self):
        outside = self.temp / "outside"
        outside.mkdir()
        raw = json.dumps(sample_payload())

        # Outside Git worktree exits 2 and writes nothing.
        self.capture("write", "--stdin", cwd=outside, code=2, stdin_text=raw)
        self.assertFalse((outside / ".byte-stack").exists())

        # Symlink at .byte-stack exits 2 on dry-run and write.
        self.local.symlink_to(outside, target_is_directory=True)
        for flags in (["--dry-run"], []):
            res = self.capture("write", "--stdin", *flags, code=2, stdin_text=raw)
            self.assertIn("symlink", res.stderr)
        self.local.unlink()

        # Symlink at .byte-stack/playbooks exits 2.
        (self.local / "playbooks").mkdir(parents=True)
        (self.local / "playbooks").rmdir()
        (self.local / "playbooks").symlink_to(outside, target_is_directory=True)
        res = self.capture("write", "--stdin", code=2, stdin_text=raw)
        self.assertIn("symlink", res.stderr)
        (self.local / "playbooks").unlink()

        # Symlink at target file exits 2 and preserves outside file.
        (self.local / "playbooks").mkdir(parents=True)
        victim = outside / "victim.md"
        victim.write_text("do not touch", encoding="utf-8")
        target = self.local / "playbooks/release-notes.md"
        target.symlink_to(victim)
        self.capture("write", "--stdin", "--force", code=2, stdin_text=raw)
        self.capture("validate", target, code=2)
        self.assertEqual(victim.read_text(encoding="utf-8"), "do not touch")
        target.unlink()

        # Directory at target path exits 2.
        target.mkdir()
        res = self.capture("write", "--stdin", code=2, stdin_text=raw)
        self.assertIn("regular file", res.stderr)

    def test_bmode_discovers_and_loads_generated_playbook(self):
        trigger = "Prepare release notes: tagged builds only."
        pb_payload = sample_payload(use_when=trigger)
        wf_payload = {
            "schema_version": 1,
            "kind": "workflows",
            "key": "checks/preflight.md",
            "title": "Preflight checks",
            "steps": ["Run python3 unit tests across the workspace"],
            "verification": ["Confirm exit code 0"],
        }

        self.capture("write", "--stdin", stdin_text=json.dumps(pb_payload))
        self.capture("write", "--stdin", stdin_text=json.dumps(wf_payload))

        listed = self.assets("list-playbooks").stdout
        self.assertIn(f"release-notes.md\t{trigger}", listed)

        resolved_pb = self.assets("resolve", "playbooks", "release-notes.md").stdout.strip()
        expected_pb = (self.local / "playbooks/release-notes.md").resolve()
        self.assertEqual(resolved_pb, f"repo\t{expected_pb}")

        resolved_wf = self.assets("resolve", "workflows", "checks/preflight.md").stdout.strip()
        expected_wf = (self.local / "workflows/checks/preflight.md").resolve()
        self.assertEqual(resolved_wf, f"repo\t{expected_wf}")

    def test_progressive_disclosure_and_skill_budget(self):
        bmode_lines = (SKILLS / "bmode/SKILL.md").read_text(encoding="utf-8").splitlines()
        self.assertLessEqual(len(bmode_lines), 70)

        skill_md = SKILLS / "capture-playbook/SKILL.md"
        self.assertTrue(skill_md.is_file())
        skill_lines = skill_md.read_text(encoding="utf-8").splitlines()
        desc = next((line.removeprefix("description:").strip() for line in skill_lines if line.startswith("description:")), "")
        self.assertTrue(desc)
        self.assertLessEqual(len(desc), 140)
        self.assertIn("disable-model-invocation: true", skill_lines)

        openai_yaml = SKILLS / "capture-playbook/agents/openai.yaml"
        self.assertTrue(openai_yaml.is_file())
        self.assertIn("allow_implicit_invocation: false", openai_yaml.read_text(encoding="utf-8"))

        self.assertTrue((SKILLS / "bmode/references/capture-playbook.md").is_file())
        self.assertIn("bundled\t", self.assets("resolve", "references", "capture-playbook.md").stdout)
        self.assertTrue((ROOT / "docs/adr/byte-stack-capture.md").is_file())

    def test_concurrent_write_serializes_without_sidecar(self):
        try:
            import fcntl  # noqa: F401
        except ImportError:
            self.skipTest("fcntl unavailable on this platform")

        self.capture("write", "--stdin", stdin_text=json.dumps(sample_payload()))
        target = self.local / "playbooks/release-notes.md"
        v1_payload = sample_payload(title="Release notes writer one")
        v2_payload = sample_payload(title="Release notes writer two")
        p1_at_replace = self.temp / "cap_p1_ready"
        p2_at_flock = self.temp / "cap_p2_at_flock"

        p1_helper = (
            "import os, runpy, sys, time\n"
            "from pathlib import Path\n"
            "from unittest.mock import patch\n"
            "cli, ready, p2_waiting = Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3])\n"
            "m = runpy.run_path(str(cli))\n"
            "real_replace = os.replace\n"
            "def slow_replace(src, dst):\n"
            "    ready.write_text('1', encoding='utf-8')\n"
            "    deadline = time.monotonic() + 5.0\n"
            "    while not p2_waiting.exists() and time.monotonic() < deadline:\n"
            "        time.sleep(0.005)\n"
            "    return real_replace(src, dst)\n"
            "with patch('os.replace', side_effect=slow_replace):\n"
            "    args = m['build_parser']().parse_args(sys.argv[4:])\n"
            "    sys.exit(m['cmd_write'](args))\n"
        )
        p2_helper = (
            "import fcntl, runpy, sys\n"
            "from pathlib import Path\n"
            "from unittest.mock import patch\n"
            "cli, p2_waiting = Path(sys.argv[1]), Path(sys.argv[2])\n"
            "m = runpy.run_path(str(cli))\n"
            "real_flock = fcntl.flock\n"
            "def signal_flock(fd, op):\n"
            "    if op == fcntl.LOCK_EX:\n"
            "        p2_waiting.write_text('1', encoding='utf-8')\n"
            "    return real_flock(fd, op)\n"
            "with patch('fcntl.flock', side_effect=signal_flock):\n"
            "    args = m['build_parser']().parse_args(sys.argv[3:])\n"
            "    sys.exit(m['cmd_write'](args))\n"
        )
        p1 = subprocess.Popen(
            [
                sys.executable, "-I", "-c", p1_helper,
                str(self.capture_script), str(p1_at_replace), str(p2_at_flock),
                "write", "--stdin", "--force", "--json", "--cwd", str(self.repo),
            ],
            cwd=self.nested,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        p1.stdin.write(json.dumps(v1_payload))
        p1.stdin.close()

        import time
        deadline = time.monotonic() + 5.0
        while not p1_at_replace.exists() and time.monotonic() < deadline:
            time.sleep(0.005)
        self.assertTrue(p1_at_replace.exists(), "Writer 1 did not reach os.replace")

        p2 = subprocess.Popen(
            [
                sys.executable, "-I", "-c", p2_helper,
                str(self.capture_script), str(p2_at_flock),
                "write", "--stdin", "--force", "--json", "--cwd", str(self.repo),
            ],
            cwd=self.nested,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        p2.stdin.write(json.dumps(v2_payload))
        p2.stdin.close()

        p1_out, p1_err = p1.communicate(timeout=10)
        p2_out, p2_err = p2.communicate(timeout=10)
        self.assertTrue(p2_at_flock.exists(), "Writer 2 did not reach flock")

        self.assertEqual(p1.returncode, 0, p1_err + p1_out)
        self.assertEqual(p2.returncode, 3, p2_err + p2_out)
        self.assertEqual(json.loads(p2_out)["status"], "conflict")
        self.assertIn("# Release notes writer one", target.read_text(encoding="utf-8"))
        self.assertEqual(sorted(p.name for p in target.parent.iterdir()), ["release-notes.md"])

    def test_captured_playbook_and_bundled_override_expand_cleanly(self):
        payload = sample_payload(key="release-notes.md")
        self.capture("write", "--stdin", stdin_text=json.dumps(payload))
        target = self.local / "playbooks/release-notes.md"
        self.capture("validate", str(target))
        exp = self.assets("expand", "playbooks", "release-notes", "--strict")
        self.assertEqual(exp.stdout.strip(), f"repo\t{target}")

        # Capturing an override for a bundled playbook that has frontmatter stays valid and expands.
        override_payload = sample_payload(
            key="refactoring.md",
            title="Repo refactoring",
            use_when="Restructure repo modules with local checks.",
        )
        self.capture("write", "--stdin", stdin_text=json.dumps(override_payload))
        override = self.local / "playbooks/refactoring.md"
        self.capture("validate", str(override))
        exp_override = self.assets("expand", "playbooks", "refactoring", "--strict")
        self.assertEqual(exp_override.stdout.strip(), f"repo\t{override}")


if __name__ == "__main__":
    unittest.main()
