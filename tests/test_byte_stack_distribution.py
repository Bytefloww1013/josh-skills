"""Distribution checks. Host installation tests run when the corresponding CLI is on PATH."""
from collections import Counter
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "plugins/byte-stack"
BASE = "6bbe7bd206116eb1dc8a116be085ca99169fe0a8"
ARCHIVE = ROOT / "archive/bphs-connect/byte-stack" / BASE[:7] / "source.tar"

# Narrowly scoped exceptions keyed by package-relative file path, line guard, and exact allowed literals.
# Each line guard may match at most one line, and each allowed literal is scrubbed once with a space so
# any other forbidden term on an exempted line still fails the scan.
# - hooks/handoff-guard.py: model_window() matches Claude Code's 1M-default model families so
#   autoCompactWindow settings above 200k are not capped down to 200k.
# - hooks/check-handoff-guard.py: WINDOWS and DEFAULTS hold one model ID per model_window()
#   branch so the shipped self-check exercises that regex directly.
ALLOWED_TERM_HITS = {
    "hooks/handoff-guard.py": (
        (
            re.compile(r'^\s*if re\.search\(r"claude-\([^"]+\)", canonical\(model\)\):'),
            (r'r"claude-(fable-|sonnet-([5-9]|\d\d)|haiku-(5-[5-9]|[6-9]|\d\d)|opus-(4-[7-9]|[5-9]|\d\d))"',),
        ),
    ),
    "hooks/check-handoff-guard.py": (
        (
            re.compile(r"^WINDOWS = \{"),
            ('"claude-opus-5-5"', '"claude-fable-5-2"', '"claude-sonnet-5-5"'),
        ),
        (
            re.compile(r"^DEFAULTS = \{"),
            ('"claude-haiku-5-5"', '"claude-haiku-4-5-20251001"'),
        ),
    ),
}


def unexpected_term_hits(plugin, pattern):
    """Forbidden-term hits under plugin left after the exempt literals are scrubbed."""
    plugin_root = Path(plugin).resolve()
    result = subprocess.run(["rg", "--hidden", "-in", pattern, str(plugin_root)], capture_output=True, text=True)
    if result.returncode not in (0, 1):
        raise RuntimeError(result.stderr or result.stdout)
    unexpected = []
    guard_hits = Counter()
    if result.returncode == 0:
        for hit in result.stdout.splitlines():
            path_str, _, rest = hit.partition(":")
            _, _, line_text = rest.partition(":")
            rel = Path(path_str).resolve().relative_to(plugin_root).as_posix()
            scrubbed = line_text
            duplicate_guard = False
            for line_guard, literals in ALLOWED_TERM_HITS.get(rel, ()):
                if line_guard.search(line_text):
                    key = (rel, line_guard.pattern)
                    guard_hits[key] += 1
                    if guard_hits[key] == 1:
                        for literal in literals:
                            scrubbed = scrubbed.replace(literal, " ", 1)
                    else:
                        duplicate_guard = True
            if duplicate_guard or re.search(pattern, scrubbed, re.IGNORECASE):
                unexpected.append(hit)
    return unexpected


