"""Distribution checks for arch-skills. Host installation tests run when the corresponding CLI is on PATH."""
import json
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import tempfile
import unittest
from unittest import mock

import test_byte_stack_distribution as byte_stack

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "plugins/arch-skills"
HOOKS = PLUGIN / "hooks"
PROGRAMS = "bin"  # below HOOKS. The older skill files keep their own names, so the scan starts at the hook
MARKETPLACE = ROOT / ".agents/plugins/marketplace.json"
EXPECTED_SKILLS = (
    "architecture-decision-review",
    "architecture-review-report",
    "pr-erosion-check",
    "repo-navigability-audit",
    "state-machine-audit",
    "user-flow-mapper",
)


def elf_sections(data):
    """Each section with content in a 64-bit little-endian ELF file, as (name, is code, start, end).

    Any other file, and one whose section table does not fit, gives none.
    """
    if data[:6] != b"\x7fELF\x02\x01":
        return []
    try:
        table, = struct.unpack_from("<Q", data, 0x28)
        size, count, names = struct.unpack_from("<HHH", data, 0x3A)
        # Name, type, flags, address, offset and size.
        rows = [struct.unpack_from("<IIQQQQ", data, table + size * number) for number in range(count)]
        names = rows[names][4]
        return [(data[names + name:data.index(b"\0", names + name)].decode("ascii", "replace"), bool(flags & 4),
                 start, start + length)
                for name, kind, flags, _, start, length in rows if kind != 8]  # 8 is .bss, which has no bytes
    except (struct.error, IndexError, ValueError):
        return []


def without_code(data):
    """The file with its machine code blanked. Three letters turn up in instructions by chance."""
    data = bytearray(data)
    for _, is_code, start, end in elf_sections(bytes(data)):
        if is_code:
            end = min(end, len(data))
            data[start:end] = bytes(max(end - start, 0))
    return bytes(data)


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

        with subprocess.Popen(
            ["codex", "app-server"],
            cwd=self.project,
            env=self.env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
        ) as proc:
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

    def binary_problems(self, folder):
        terms = byte_stack.DistributionTests._forbidden_terms()

        def is_real(problem):
            name, _, kind = problem.rpartition(": ")
            if kind != "forbidden term":
                return True
            runs = byte_stack.TEXT_RUN.findall(without_code((folder / name).read_bytes()))
            return any(re.search(terms, run.decode("ascii"), re.IGNORECASE) for run in runs)

        with mock.patch.object(byte_stack, "PROGRAMS", PROGRAMS):
            return [problem for problem in byte_stack.binary_problems(folder, terms) if is_real(problem)]

    def test_the_committed_hook_program_is_clean(self):
        self.assertTrue((HOOKS / PROGRAMS / "linux-x86_64/arch-skills-hook").is_file())
        self.assertEqual(self.binary_problems(HOOKS), [])

    def test_the_binary_checks_cover_the_hook_folder(self):
        program = f"{PROGRAMS}/linux-x86_64/arch-skills-hook"
        for number, (problem, extra) in enumerate((
            ("SHA256SUMS does not match the programs", b"\0"),
            ("home path", b"\0/home/%s/x.rs\0" % b"someone"),
            ("forbidden term", b"\0opus\0"),
            ("forbidden term", b"\0sol\0"),
            ("forbidden term", b"\0Sol\0"),
            ("forbidden term", b"\0SOL\0"),
            ("forbidden term", b"\0soL\0"),
            ("forbidden term", b"\0gpt-soL\0"),
        )):
            with self.subTest(extra=extra):
                copy = self.temp / f"copy-{number}"
                shutil.copytree(HOOKS, copy, ignore=shutil.ignore_patterns("__pycache__"))
                with (copy / program).open("ab") as file:
                    file.write(extra)
                self.assertIn(problem, [p.rpartition(": ")[2] for p in self.binary_problems(copy)])

    def test_only_machine_code_is_left_out_of_the_term_scan(self):
        program = f"{PROGRAMS}/linux-x86_64/arch-skills-hook"
        whole = (HOOKS / program).read_bytes()
        starts = {name: start for name, _, start, _ in elf_sections(whole)}

        def problems(number, data):
            copy = self.temp / f"copy-{number}"
            shutil.copytree(HOOKS, copy, ignore=shutil.ignore_patterns("__pycache__"))
            (copy / program).write_bytes(data)
            return [p.rpartition(": ")[2] for p in self.binary_problems(copy)]

        def with_text(section, text):
            at = starts[section]
            return whole[:at] + text + whole[at + len(text):]

        cases = [(section, term, with_text(section, b"\0" + term + b"\0"), section != ".text")
                 for section in (".text", ".rodata", ".data.rel.ro")
                 for term in (b"sol", b"SOL", b"soL", b"gpt-soL")]
        cases += [
            ("no ELF file", b"soL", b"\0soL\0", True),
            ("cut ELF file", b"soL", with_text(".text", b"\0soL\0")[:-64], True),
        ]
        for number, (place, term, data, found) in enumerate(cases):
            with self.subTest(place=place, term=term):
                self.assertEqual("forbidden term" in problems(number, data), found)
        home = with_text(".text", b"\0/home/%s/x.rs\0" % b"someone")
        self.assertIn("home path", problems("home", home))

    @unittest.skipUnless(shutil.which("readelf"), "readelf unavailable")
    def test_the_committed_hook_program_is_stripped(self):
        sections = self.command("readelf", "--sections", "--wide", str(HOOKS / PROGRAMS / "linux-x86_64/arch-skills-hook"))
        self.assertNotIn(".symtab", sections)
        self.assertNotIn(".debug_", sections)

    @unittest.skipUnless(shutil.which("claude"), "Claude Code CLI unavailable")
    def test_claude_validate(self):
        self.command("claude", "plugin", "validate", str(PLUGIN))


if __name__ == "__main__":
    unittest.main()
