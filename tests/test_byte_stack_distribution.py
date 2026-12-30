"""Distribution checks. Host installation tests run when the corresponding CLI is on PATH."""
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import tempfile
import unittest

# Git sets these for its own hooks, where they would point the Git calls below at another repository.
for _name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY"):
    os.environ.pop(_name, None)

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "plugins/byte-stack"
LAUNCH = PLUGIN / "skills/bmode/bin/launch.sh"
BASE = "6bbe7bd206116eb1dc8a116be085ca99169fe0a8"
ARCHIVE = ROOT / "archive/bphs-connect/byte-stack" / BASE[:7] / "source.tar"

def term_hits(plugin, pattern):
    """Lines under plugin that hold a forbidden term."""
    result = subprocess.run(["rg", "--hidden", "-in", pattern, str(plugin)], capture_output=True, text=True)
    if result.returncode not in (0, 1):
        raise RuntimeError(result.stderr or result.stdout)
    return result.stdout.splitlines()


# Committed programs live in PROGRAMS/<os>-<arch>/, and PROGRAMS/SHA256SUMS lists each of them.
PROGRAMS = "skills/bmode/bin"
PLATFORMS = {"linux-x86_64", "linux-aarch64", "darwin-x86_64", "darwin-aarch64"}
MAX_BINARY_BYTES = 50_000_000
# The shortest forbidden terms have three characters.
TEXT_RUN = re.compile(rb"[\x20-\x7e]{3,}")
# A name starts with a letter or digit, so the path patterns inside byte-stack's own programs don't count.
HOME_PATH = re.compile(rb"/(home|Users)/[A-Za-z0-9][A-Za-z0-9._-]*/")
PINNED_CACHE = re.compile(rb"plugins/cache/[^/<]+/[^/<]+/([0-9a-f]{7,12}|[0-9]+\.[0-9]+\.[0-9]+)/")


def binary_problems(plugin, terms, max_bytes=MAX_BINARY_BYTES):
    """What is wrong with the binary files under plugin. rg skips their content, so this reads the raw bytes."""
    plugin_root = Path(plugin)
    programs = plugin_root / PROGRAMS
    problems = []
    found = {}
    for path in sorted(p for p in plugin_root.rglob("*") if p.is_file() or p.is_symlink()):
        if path.parent.name == "__pycache__":
            continue  # git ignores it
        rel = path.relative_to(plugin_root).as_posix()
        folder = path.parent.name if path.parent.parent == programs else None
        if re.search(terms, rel, re.IGNORECASE):
            problems.append(f"{rel}: forbidden term in the name")
        if path.is_symlink():
            if folder:
                problems.append(f"{rel}: a program is a symlink")
            continue
        size = path.stat().st_size
        if size >= max_bytes:
            problems.append(f"{rel}: too large")
            continue
        data = path.read_bytes()
        if folder:
            found[f"{folder}/{path.name}"] = hashlib.sha256(data).hexdigest()
            if folder not in PLATFORMS:
                problems.append(f"{rel}: unknown platform")
            if not os.access(path, os.X_OK):
                problems.append(f"{rel}: not executable")
        elif b"\0" not in data:
            continue  # the text scans cover it
        if any(re.search(terms, run.decode("ascii"), re.IGNORECASE) for run in TEXT_RUN.findall(data)):
            problems.append(f"{rel}: forbidden term")
        if HOME_PATH.search(data) or os.fsencode(Path.home()) + b"/" in data:
            problems.append(f"{rel}: home path")
        if PINNED_CACHE.search(data):
            problems.append(f"{rel}: pinned cache path")
    sums = programs / "SHA256SUMS"
    lines = sums.read_text(encoding="utf-8").splitlines() if sums.exists() else []
    if sorted(lines) != sorted(f"{digest}  {name}" for name, digest in found.items()):
        problems.append("SHA256SUMS does not match the programs")
    return problems


class DistributionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.temp = Path(temp.name)
        self.env = dict(os.environ)
        for name in ("HOME", "CODEX_HOME", "CLAUDE_CONFIG_DIR", "GEMINI_HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME"):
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
        unexpected = term_hits(PLUGIN, pattern)
        self.assertEqual(unexpected, [], "\n".join(unexpected))
        names = self.command("rg", "--files", "--hidden", str(PLUGIN))
        self.assertNotRegex(names.lower(), pattern)

    def test_term_scan_has_no_exempt_file(self):
        pattern = self._forbidden_terms()
        for idx, (rel, line) in enumerate((("hooks/hooks.json", "# opus"), ("hooks/other.py", 'X = "claude-opus-5-5"'),
                                           ("skills/bmode/SKILL.md", "Use sonnet here."))):
            with self.subTest(file=rel):
                copy_root = self.temp / f"plugin-{idx}"
                shutil.copytree(PLUGIN, copy_root, symlinks=True)
                with (copy_root / rel).open("a", encoding="utf-8") as file:
                    file.write(line + "\n")
                self.assertEqual(len(term_hits(copy_root, pattern)), 1)

    def test_bundled_tree_has_no_pinned_cache_paths(self):
        check_out = self.command("sh", LAUNCH, "byte-stack", "assets", "check", "--scan", str(ROOT / "plugins"))
        self.assertIn("ok:", check_out)
        rg_pattern = r"plugins/cache/[^/<]+/[^/<]+/([0-9a-f]{7,12}|[0-9]+\.[0-9]+\.[0-9]+)/"
        rg_res = subprocess.run(["rg", "-n", rg_pattern, str(PLUGIN)], capture_output=True, text=True)
        self.assertEqual(rg_res.returncode, 1, rg_res.stdout or rg_res.stderr)

    def test_both_hosts_run_the_one_dispatcher(self):
        self.assertEqual([path.name for path in sorted((PLUGIN / "hooks").iterdir())], ["hooks.json"])
        launch = "skills/bmode/bin/launch.sh"
        program = f'"${{CLAUDE_PLUGIN_ROOT}}/{launch}"'
        claude = json.loads((PLUGIN / "hooks/hooks.json").read_text(encoding="utf-8"))["hooks"]
        commands = {event: [(entry.get("matcher"), hook["timeout"], hook["command"]) for entry in entries for hook in entry["hooks"]]
                    for event, entries in claude.items()}
        run = f"[ ! -f {program} ] || sh {program} byte-stack-hook"  # a plugin without the launcher stays silent
        self.assertEqual(commands, {
            "SessionStart": [(None, 10, run)],
            "UserPromptSubmit": [(None, 10, run)],
            "PreToolUse": [("*", 300, run)],  # the claims gate runs each CHECK
            "PostToolUse": [("*", 10, run)],
            "PreCompact": [(None, 10, run)],
        })

        antigravity = json.loads((PLUGIN / "hooks.json").read_text(encoding="utf-8"))["byte-stack"]
        run = f"sh ./{launch} byte-stack-hook"
        self.assertEqual({entry["matcher"]: [(hook["timeout"], hook["command"]) for hook in entry["hooks"]]
                          for entry in antigravity["PreToolUse"]}, {
            "run_command": [(300, run)],
            "write_to_file": [(10, run)],
            "replace_file_content": [(10, run)],
            "multi_replace_file_content": [(10, run)],
        })
        self.assertEqual(antigravity["PreInvocation"], [{"type": "command", "command": run, "timeout": 10}])

        codex = json.loads((PLUGIN / ".codex-plugin/plugin.json").read_text(encoding="utf-8"))
        self.assertEqual(codex["hooks"], [])

    def test_binaries_in_the_plugin_are_clean(self):
        self.assertEqual(binary_problems(PLUGIN, self._forbidden_terms()), [])

    def test_binary_checks_reject_hostile_programs(self):
        clean = b"\x7fELF\0\0" + b"/build/x.rs\0/src/crates/y.rs\0console solution\0(home|Users)/[^/]+/\0" + bytes(200)
        program = f"{PROGRAMS}/linux-x86_64/byte-stack"

        def problems(data=clean, rel=program, mode=0o755, digest=None, **limits):
            with tempfile.TemporaryDirectory(dir=self.temp) as folder:
                plugin = Path(folder)
                path = plugin / rel
                path.parent.mkdir(parents=True)
                path.write_bytes(data)
                path.chmod(mode)
                sums = plugin / PROGRAMS / "SHA256SUMS"
                sums.parent.mkdir(parents=True, exist_ok=True)
                name = path.relative_to(plugin / PROGRAMS).as_posix() if rel.startswith(PROGRAMS) else None
                if name:
                    sums.write_text(f"{digest or hashlib.sha256(data).hexdigest()}  {name}\n", encoding="utf-8")
                return [p.rpartition(": ")[2] for p in binary_problems(plugin, self._forbidden_terms(), **limits)]

        self.assertEqual(problems(), [])
        self.assertEqual(problems(max_bytes=len(clean) + 1), [])
        self.assertIn("too large", problems(max_bytes=len(clean)))
        cases = (
            ("forbidden term", b"\x01model: Opus here\0"),
            ("forbidden term", b"\xffsee DeepSeek here\xff"),
            *(("forbidden term", b"\0%s\0" % term) for term in
              (b"opus", b"sonnet", b"haiku", b"fable", b"neon", b"gpt-5", b"sol", b"hy4")),
            ("home path", b"\0/home/%s/.cargo/registry/x.rs\0" % b"someone"),
            ("home path", b"\0/Users/%s/dev/x.rs\0" % b"someone"),
            ("home path", b"\0" + os.fsencode(Path.home()) + b"/x.rs\0"),
            ("pinned cache path", b"\0~/.claude/plugins/cache/market/byte-stack/1.9.2/hooks\0"),
        )
        for problem, extra in cases:
            with self.subTest(extra=extra):
                self.assertEqual(problems(clean + extra), [problem])
                # A binary outside the programs folder, such as an image, gets the same scan.
                self.assertEqual(problems(clean + extra, rel="skills/how/picture.bin"), [problem])
        # A program without a NUL byte is still a program.
        self.assertEqual(problems(b"#!/bin/sh\n# " + os.fsencode(Path.home()) + b"/x\n"), ["home path"])
        self.assertEqual(problems(rel=f"{PROGRAMS}/linux-x86_64/opus"), ["forbidden term in the name"])
        self.assertEqual(problems(rel=f"{PROGRAMS}/linux-riscv64/byte-stack"), ["unknown platform"])
        self.assertEqual(problems(mode=0o644), ["not executable"])
        self.assertEqual(problems(digest="0" * 64), ["SHA256SUMS does not match the programs"])

    @unittest.skipUnless(shutil.which("cargo") and (platform.system(), platform.machine()) == ("Linux", "x86_64"),
                         "needs cargo on Linux x86_64, the default target")
    def test_the_stage_script_puts_a_clean_repeatable_program_in_the_plugin(self):
        checkouts = [self.temp / name / "repo" for name in ("one", "another place")]
        digests = []
        for repo in checkouts:
            (repo / "scripts").mkdir(parents=True)
            script = repo / "scripts/stage-plugin-bins.sh"
            shutil.copy2(ROOT / "scripts/stage-plugin-bins.sh", script)
            shutil.copy2(ROOT / ".gitignore", repo)
            # The real release profile, around a program that panics with its source path inside.
            workspace = (ROOT / "Cargo.toml").read_text(encoding="utf-8")
            profile = re.search(r"(?ms)^\[profile\.release\]\n.*?(?=^\[|\Z)", workspace).group()
            (repo / "Cargo.toml").write_text(
                '[package]\nname = "byte-stack"\nversion = "0.0.0"\nedition = "2024"\n' + profile, encoding="utf-8")
            (repo / "Cargo.lock").write_text(
                'version = 4\n\n[[package]]\nname = "byte-stack"\nversion = "0.0.0"\n', encoding="utf-8")
            (repo / "src").mkdir()
            (repo / "src/main.rs").write_text(
                'fn main() {\n    println!("{}", file!());\n    std::env::args().nth(1).expect("an argument");\n}\n',
                encoding="utf-8")
            env = {**os.environ, "CARGO_NET_OFFLINE": "true"}
            result = subprocess.run(["bash", str(script)], env=env, capture_output=True, text=True, timeout=120)
            self.assertEqual(result.returncode, 0, result.stderr)
            plugin = repo / "plugins/byte-stack"
            self.assertEqual(binary_problems(plugin, self._forbidden_terms()), [])
            program = plugin / PROGRAMS / "linux-x86_64/byte-stack"
            self.assertNotIn(os.fsencode(self.temp), program.read_bytes())
            digests.append(hashlib.sha256(program.read_bytes()).hexdigest())
        self.assertEqual(digests[0], digests[1])

    @unittest.skipUnless("en_US.utf8" in subprocess.run(["locale", "-a"], capture_output=True, text=True).stdout
                         if shutil.which("locale") else False, "needs a locale that sorts unlike C")
    def test_the_stage_script_sorts_the_checksums_the_same_in_every_locale(self):
        repo = self.temp / "repo"
        (repo / "scripts").mkdir(parents=True)
        script = repo / "scripts/stage-plugin-bins.sh"
        shutil.copy2(ROOT / "scripts/stage-plugin-bins.sh", script)
        # C sorts a capital first, and en_US sorts it by its letter.
        for platform_name in ("Zeta", "alpha"):
            other = repo / "plugins/byte-stack" / PROGRAMS / platform_name / "byte-stack"
            other.parent.mkdir(parents=True)
            other.write_bytes(b"x")
        tools = self.temp / "tools"
        tools.mkdir()
        for name, body in (
            ("rustc", "echo /sysroot"),
            ("cargo", 'mkdir -p target/stage/x86_64-unknown-linux-gnu/release\n'
                      'echo x > target/stage/x86_64-unknown-linux-gnu/release/byte-stack'),
        ):
            (tools / name).write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
            (tools / name).chmod(0o755)
        for locale in ("C", "en_US.utf8"):
            with self.subTest(locale=locale):
                self.env.pop("LC_ALL", None)
                self.env.update(PATH=f"{tools}:{os.environ['PATH']}", LC_ALL=locale)
                out = self.command("bash", str(script), "--target", "x86_64-unknown-linux-gnu")
                self.assertEqual([line.split("  ")[1] for line in out.splitlines()],
                                 ["Zeta/byte-stack", "alpha/byte-stack", "linux-x86_64/byte-stack"])

    @unittest.skipUnless((platform.system(), platform.machine()) == ("Linux", "x86_64"),
                         "needs the staged Linux x86_64 program")
    def test_the_launcher_runs_the_plugin_program_without_system_folders_on_path(self):
        plugin = self.temp / "byte-stack"
        shutil.copytree(PLUGIN, plugin)
        empty = self.temp / "empty"
        empty.mkdir()
        runs = self.temp / "runs"
        (runs / "one").mkdir(parents=True)
        self.env = {name: value for name, value in self.env.items() if not name.startswith("BYTE_STACK_")}
        shell = shutil.which("sh")
        for skill in ("bmode", "extract-assets"):
            launch = plugin / "skills" / skill / "bin/launch.sh"
            link = self.temp / f"{skill}.sh"
            link.symlink_to(launch)
            for script in (launch, link):
                for path in ("", str(empty)):
                    with self.subTest(script=script.name, skill=skill, path=path):
                        self.env["PATH"] = path
                        # run-dir-usage needs no other program, so only the launcher can fail here.
                        self.assertIn("in 1 run dirs", self.command(shell, script, "byte-stack", "run-dir-usage", str(runs)))

    @unittest.skipUnless(shutil.which("codex"), "Codex CLI unavailable")
    def test_codex_install(self):
        self.command("codex", "plugin", "marketplace", "add", str(ROOT))
        installed = json.loads(self.command("codex", "plugin", "add", "byte-stack@josh-skills", "--json"))
        listing = json.loads(self.command("codex", "plugin", "list", "--marketplace", "josh-skills", "--json"))
        self.assertTrue(any(p["name"] == "byte-stack" and p["enabled"] for p in listing["installed"]))
        cached = Path(installed["installedPath"])
        self.assertFalse((self.project / ".byte-stack").exists())
        self.assertEqual(json.loads((cached / ".codex-plugin/plugin.json").read_text())["hooks"], [])
        launch = cached / "skills/bmode/bin/launch.sh"
        self.assertTrue(launch.is_file())
        self.assertEqual(list(cached.rglob("*.py")), [])
        self.assertTrue((cached / "skills/capture-playbook/SKILL.md").is_file())
        self.assertTrue((cached / "skills/extract-assets/SKILL.md").is_file())
        self.assertTrue((cached / "skills/issue-queue/references/child-brief.md").is_file())
        self.assertTrue((cached / "skills/audit/SKILL.md").is_file())
        self.assertTrue((cached / "agents/auditor.md").is_file())
        self.assertTrue((cached / "agents/refuter.md").is_file())
        self.assertIn("ByteStackCapturePayload",
                      self.command("sh", launch, "byte-stack", "capture-playbook", "schema"))
        self.assertIn("ByteStackExtractCandidates",
                      self.command("sh", cached / "skills/extract-assets/bin/launch.sh", "byte-stack", "extract-assets", "schema"))
        self.assertIn("bundled\t", self.command("sh", launch, "byte-stack", "assets", "resolve", "playbooks", "investigation.md"))
        self.assertIn("ok:", self.command("sh", launch, "byte-stack", "assets", "check"))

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
