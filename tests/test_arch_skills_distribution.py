"""Distribution checks for arch-skills. Host installation tests run when the corresponding CLI is on PATH."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "plugins/arch-skills"
MARKETPLACE = ROOT / ".agents/plugins/marketplace.json"
EXPECTED_SKILLS = (
    "architecture-decision-review",
    "architecture-review-report",
    "pr-erosion-check",
    "repo-navigability-audit",
    "state-machine-audit",
    "user-flow-mapper",
)


class ArchSkillsDistributionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.temp = Path(temp.name)
        self.env = dict(os.environ)
        for name in ("HOME", "CODEX_HOME", "CLAUDE_CONFIG_DIR", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME"):
            path = self.temp / name.lower()
            path.mkdir()
            self.env[name] = str(path)
        self.project = self.temp / "target"
        self.project.mkdir()

    def command(self, *argv, cwd=None):
        result = subprocess.run(argv, cwd=cwd or self.project, env=self.env, capture_output=True,
                                text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        return result.stdout.strip()

    def test_codex_manifest_and_marketplace_entry(self):
        marketplace = json.loads(MARKETPLACE.read_text(encoding="utf-8"))
        entries = [p for p in marketplace.get("plugins", []) if p.get("name") == "arch-skills"]
        self.assertEqual(len(entries), 1, marketplace)
        entry = entries[0]
        self.assertEqual(entry.get("source"), {"source": "local", "path": "./plugins/arch-skills"})
        self.assertEqual(entry.get("policy"), {"installation": "AVAILABLE", "authentication": "ON_INSTALL"})
        self.assertEqual(entry.get("category"), "Developer Tools")

        codex_manifest = json.loads((PLUGIN / ".codex-plugin/plugin.json").read_text(encoding="utf-8"))
        claude_manifest = json.loads((PLUGIN / ".claude-plugin/plugin.json").read_text(encoding="utf-8"))
        antigravity_manifest = json.loads((PLUGIN / ".antigravity-plugin/plugin.json").read_text(encoding="utf-8"))

        self.assertEqual(codex_manifest.get("name"), "arch-skills")
        self.assertEqual(codex_manifest.get("skills"), "./skills/")
        self.assertEqual(codex_manifest.get("hooks"), {"hooks": {}})
        self.assertTrue(codex_manifest.get("description"))
        self.assertEqual(codex_manifest.get("repository"), antigravity_manifest.get("repository"))
        self.assertEqual(codex_manifest.get("author"), claude_manifest.get("author"))

        self.assertEqual(codex_manifest.get("version"), claude_manifest.get("version"))
        self.assertEqual(codex_manifest.get("version"), antigravity_manifest.get("version"))

        skills_dir = PLUGIN / "skills"
        found_skills = sorted(p.parent.name for p in skills_dir.glob("*/SKILL.md"))
        self.assertEqual(found_skills, sorted(EXPECTED_SKILLS))

    @unittest.skipUnless(shutil.which("codex"), "Codex CLI unavailable")
    def test_codex_install(self):
        self.command("codex", "plugin", "marketplace", "add", str(ROOT))
        installed = json.loads(self.command("codex", "plugin", "add", "arch-skills@josh-skills", "--json"))
        listing = json.loads(self.command("codex", "plugin", "list", "--marketplace", "josh-skills", "--json"))
        self.assertTrue(any(p["name"] == "arch-skills" and p["enabled"] for p in listing["installed"]))

        cached = Path(installed["installedPath"])
        cached_manifest = json.loads((cached / ".codex-plugin/plugin.json").read_text(encoding="utf-8"))
        source_manifest = json.loads((PLUGIN / ".codex-plugin/plugin.json").read_text(encoding="utf-8"))
        self.assertEqual(cached_manifest["version"], source_manifest["version"])
        self.assertEqual(cached_manifest["hooks"], {"hooks": {}})
        for skill in EXPECTED_SKILLS:
            self.assertTrue((cached / "skills" / skill / "SKILL.md").is_file(), skill)
        self.assertTrue((cached / "skills/pr-erosion-check/scripts/erosion_scan.py").is_file())

        proc = subprocess.Popen(
            ["codex", "app-server"],
            cwd=self.project,
            env=self.env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
        )
        try:
            def send(msg):
                proc.stdin.write(json.dumps(msg) + "\n")
                proc.stdin.flush()

            def wait(msg_id):
                for line in proc.stdout:
                    msg = json.loads(line)
                    if msg.get("id") == msg_id:
                        return msg
                raise AssertionError(f"codex app-server closed before response {msg_id}")

            send({"id": 1, "method": "initialize",
                  "params": {"clientInfo": {"name": "test", "title": "test", "version": "0"}}})
            init_resp = wait(1)
            self.assertNotIn("error", init_resp, init_resp)
            send({"method": "initialized"})
            send({"id": 2, "method": "hooks/list", "params": {"cwds": [str(self.project)]}})
            hooks_resp = wait(2)
            self.assertNotIn("error", hooks_resp, hooks_resp)
            self.assertNotIn("arch-skills", json.dumps(hooks_resp))
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()

    @unittest.skipUnless(shutil.which("claude"), "Claude Code CLI unavailable")
    def test_claude_validate(self):
        self.command("claude", "plugin", "validate", str(PLUGIN))


if __name__ == "__main__":
    unittest.main()