class DistributionTests(unittest.TestCase):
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

    def test_archive_tree_and_packaging_blobs(self):
        self.command("tar", "-xf", str(ARCHIVE))
        self.command("git", "init", "-q")
        self.command("git", "-c", "core.filemode=true", "add", "-f", ".")
        tree = self.command("git", "write-tree")
        # Pinned object IDs also verify shallow clones lacking the original commit.
        expected_objects = {
            "plugins/byte-stack": "9eb4fbe94b00bf3f8f82cd223d7c6926bb3ebfb8",
            "README.md": "3359499d4dbf32c78634ed636be0398cae723389",
            ".claude-plugin/marketplace.json": "adcf76e4cb707aaef2c7b8e84aad3efb8540f54f",
        }
        for path, expected in expected_objects.items():
            actual = self.command("git", "rev-parse", f"{tree}:{path}")
            self.assertEqual(actual, expected, path)

    @staticmethod
    def _forbidden_terms():
        pattern = (r"bphs-connect|\b(sol|sonnet|opus|haiku|fable|neon|hydrogen|deepseek|hy4)\b"
                   r"|\bgpt[- ](sol|[0-9*])|\b(claude-test|gemini)-[0-9]")
        return pattern

    def test_active_package_terms_and_paths(self):
        pattern = self._forbidden_terms()
        unexpected = unexpected_term_hits(PLUGIN, pattern)
        self.assertEqual(unexpected, [], "\n".join(unexpected))
        names = self.command("rg", "--files", "--hidden", str(PLUGIN))
        self.assertNotRegex(names.lower(), pattern)

    def test_term_scan_exemption_rejects_hostile_neighbours(self):
        guard_rel = "hooks/handoff-guard.py"
        check_rel = "hooks/check-handoff-guard.py"
        regex_prefix = 'if re.search(r"claude-(fable-'

        def edit_line(rel, starts, transform):
            def apply(root):
                path = root / rel
                lines = path.read_text(encoding="utf-8").splitlines()
                matches = [idx for idx, line in enumerate(lines) if line.lstrip().startswith(starts)]
                self.assertEqual(len(matches), 1, (rel, starts, matches))
                lines[matches[0]] = transform(lines[matches[0]])
                path.write_text("\n".join(lines) + "\n", encoding="utf-8")
            return apply

        def append_line(rel, line):
            def apply(root):
                path = root / rel
                path.write_text(path.read_text(encoding="utf-8") + line + "\n", encoding="utf-8")
            return apply

        def write_file(rel, line):
            def apply(root):
                (root / rel).write_text(line + "\n", encoding="utf-8")
            return apply

        cases = (
            ("guard regex line with trailing model comment",
             edit_line(guard_rel, regex_prefix, lambda line: line + "  # opus")),
            ("WINDOWS line with DEFAULTS-only literal",
             edit_line(check_rel, "WINDOWS = {", lambda line: line.replace("{", '{"claude-haiku-5-5": 1, ', 1))),
            ("check script with allowed literal on unguarded line",
             append_line(check_rel, 'X = "claude-opus-5-5"')),
            ("other file with copy of WINDOWS line",
             write_file("hooks/other.py", 'WINDOWS = {"claude-opus-5-5": 335_000}')),
            ("WINDOWS line with forbidden word fused to allowed literal",
             edit_line(check_rel, "WINDOWS = {", lambda line: line.replace('{"claude-opus-5-5"', '{haiku"claude-opus-5-5"_x', 1))),
            ("check script with second WINDOWS line",
             append_line(check_rel, 'WINDOWS = {"claude-opus-5-5": 1}')),
            ("WINDOWS line reusing an allowed literal twice",
             edit_line(check_rel, "WINDOWS = {", lambda line: line.split("  #")[0] + '; print("claude-opus-5-5")')),
        )

        pattern = self._forbidden_terms()
        for idx, (name, mutate) in enumerate(cases):
            with self.subTest(case=name):
                copy_root = self.temp / f"plugin-{idx}"
                shutil.copytree(PLUGIN, copy_root, symlinks=True)
                mutate(copy_root)
                self.assertTrue(unexpected_term_hits(copy_root, pattern), name)

    def test_bundled_tree_has_no_pinned_cache_paths_and_registers_drift_guard(self):
        assets_py = PLUGIN / "skills/bmode/scripts/assets.py"
        check_out = self.command("python3", str(assets_py), "check", "--scan", str(ROOT / "plugins"))
        self.assertIn("ok:", check_out)
        rg_pattern = r"plugins/cache/[^/<]+/[^/<]+/([0-9a-f]{7,12}|[0-9]+\.[0-9]+\.[0-9]+)/"
        rg_res = subprocess.run(["rg", "-n", rg_pattern, str(PLUGIN)], capture_output=True, text=True)
        self.assertEqual(rg_res.returncode, 1, rg_res.stdout or rg_res.stderr)

        self.assertTrue((PLUGIN / "hooks/plugin-drift-guard.py").is_file())
        self.assertTrue((PLUGIN / "hooks/check-plugin-drift-guard.py").is_file())
        hooks_cfg = json.loads((PLUGIN / "hooks/hooks.json").read_text(encoding="utf-8"))["hooks"]
        def has_drift_hook(entries, matcher=None):
            return any(
                (matcher is None or entry.get("matcher") == matcher)
                and any("plugin-drift-guard.py" in h.get("command", "") for h in entry.get("hooks", []))
                for entry in entries
            )
        self.assertTrue(has_drift_hook(hooks_cfg.get("SessionStart", [])))
        self.assertTrue(has_drift_hook(hooks_cfg.get("UserPromptSubmit", [])))
        self.assertTrue(has_drift_hook(hooks_cfg.get("PreToolUse", []), matcher="Write|Edit"))
        self.assertTrue(has_drift_hook(hooks_cfg.get("PreToolUse", []), matcher="Bash"))

    @unittest.skipUnless(shutil.which("codex"), "Codex CLI unavailable")
    def test_codex_install(self):
        self.command("codex", "plugin", "marketplace", "add", str(ROOT))
        installed = json.loads(self.command("codex", "plugin", "add", "byte-stack@josh-skills", "--json"))
        listing = json.loads(self.command("codex", "plugin", "list", "--marketplace", "josh-skills", "--json"))
        self.assertTrue(any(p["name"] == "byte-stack" and p["enabled"] for p in listing["installed"]))
        cached = Path(installed["installedPath"])
        self.assertFalse((self.project / ".byte-stack").exists())
        self.assertEqual(json.loads((cached / ".codex-plugin/plugin.json").read_text())["hooks"], [])
        self.assertTrue((cached / "skills/init/scripts/init.py").is_file())
        self.assertTrue((cached / "skills/bmode/scripts/capture_playbook.py").is_file())
        self.assertTrue((cached / "skills/capture-playbook/SKILL.md").is_file())
        self.assertTrue((cached / "skills/extract-assets/SKILL.md").is_file())
        self.assertTrue((cached / "skills/issue-queue/references/child-brief.md").is_file())
        self.assertTrue((cached / "skills/extract-assets/scripts/extract_assets.py").is_file())
        self.assertTrue((cached / "skills/audit/SKILL.md").is_file())
        self.assertTrue((cached / "skills/audit/scripts/audit.py").is_file())
        self.assertTrue((cached / "agents/auditor.md").is_file())
        self.assertTrue((cached / "agents/refuter.md").is_file())
        self.assertIn("ByteStackCapturePayload",
                      self.command("python3", cached / "skills/bmode/scripts/capture_playbook.py", "schema"))
        self.assertIn("ByteStackExtractCandidates",
                      self.command("python3", cached / "skills/extract-assets/scripts/extract_assets.py", "schema"))
        self.assertIn("bundled\t", self.command("python3", cached / "skills/bmode/scripts/assets.py",
                                              "resolve", "playbooks", "investigation.md"))
        self.assertIn("ok:", self.command("python3", cached / "skills/bmode/scripts/assets.py", "check"))

    @unittest.skipUnless(shutil.which("claude"), "Claude Code CLI unavailable")
    def test_claude_install(self):
        self.command("claude", "plugin", "validate", str(PLUGIN))
        self.command("claude", "plugin", "marketplace", "add", str(ROOT))
        self.command("claude", "plugin", "install", "byte-stack@josh-skills")
        details = self.command("claude", "plugin", "details", "byte-stack@josh-skills")
        for name in ("bmode", "init", "capture-playbook", "extract-assets", "issue-queue", "audit",
                     "review-loop", "byte-agent", "auditor", "refuter",
                     "SessionStart", "UserPromptSubmit", "PreToolUse", "PreCompact"):
            self.assertRegex(details, rf"(?<![A-Za-z0-9_-]){re.escape(name)}(?![A-Za-z0-9_-])")
        self.assertFalse((self.project / ".byte-stack").exists())


if __name__ == "__main__":
    unittest.main()
