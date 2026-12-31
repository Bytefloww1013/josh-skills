"""Tests for the byte-stack audit skill, its agents, and `byte-stack audit`."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import git_env  # drops the variables that Git sets for its own hooks
from test_byte_stack_routing import host_program

ROOT = Path(__file__).resolve().parents[1]
# macOS has no call that says which cores this process may use.
CORES = len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else os.cpu_count() or 1
PLUGIN = ROOT / "plugins/byte-stack"
SKILL = PLUGIN / "skills/audit"
LAUNCH = PLUGIN / "skills/bmode/bin/launch.sh"
AGENTS_DIR = PLUGIN / "agents"
DOCS_REVIEW_LINES = (PLUGIN / "skills/docs-review/SKILL.md").read_text(encoding="utf-8").splitlines()


def docs_review_line(quote: str) -> int:
    """Return the number of the only line of docs-review that holds a quote."""
    (line,) = [number for number, text in enumerate(DOCS_REVIEW_LINES, 1) if quote in text]
    return line


REFUTER_LINE = docs_review_line("Give an independent refuter the quotes and locations")
POST_LINE = docs_review_line("Honor `--no-post` and omit empty reports from the tracker.")


def complete_log(text):
    """Return a complete log of the tests: the text, and the line that `audit tests` writes after it."""
    return f"{text}=== end of the log, {len(text.encode())} bytes ===\n"


BEFORE_OK_LOG = complete_log("Ran 1 test in 0.001s\n\nOK\n")


def parse_frontmatter(text: str) -> tuple[dict[str, str], str]:
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        raise AssertionError("missing opening frontmatter fence")
    end_idx = next((i for i in range(1, len(lines)) if lines[i].strip() == "---"), None)
    if end_idx is None:
        raise AssertionError("missing closing frontmatter fence")
    meta: dict[str, str] = {}
    for line in lines[1:end_idx]:
        if ":" not in line or line.startswith((" ", "\t", "#")):
            continue
        key, _, val = line.partition(":")
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        meta[key.strip()] = val
    return meta, "\n".join(lines[end_idx + 1 :])


def run_audit(launch: Path, *args: str, path: Path | None = None) -> subprocess.CompletedProcess[str]:
    """Run the audit of the plugin that holds this launcher. A synthetic plugin has no program of its own."""
    return subprocess.run(
        ["/bin/sh", str(launch), "byte-stack", "audit", *args],
        capture_output=True,
        text=True,
        env={**os.environ, "BYTE_STACK_BIN": str(host_program()), "PATH": str(path or os.environ["PATH"])},
        check=False,
    )


def git_cmd(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    for key in git_env.GIT_ENV_DROP:
        env.pop(key, None)
    env.setdefault("GIT_AUTHOR_NAME", "Test")
    env.setdefault("GIT_AUTHOR_EMAIL", "test@example.com")
    env.setdefault("GIT_COMMITTER_NAME", "Test")
    env.setdefault("GIT_COMMITTER_EMAIL", "test@example.com")
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )


def summary_lines(report_text: str) -> list[str]:
    match = re.search(r"^## Summary\n(.*?)(?:\n## |\Z)", report_text, re.M | re.S)
    if not match:
        raise AssertionError("report missing ## Summary section")
    return [line for line in match.group(1).splitlines() if line.strip()]


def section_text(report_text: str, heading: str) -> str:
    match = re.search(rf"^## {re.escape(heading)}\n(.*?)(?:\n## |\Z)", report_text, re.M | re.S)
    if not match:
        raise AssertionError(f"report missing ## {heading} section")
    return match.group(1)


def build_synthetic_plugin(base: Path, *, source_mode: bool = False) -> tuple[Path, Path]:
    """Create a synthetic byte-stack plugin (and optionally a source git repo around it)."""
    if source_mode:
        repo = base / "repo"
        plugin = repo / "plugins/byte-stack"
    else:
        repo = base
        plugin = base / "byte-stack"
    (plugin / ".claude-plugin").mkdir(parents=True)
    (plugin / ".claude-plugin/plugin.json").write_text(
        json.dumps({"name": "byte-stack", "version": "0.1.0"}) + "\n",
        encoding="utf-8",
    )
    (plugin / "skills/bmode/bin").mkdir(parents=True)
    (plugin / "skills/audit/references").mkdir(parents=True)
    (plugin / "skills/audit/SKILL.md").write_text(
        "---\nname: audit\ndescription: Audit helper.\ndisable-model-invocation: true\n---\n"
        "Only the user starts this. Uses `references/reviewer.md`, `references/refuter.md`.\n",
        encoding="utf-8",
    )
    (plugin / "skills/audit/agents").mkdir(parents=True)
    (plugin / "skills/audit/agents/openai.yaml").write_text(
        "policy:\n  allow_implicit_invocation: false\n",
        encoding="utf-8",
    )
    shutil.copy2(LAUNCH, plugin / "skills/bmode/bin/launch.sh")
    shutil.copy2(SKILL / "references/reviewer.md", plugin / "skills/audit/references/reviewer.md")
    shutil.copy2(SKILL / "references/refuter.md", plugin / "skills/audit/references/refuter.md")

    (plugin / "skills/bmode/playbooks").mkdir(parents=True)
    (plugin / "skills/bmode/references/briefs").mkdir(parents=True)
    (plugin / "skills/bmode/SKILL.md").write_text(
        "---\nname: bmode\ndescription: Bmode router.\ndisable-model-invocation: true\n---\n"
        "Only the user starts this.\n",
        encoding="utf-8",
    )
    (plugin / "skills/bmode/agents").mkdir(parents=True)
    (plugin / "skills/bmode/agents/openai.yaml").write_text(
        "policy:\n  allow_implicit_invocation: false\n",
        encoding="utf-8",
    )
    (plugin / "skills/bmode/playbooks/feature.md").write_text("# Feature\nUse when: Build feature.\n", encoding="utf-8")
    (plugin / "skills/bmode/references/briefs/unmentioned-brief.md").write_text("# Brief\n", encoding="utf-8")
    (plugin / "CHANGELOG.md").write_text("- mentions orphan.md and only-changelog.md\n", encoding="utf-8")
    (plugin / "NOTICE").write_text("mentions only-notice.md\n", encoding="utf-8")

    (plugin / "skills/alpha/references").mkdir(parents=True)
    (plugin / "skills/alpha/scripts").mkdir(parents=True)
    (plugin / "skills/alpha/SKILL.md").write_text(
        "---\nname: alpha\ndescription: Alpha skill.\n---\n"
        "Run `<dir>/scripts/named_path.py` and read `references/noext`.\n"
        "Helper prose word is helper.\n"
        "Do not match my-scripts/xhostile.py or hostile.py.bak.\n"
        "Optional `references/missing-opt.md`.\n"
        "Required `references/missing-req.md` and `byte-stack:ghost`.\n",
        encoding="utf-8",
    )
    (plugin / "skills/alpha/scripts/named_path.py").write_text("print('ok')\n", encoding="utf-8")
    (plugin / "skills/alpha/scripts/hostile.py").write_text("print('hostile')\n", encoding="utf-8")
    (plugin / "skills/alpha/scripts/stem_tool.py").write_text("print('stem')\n", encoding="utf-8")
    (plugin / "skills/alpha/references/noext.md").write_text("# Noext\n", encoding="utf-8")
    (plugin / "skills/alpha/references/orphan.md").write_text("# Orphan\n", encoding="utf-8")
    (plugin / "skills/alpha/references/only-changelog.md").write_text("# Only changelog\n", encoding="utf-8")
    (plugin / "skills/alpha/references/only-notice.md").write_text("# Only notice\n", encoding="utf-8")
    (plugin / "skills/alpha/references/helper.md").write_text("# Helper\n", encoding="utf-8")
    (plugin / "skills/alpha/references/foo-bar.md").write_text("# Foo bar\n", encoding="utf-8")
    (plugin / "skills/alpha/scripts/caller.py").write_text(
        "NAME = 'foo-bar'\nOTHER = 'stem_tool'\n",
        encoding="utf-8",
    )
    (plugin / "skills/alpha/SKILL.md").write_text(
        (plugin / "skills/alpha/SKILL.md").read_text(encoding="utf-8") + "Run `scripts/caller.py`.\n",
        encoding="utf-8",
    )

    if source_mode:
        (repo / "tests").mkdir(parents=True)
        (repo / "tests/test_byte_stack_routing.py").write_text("", encoding="utf-8")
        (repo / "tests/test_sample.py").write_text(
            "import unittest\n"
            "class SampleTest(unittest.TestCase):\n"
            "    def test_ok(self):\n"
            "        self.assertTrue(True)\n",
            encoding="utf-8",
        )
        (repo / "scripts").mkdir()
        (repo / "scripts/verify.sh").write_text("echo tests/test_sample.py\n", encoding="utf-8")
        assert git_cmd(repo, "init", "-q").returncode == 0
        assert git_cmd(repo, "add", "-A").returncode == 0
        assert git_cmd(repo, "commit", "-qm", "init").returncode == 0
    return repo, plugin


class AuditContractTests(unittest.TestCase):
    def test_skill_frontmatter_policy_and_lines(self):
        text = (SKILL / "SKILL.md").read_text(encoding="utf-8")
        lines = text.splitlines()
        self.assertLessEqual(len(lines), 60)
        self.assertNotIn("—", text)
        self.assertNotRegex(text, r"(^|[^.a-z_-])evals/")

        meta, body = parse_frontmatter(text)
        allowed = {"name", "description", "allowed-tools", "disable-model-invocation", "argument-hint", "paths"}
        self.assertEqual(set(meta) - allowed, set())
        self.assertEqual(meta.get("name"), "audit")
        self.assertEqual(meta.get("disable-model-invocation"), "true")
        hint = meta.get("argument-hint", "")
        for token in ("<skill>", "bmode [<playbook>]", "--full", "--paid", "--approve", "--help"):
            self.assertIn(token, hint)

        desc = meta.get("description", "")
        self.assertTrue(desc.endswith("Manual only (/audit)."), desc)
        self.assertNotRegex(desc, r"(?i)\buse (?:when|for|to|on)\b")
        self.assertRegex(desc, r"\bNot for\b")
        self.assertIn("docs-review", desc)
        self.assertIn("Only the user starts", body)
        self.assertIn("playbooks/eval.md", body)
        self.assertIn("references/plugin-evals.md", body)
        self.assertIn('bin/launch.sh" byte-stack audit`', body)
        self.assertIn("settle", body)
        self.assertIn("`<script> tests <RUN_DIR>`", body)
        self.assertIn("findings with no proposed change", body)
        self.assertIn("section removal candidates", body)
        self.assertIn("Never edit any file outside `plugins/byte-stack/`", body)

        policy = (SKILL / "agents/openai.yaml").read_text(encoding="utf-8")
        self.assertRegex(policy, r"(?m)^policy:\s*\n\s+allow_implicit_invocation:\s*false\s*$")

    def test_agent_files_valid_frontmatter(self):
        for name in ("auditor", "refuter"):
            path = AGENTS_DIR / f"{name}.md"
            self.assertTrue(path.is_file(), path)
            text = path.read_text(encoding="utf-8")
            self.assertNotIn("—", text)
            self.assertNotRegex(text, r"(^|[^.a-z_-])evals/")
            meta, _body = parse_frontmatter(text)
            self.assertEqual(meta.get("name"), name)
            self.assertTrue(meta.get("description"))
            self.assertEqual(meta.get("subagent"), "true")
            self.assertEqual(meta.get("mainAgent"), "false")
            self.assertNotIn("tools", meta)

    def test_help_text_exact_and_wins_over_other_args(self):
        res = run_audit(LAUNCH, "--help")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(res.stderr, "")
        help_text = res.stdout
        for needle in ("Usage:", "<skill>", "bmode [<playbook>]", "--full", "--paid", "--approve", "--help", "-h"):
            self.assertIn(needle, help_text)
        self.assertNotIn("Audit:", help_text)
        self.assertNotIn("## Summary", help_text)

        for argv in (("-h",), ("--full", "../bad", "--help"), ("plan", "alpha", "beta", "-h"), ("plan", "bmode", "feature", "--help")):
            with self.subTest(argv=argv):
                other = run_audit(LAUNCH, *argv)
                self.assertEqual(other.returncode, 0)
                self.assertEqual(other.stdout, help_text)
                self.assertEqual(other.stderr, "")


class GitHelperTests(unittest.TestCase):
    def test_git_cmd_writes_to_the_folder_and_not_to_the_repository_of_the_variables(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, other = Path(tmp) / "repo", Path(tmp) / "other"
            for folder in (repo, other):
                folder.mkdir()
                self.assertEqual(git_cmd(folder, "init", "-q").returncode, 0)
            (repo / "a.txt").write_text("a\n", encoding="utf-8")
            before = sorted(other.rglob("*"))
            redirects = git_env.redirects(other)
            with mock.patch.dict(os.environ, redirects):
                self.assertEqual(git_cmd(repo, "add", "-A").returncode, 0)
                self.assertEqual(git_cmd(repo, "commit", "-qm", "init").returncode, 0)
            self.assertEqual(git_cmd(repo, "ls-tree", "--name-only", "HEAD").stdout, "a.txt\n")
            self.assertEqual(sorted(other.rglob("*")), before)


class AuditBriefTemplateTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir="/var/tmp" if Path("/var/tmp").is_dir() else None)
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        _repo, self.plugin = build_synthetic_plugin(self.tmp / "inst")
        self.script = self.plugin / "skills/bmode/bin/launch.sh"
        self.run_dir = self.tmp / "run"

    def report_with_finding(self, quote: str, claim: str = "c1") -> subprocess.CompletedProcess[str]:
        """Plan an audit of a skill that contains `quote`, record a finding on it, and run `report`."""
        skill = self.plugin / "skills/alpha/SKILL.md"
        text = skill.read_text(encoding="utf-8") + quote + "\n"
        skill.write_text(text, encoding="utf-8")
        planned = run_audit(self.script, "plan", "alpha", "--out", str(self.run_dir))
        self.assertEqual(planned.returncode, 0, planned.stderr)
        finding = {
            "kind": "broken flow",
            "severity": "Low",
            "confidence": "medium",
            "path": "skills/alpha/SKILL.md",
            "line": len(text.splitlines()),
            "quote": quote,
            "claim": claim,
            "proposed": "p1",
            "removal_candidate": False,
        }
        (self.run_dir / "findings-1.json").write_text(
            json.dumps({"group": 1, "status": "COMPLETE", "inline": False, "findings": [finding]}),
            encoding="utf-8",
        )
        return run_audit(self.script, "report", str(self.run_dir))

    def refuter_claim(self) -> dict[str, str]:
        brief = (self.run_dir / "refute-brief.md").read_text(encoding="utf-8")
        claims = json.loads(section_text(brief, "Findings to check").split("```json\n")[1].split("```")[0])
        self.assertEqual(len(claims), 1)
        return claims[0]

    def test_refuter_brief_keeps_placeholder_text_from_a_finding(self):
        quote = "Fill `{{PLACEHOLDER}}` and `{{REFUTE_OUT}}` in the brief."
        claim = "Nothing fills {{PLACEHOLDER}} or {{CLAIMS_JSON}}."
        res = self.report_with_finding(quote, claim)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn(quote, (self.run_dir / "refute-brief.md").read_text(encoding="utf-8"))
        written = self.refuter_claim()
        self.assertEqual(written["quote"], quote)
        self.assertEqual(written["claim"], claim)

    def test_refuter_brief_keeps_backslashes_from_a_finding(self):
        quote = r"Match \g<0>, \1 and C:\new\{{PLACEHOLDER}}."
        res = self.report_with_finding(quote)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(self.refuter_claim()["quote"], quote)

    def test_one_value_does_not_fill_a_placeholder_inside_another(self):
        run_dir = self.tmp / "run-{{FILE_LIST}}"
        res = run_audit(self.script, "plan", "alpha", "--out", str(run_dir))
        self.assertEqual(res.returncode, 0, res.stderr)
        brief = (run_dir / "brief-1.md").read_text(encoding="utf-8")
        self.assertIn(f"`{run_dir / 'plugin'}`", brief)
        self.assertIn(f"`{run_dir / 'findings-1.json'}`", brief)
        self.assertEqual(brief.count("  - `skills/alpha/SKILL.md` ("), 1)

    def add_unfilled_placeholder(self, template_name: str, placeholder: str = "{{NO_VALUE}}") -> None:
        with (self.plugin / "skills/audit/references" / template_name).open("a", encoding="utf-8") as template:
            template.write(f"\n{placeholder}\n")

    def test_reviewer_template_placeholder_without_a_value_stops_the_audit(self):
        self.add_unfilled_placeholder("reviewer.md")
        res = run_audit(self.script, "plan", "alpha", "--out", str(self.run_dir))
        self.assertEqual(res.returncode, 2)
        self.assertIn("template placeholder left unfilled", res.stderr)
        self.assertNotIn("NO_VALUE", res.stderr)
        self.assertFalse((self.run_dir / "brief-1.md").exists())

    def test_a_misspelled_template_placeholder_stops_the_audit(self):
        template = self.plugin / "skills/audit/references/reviewer.md"
        original = template.read_text(encoding="utf-8")
        for placeholder in ("{{NO_VALUE_2}}", "{{no_value}}", "{{ GROUP }}"):
            with self.subTest(placeholder=placeholder):
                template.write_text(original, encoding="utf-8")
                self.add_unfilled_placeholder("reviewer.md", placeholder)
                run_dir = Path(tempfile.mkdtemp(dir=self.tmp)) / "run"
                res = run_audit(self.script, "plan", "alpha", "--out", str(run_dir))
                self.assertEqual(res.returncode, 2)
                self.assertFalse((run_dir / "brief-1.md").exists())

    def test_refuter_template_placeholder_without_a_value_stops_the_audit(self):
        self.add_unfilled_placeholder("refuter.md")
        res = self.report_with_finding("A quote with {{PLACEHOLDER}}.")
        self.assertEqual(res.returncode, 2)
        self.assertIn("template placeholder left unfilled", res.stderr)
        self.assertNotIn("NO_VALUE", res.stderr)
        self.assertNotIn("PLACEHOLDER", res.stderr)
        self.assertFalse((self.run_dir / "refute-brief.md").exists())

class AuditInvocationAndStaticTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir="/var/tmp" if Path("/var/tmp").is_dir() else None)
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)

    def test_standalone_install_refuses_cleanly(self):
        standalone = self.tmp / "standalone/skills/bmode/bin/launch.sh"
        standalone.parent.mkdir(parents=True)
        shutil.copy2(LAUNCH, standalone)
        (standalone.parents[1] / "SKILL.md").write_text("---\nname: bmode\n---\n", encoding="utf-8")
        res = run_audit(standalone, "plan", "alpha", "--out", str(self.tmp / "run"))
        self.assertEqual(res.returncode, 2)
        self.assertEqual(res.stderr.strip(), "audit needs the byte-stack plugin around it")

    def test_invocation_errors_and_hostile_names_never_echo_input(self):
        out = str(self.tmp / "run")

        empty = run_audit(LAUNCH)
        self.assertEqual(empty.returncode, 2)
        self.assertIn("audit", empty.stderr)

        no_target = run_audit(LAUNCH, "plan", "--out", out)
        self.assertEqual(no_target.returncode, 2)
        self.assertIn("sharpen", no_target.stderr)

        full_with_name = run_audit(LAUNCH, "plan", "--full", "sharpen", "--out", out)
        self.assertEqual(full_with_name.returncode, 2)
        self.assertIn("--full takes no skill name", full_with_name.stderr)

        two_names = run_audit(LAUNCH, "plan", "sharpen", "init", "--out", out)
        self.assertEqual(two_names.returncode, 2)

        playbook = run_audit(LAUNCH, "plan", "feature", "--out", out)
        self.assertEqual(playbook.returncode, 2)
        self.assertIn("unknown skill", playbook.stderr)
        self.assertIn("bmode", playbook.stderr)

        typo = run_audit(LAUNCH, "plan", "sharpn", "--out", out)
        self.assertEqual(typo.returncode, 2)
        self.assertIn("sharpen", typo.stderr)
        self.assertNotIn("sharpn", typo.stderr)

        hostile_inputs = (
            "../x",
            "/abs/x",
            "sharpen/",
            "byte-stack:sharpen",
            "SHARPEN",
            "x.md",
            "",
            "sharpen\n",
            "sharpen;rm -rf /tmp/x",
            "not-a-skill-zzqq",
        )
        for bad in hostile_inputs:
            with self.subTest(bad=bad):
                res = run_audit(LAUNCH, "plan", bad, "--out", out)
                self.assertEqual(res.returncode, 2)
                if bad:
                    self.assertNotIn(bad, res.stderr)
                    self.assertNotIn(repr(bad), res.stderr)

        bad_flag = run_audit(LAUNCH, "plan", "--evil-flag", "--out", out)
        self.assertEqual(bad_flag.returncode, 2)
        self.assertNotIn("--evil-flag", bad_flag.stderr)

    def test_paid_and_approve_flag_combinations(self):
        combos = (
            ("docs-review", "--paid"),
            ("docs-review", "--approve"),
            ("docs-review", "--paid", "--approve"),
            ("docs-review", "--approve", "--paid"),
            ("--full", "--paid"),
            ("--full", "--approve"),
            ("--full", "--paid", "--approve"),
            ("--paid", "--approve", "--full"),
        )
        for idx, flags in enumerate(combos):
            with self.subTest(flags=flags):
                run_dir = self.tmp / f"combo-{idx}"
                res = run_audit(LAUNCH, "plan", *flags, "--out", str(run_dir))
                self.assertEqual(res.returncode, 0, res.stderr)
                plan = json.loads((run_dir / "plan.json").read_text(encoding="utf-8"))
                self.assertEqual(plan["paid"], "--paid" in flags)
                self.assertEqual(plan["approve"], "--approve" in flags)
                self.assertEqual(plan["full"], "--full" in flags)

    def test_synthetic_static_checks_unreferenced_dangling_and_size(self):
        _repo, plugin = build_synthetic_plugin(self.tmp / "syn", source_mode=False)
        # Add size-threshold triggers to alpha.
        (plugin / "skills/alpha/SKILL.md").write_text(
            "---\nname: alpha\ndescription: " + ("x" * 1050) + "\n---\n"
            + (plugin / "skills/alpha/SKILL.md").read_text(encoding="utf-8").split("---\n", 2)[2]
            + ("\nline" * 505) + "\n",
            encoding="utf-8",
        )
        (plugin / "skills/alpha/references/long.md").write_text("# Long\n" + ("word\n" * 110), encoding="utf-8")
        (plugin / "skills/alpha/SKILL.md").write_text(
            (plugin / "skills/alpha/SKILL.md").read_text(encoding="utf-8") + "Read `references/long.md`.\n",
            encoding="utf-8",
        )

        run_dir = self.tmp / "syn-run"
        res = run_audit(plugin / "skills/bmode/bin/launch.sh", "plan", "--full", "--out", str(run_dir))
        self.assertEqual(res.returncode, 0, res.stderr)
        data = json.loads((run_dir / "static.json").read_text(encoding="utf-8"))
        findings = data["findings"]

        unreferenced = {f["path"] for f in findings if f["kind"] == "unreferenced file"}
        self.assertIn("skills/alpha/references/orphan.md", unreferenced)
        self.assertIn("skills/alpha/references/only-changelog.md", unreferenced)
        self.assertIn("skills/alpha/references/only-notice.md", unreferenced)
        self.assertIn("skills/alpha/references/helper.md", unreferenced)
        self.assertIn("skills/alpha/scripts/hostile.py", unreferenced)

        self.assertNotIn("skills/alpha/scripts/named_path.py", unreferenced)
        self.assertNotIn("skills/alpha/references/noext.md", unreferenced)
        self.assertNotIn("skills/alpha/references/foo-bar.md", unreferenced)
        self.assertNotIn("skills/alpha/scripts/stem_tool.py", unreferenced)
        self.assertNotIn("skills/bmode/references/briefs/unmentioned-brief.md", unreferenced)
        self.assertNotIn("skills/bmode/playbooks/feature.md", unreferenced)

        dangling = {(f["severity"], f["problem"]) for f in findings if f["kind"] == "dangling reference"}
        self.assertTrue(any(sev == "Info" and "missing-opt.md" in prob for sev, prob in dangling))
        self.assertTrue(any(sev == "Low" and "missing-req.md" in prob for sev, prob in dangling))
        self.assertTrue(any(sev == "Low" and "byte-stack:ghost" in prob for sev, prob in dangling))

        size_probs = [f["problem"] for f in findings if f["kind"] == "size"]
        self.assertTrue(any("1050 characters (limit 250)" in p for p in size_probs))
        self.assertTrue(any("500" in p for p in size_probs))
        self.assertTrue(any("111 lines" in p or "no contents list" in p for p in size_probs))

        invocation = {(f["severity"], f["path"], f["problem"]) for f in findings if f["kind"] == "invocation"}
        self.assertEqual({severity for severity, _, _ in invocation}, {"Low"})
        for path, part in (
            ("skills/alpha/SKILL.md", "does not set `disable-model-invocation`"),
            ("skills/alpha/SKILL.md", "has no `agents/openai.yaml`"),
            ("skills/audit/agents/openai.yaml", "has no `interface` block"),
            ("skills/audit/SKILL.md", "does not end with `Manual only (/audit).`"),
            ("skills/bmode/SKILL.md", "does not end with `Manual only (/bmode).`"),
        ):
            with self.subTest(path=path, part=part):
                self.assertTrue(any(where == path and part in problem for _, where, problem in invocation), invocation)
        self.assertEqual(data["model_invocable_description_chars"], 1050)
        self.assertGreater(data["total_description_chars"], 1050)

    def test_real_plugin_plan_full_is_deterministic_balanced_and_relative(self):
        d1 = self.tmp / "full-1"
        d2 = self.tmp / "full-2"
        self.assertEqual(run_audit(LAUNCH, "plan", "--full", "--out", str(d1)).returncode, 0)
        self.assertEqual(run_audit(LAUNCH, "plan", "--full", "--out", str(d2)).returncode, 0)
        s1 = (d1 / "static.json").read_text(encoding="utf-8")
        s2 = (d2 / "static.json").read_text(encoding="utf-8")
        self.assertEqual(s1, s2)
        static_data = json.loads(s1)
        for item in static_data["findings"]:
            self.assertFalse(item["path"].startswith("/"), item["path"])
        self.assertNotIn(str(ROOT), s1)

        plan = json.loads((d1 / "plan.json").read_text(encoding="utf-8"))
        groups = plan["groups"]
        self.assertLessEqual(len(groups), 4)
        assigned = [entry["path"] for g in groups for entry in g]
        expected_md = sorted(
            p.relative_to(PLUGIN).as_posix()
            for p in list((PLUGIN / "skills").rglob("*.md")) + list((PLUGIN / "agents").glob("*.md"))
            if "__pycache__" not in p.parts
        )
        self.assertEqual(sorted(assigned), expected_md)
        self.assertEqual(len(assigned), len(set(assigned)))

    def test_refuses_run_dir_inside_git_checkout(self):
        repo = self.tmp / "gitrepo"
        repo.mkdir()
        self.assertEqual(git_cmd(repo, "init", "-q").returncode, 0)
        inside = repo / "audit-out"
        res = run_audit(LAUNCH, "plan", "docs-review", "--out", str(inside))
        self.assertEqual(res.returncode, 2)
        self.assertIn("outside any Git checkout", res.stderr)

        link = self.tmp / "link-out"
        link.symlink_to(repo)
        res_link = run_audit(LAUNCH, "plan", "docs-review", "--out", str(link))
        self.assertEqual(res_link.returncode, 2)

    def test_playbook_mode_invocation_errors_and_hostile_names(self):
        out = str(self.tmp / "pb-run")

        # bmode without playbook stays unchanged: covers all bundled playbooks.
        bmode_dir = self.tmp / "bmode-all"
        self.assertEqual(run_audit(LAUNCH, "plan", "bmode", "--out", str(bmode_dir)).returncode, 0)
        bmode_plan = json.loads((bmode_dir / "plan.json").read_text(encoding="utf-8"))
        self.assertEqual(bmode_plan["playbook"], "")
        bmode_paths = {item["path"] for g in bmode_plan["groups"] for item in g}
        expected_playbooks = {
            p.relative_to(PLUGIN).as_posix()
            for p in (PLUGIN / "skills/bmode/playbooks").glob("*.md")
        }
        self.assertTrue(expected_playbooks.issubset(bmode_paths))
        self.assertIn("pr85-fires", bmode_plan["eval_coverage"]["cases"])

        # bmode <playbook> assigns exactly SKILL.md and the named playbook.
        feat_dir = self.tmp / "bmode-feat"
        self.assertEqual(run_audit(LAUNCH, "plan", "bmode", "feature", "--out", str(feat_dir)).returncode, 0)
        feat_plan = json.loads((feat_dir / "plan.json").read_text(encoding="utf-8"))
        self.assertEqual(feat_plan["target"], "bmode")
        self.assertEqual(feat_plan["playbook"], "feature")
        self.assertEqual(len(feat_plan["groups"]), 1)
        self.assertEqual(
            [item["path"] for item in feat_plan["groups"][0]],
            ["skills/bmode/SKILL.md", "skills/bmode/playbooks/feature.md"],
        )
        brief_text = (feat_dir / "brief-1.md").read_text(encoding="utf-8")
        self.assertIn("skills/bmode/SKILL.md", brief_text)
        self.assertIn("skills/bmode/playbooks/feature.md", brief_text)
        self.assertNotIn("skills/bmode/playbooks/bug-fix.md", brief_text)

        # --paid and --approve combine with bmode <playbook> in any position.
        combos = (
            ("bmode", "feature", "--paid"),
            ("bmode", "feature", "--approve"),
            ("bmode", "feature", "--paid", "--approve"),
            ("--paid", "--approve", "bmode", "feature"),
            ("bmode", "--approve", "feature", "--paid"),
        )
        for idx, flags in enumerate(combos):
            with self.subTest(flags=flags):
                cdir = self.tmp / f"pb-combo-{idx}"
                res = run_audit(LAUNCH, "plan", *flags, "--out", str(cdir))
                self.assertEqual(res.returncode, 0, res.stderr)
                plan = json.loads((cdir / "plan.json").read_text(encoding="utf-8"))
                self.assertEqual(plan["target"], "bmode")
                self.assertEqual(plan["playbook"], "feature")
                self.assertEqual(plan["paid"], "--paid" in flags)
                self.assertEqual(plan["approve"], "--approve" in flags)

        # Unknown playbook lists valid keys (and up to 3 close matches) without echoing input.
        unknown = run_audit(LAUNCH, "plan", "bmode", "nosuchkey", "--out", out)
        self.assertEqual(unknown.returncode, 2)
        self.assertIn("unknown playbook", unknown.stderr)
        self.assertIn("Valid playbooks:", unknown.stderr)
        self.assertIn("feature", unknown.stderr)
        self.assertNotIn("nosuchkey", unknown.stderr)

        typo = run_audit(LAUNCH, "plan", "bmode", "featrue", "--out", out)
        self.assertEqual(typo.returncode, 2)
        self.assertIn("unknown playbook", typo.stderr)
        self.assertIn("Close matches:", typo.stderr)
        self.assertIn("feature", typo.stderr)
        self.assertNotIn("featrue", typo.stderr)

        # Second name after any skill other than bmode.
        for other_skill in ("sharpen", "docs-review"):
            with self.subTest(other_skill=other_skill):
                res = run_audit(LAUNCH, "plan", other_skill, "feature", "--out", out)
                self.assertEqual(res.returncode, 2)
                self.assertIn("only bmode accepts a playbook name", res.stderr)
                self.assertNotIn(other_skill, res.stderr)
                self.assertNotIn("feature", res.stderr)

        # Three or more names, and --full with any name(s).
        for argv, needle in (
            (("plan", "bmode", "feature", "extra", "--out", out), "usage error"),
            (("plan", "sharpen", "alpha", "beta", "--out", out), "usage error"),
            (("plan", "--full", "bmode", "feature", "--out", out), "--full takes no skill name"),
            (("plan", "--full", "feature", "--out", out), "--full takes no skill name"),
        ):
            with self.subTest(argv=argv):
                res = run_audit(LAUNCH, *argv)
                self.assertEqual(res.returncode, 2)
                self.assertIn(needle, res.stderr)
                self.assertNotIn("extra", res.stderr)
                self.assertNotIn("beta", res.stderr)

        # Hostile second names are rejected by the name pattern before lookup.
        hostile_playbooks = (
            "../x",
            "/abs/x",
            "feature/",
            "byte-stack:feature",
            "FEATURE",
            "feature.md",
            "x.md",
            "",
            "feature\n",
            "feature;rm -rf /tmp/x",
        )
        for bad in hostile_playbooks:
            with self.subTest(bad=bad):
                res = run_audit(LAUNCH, "plan", "bmode", bad, "--out", out)
                self.assertEqual(res.returncode, 2)
                self.assertIn("invalid playbook name", res.stderr)
                if bad:
                    self.assertNotIn(bad, res.stderr)
                    self.assertNotIn(repr(bad), res.stderr)

    def test_playbook_mode_static_checks_scoped_to_playbook_and_bmode_skill(self):
        _repo, plugin = build_synthetic_plugin(self.tmp / "pbsyn", source_mode=False)
        (plugin / "skills/bmode/references/orphan-shared.md").write_text("# Orphan\n", encoding="utf-8")
        cards = plugin / "skills/bmode/references/principles"
        cards.mkdir()
        (cards / "principle-real.md").write_text("# Real\n", encoding="utf-8")
        # A skill folder with the name of a principle is not a card.
        (plugin / "skills/principle-ghost").mkdir()
        (plugin / "skills/principle-ghost/SKILL.md").write_text("# Ghost\n", encoding="utf-8")
        (plugin / "skills/bmode/scripts").mkdir(parents=True)
        (plugin / "skills/bmode/scripts/orphan_script.py").write_text("print('orphan')\n", encoding="utf-8")
        (plugin / "skills/bmode/playbooks/feature.md").write_text(
            "---\n"
            "skills: alpha, ghost-fm\n"
            "principles: principle-real, principle-ghost\n"
            "optional-companions: ghost-opt, arch-skills:something\n"
            "---\n\n"
            "# Feature\n\n"
            "Use when: Build feature.\n\n"
            "Read `references/missing-pb.md`, run `scripts/missing_pb.py`, and invoke `byte-stack:ghost`.\n",
            encoding="utf-8",
        )
        (plugin / "skills/bmode/playbooks/other.md").write_text(
            "# Other\nUse when: Other.\nRead `references/only-in-other.md`.\n",
            encoding="utf-8",
        )
        run_dir = self.tmp / "pbsyn-run"
        script = plugin / "skills/bmode/bin/launch.sh"
        self.assertEqual(run_audit(script, "plan", "bmode", "feature", "--out", str(run_dir)).returncode, 0)
        self.assertEqual(run_audit(script, "report", str(run_dir)).returncode, 0)

        plan = json.loads((run_dir / "plan.json").read_text(encoding="utf-8"))
        self.assertEqual(
            [item["path"] for g in plan["groups"] for item in g],
            ["skills/bmode/SKILL.md", "skills/bmode/playbooks/feature.md"],
        )
        static = json.loads((run_dir / "static.json").read_text(encoding="utf-8"))
        findings = static["findings"]
        self.assertFalse(any(f["kind"] == "unreferenced file" for f in findings))
        self.assertFalse(any("only-in-other.md" in f["problem"] for f in findings))
        self.assertFalse(any("arch-skills:something" in f["problem"] for f in findings))

        dangling = {(f["path"], f["severity"], f["problem"]) for f in findings if f["kind"] == "dangling reference"}
        pb_path = "skills/bmode/playbooks/feature.md"
        self.assertTrue(any(p == pb_path and sev == "Low" and "missing-pb.md" in prob for p, sev, prob in dangling))
        self.assertTrue(any(p == pb_path and sev == "Low" and "missing_pb.py" in prob for p, sev, prob in dangling))
        self.assertTrue(any(p == pb_path and sev == "Low" and "byte-stack:ghost" in prob for p, sev, prob in dangling))
        self.assertTrue(any(p == pb_path and sev == "Low" and "ghost-fm" in prob for p, sev, prob in dangling))
        self.assertTrue(any(p == pb_path and sev == "Info" and "ghost-opt" in prob for p, sev, prob in dangling))
        self.assertIn((pb_path, "Low", "Declared principle `principle-ghost` is not bundled."), dangling)
        self.assertFalse(any("principle-real" in prob for _, _, prob in dangling))

        report_md = (run_dir / "report.md").read_text(encoding="utf-8")
        coverage = section_text(report_md, "Coverage and passes not run")
        self.assertIn("Unreferenced-file checks: skipped in playbook mode", coverage)
        self.assertIn("cannot prove a shared file unused", coverage)


class AuditReportAndApplyTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir="/var/tmp" if Path("/var/tmp").is_dir() else None)
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)

    def test_report_validation_quotes_dedup_refuter_and_summary_cap(self):
        run_dir = self.tmp / "rep"
        self.assertEqual(run_audit(LAUNCH, "plan", "docs-review", "--out", str(run_dir)).returncode, 0)

        # 1. Missing findings file marks group not run.
        self.assertEqual(run_audit(LAUNCH, "report", str(run_dir)).returncode, 0)
        data = json.loads((run_dir / "findings.json").read_text(encoding="utf-8"))
        self.assertEqual(data["groups"][0]["status"], "not run")
        report_md = (run_dir / "report.md").read_text(encoding="utf-8")
        self.assertIn("measured: not run (pass --paid)", report_md.lower())
        self.assertLessEqual(len(summary_lines(report_md)), 12)

        # 2. Invalid findings file (path traversal) marks group not run.
        (run_dir / "findings-1.json").write_text(
            json.dumps({
                "group": 1,
                "status": "COMPLETE",
                "findings": [{
                    "kind": "broken flow",
                    "severity": "Low",
                    "confidence": "low",
                    "path": "../secret.md",
                    "line": 1,
                    "quote": "x",
                    "claim": "c",
                    "proposed": "p",
                }],
            }),
            encoding="utf-8",
        )
        self.assertEqual(run_audit(LAUNCH, "report", str(run_dir)).returncode, 0)
        data = json.loads((run_dir / "findings.json").read_text(encoding="utf-8"))
        self.assertEqual(data["groups"][0]["status"], "not run")

        # 3. Valid findings with duplicate, changed quote, and one verified claim.
        valid_quote = "Give an independent refuter the quotes and locations"
        (run_dir / "findings-1.json").write_text(
            json.dumps({
                "group": 1,
                "status": "COMPLETE",
                "inline": True,
                "findings": [
                    {
                        "kind": "broken flow",
                        "severity": "Low",
                        "confidence": "low",
                        "path": "skills/docs-review/SKILL.md",
                        "line": REFUTER_LINE,
                        "quote": valid_quote,
                        "claim": "Low duplicate claim.",
                        "proposed": "Fix step 3.",
                        "removal_candidate": False,
                    },
                    {
                        "kind": "broken flow",
                        "severity": "Medium",
                        "confidence": "high",
                        "path": "skills/docs-review/SKILL.md",
                        "line": REFUTER_LINE,
                        "quote": valid_quote,
                        "claim": "Second duplicate claim.",
                        "proposed": "Name refuter brief in step 3.",
                        "removal_candidate": False,
                    },
                    {
                        "kind": "unused content",
                        "severity": "Low",
                        "confidence": "medium",
                        "path": "skills/docs-review/SKILL.md",
                        "line": 12,
                        "quote": "This quote does not exist verbatim in the file",
                        "claim": "Bad quote claim.",
                        "proposed": "Delete line.",
                        "removal_candidate": True,
                    },
                    {
                        "kind": "wasted work",
                        "severity": "Low",
                        "confidence": "medium",
                        "path": "skills/docs-review/SKILL.md",
                        "line": POST_LINE,
                        "quote": "Honor `--no-post` and omit empty reports from the tracker.",
                        "claim": "Will be refuted.",
                        "proposed": "Remove --no-post sentence.",
                        "removal_candidate": False,
                    },
                ],
            }),
            encoding="utf-8",
        )
        self.assertEqual(run_audit(LAUNCH, "report", str(run_dir)).returncode, 0)
        brief_text = (run_dir / "refute-brief.md").read_text(encoding="utf-8")
        self.assertIn("J-01", brief_text)
        self.assertIn("J-03", brief_text)
        self.assertNotIn("J-02", brief_text)
        self.assertNotIn("Medium", brief_text)
        self.assertNotIn('"severity"', brief_text)
        self.assertNotIn('"confidence"', brief_text)
        self.assertNotIn('"proposed"', brief_text)
        self.assertNotIn("Name refuter brief in step 3.", brief_text)
        self.assertNotIn("Bad quote claim.", brief_text)

        # Feed refuter verdicts: J-01 upheld, J-03 refuted (J-02 is unverified).
        (run_dir / "refute.json").write_text(
            json.dumps({
                "status": "COMPLETE",
                "inline": False,
                "verdicts": [
                    {"id": "J-01", "verdict": "upheld", "where": f"skills/docs-review/SKILL.md:{REFUTER_LINE}", "evidence": "No brief path named."},
                    {"id": "J-03", "verdict": "refuted", "where": f"skills/docs-review/SKILL.md:{POST_LINE}", "evidence": "Matches argument-hint."},
                ],
            }),
            encoding="utf-8",
        )
        self.assertEqual(run_audit(LAUNCH, "report", str(run_dir)).returncode, 0)
        report_md = (run_dir / "report.md").read_text(encoding="utf-8")
        self.assertLessEqual(len(summary_lines(report_md)), 12)
        self.assertIn("inline, not independent", report_md)

        data = json.loads((run_dir / "findings.json").read_text(encoding="utf-8"))
        judgments = {f["id"]: f for f in data["findings"] if f["evidence"] == "judgment"}
        self.assertEqual(len(judgments), 3)
        self.assertEqual(judgments["J-01"]["severity"], "Medium")
        self.assertEqual(judgments["J-01"]["status"], "upheld")
        self.assertEqual(judgments["J-02"]["status"], "unverified")
        self.assertEqual(judgments["J-02"]["patch"], "")
        self.assertEqual(judgments["J-03"]["status"], "refuted")

        approval = section_text(report_md, "Approval list")
        self.assertIn("J-01", approval)
        self.assertNotIn("J-02", approval)
        self.assertNotIn("J-03", approval)
        refuted_sec = section_text(report_md, "Refuted findings")
        self.assertIn("J-03", refuted_sec)

    def test_paid_flag_on_bmode_shows_cases_and_spend(self):
        run_dir = self.tmp / "bmode-paid"
        self.assertEqual(run_audit(LAUNCH, "plan", "bmode", "--paid", "--out", str(run_dir)).returncode, 0)
        self.assertEqual(run_audit(LAUNCH, "report", str(run_dir)).returncode, 0)
        report_md = (run_dir / "report.md").read_text(encoding="utf-8")
        self.assertIn("pr35-fires", report_md)
        self.assertIn("3 attempts", report_md)
        self.assertIn("selected by bmode's eval playbook", report_md)
        self.assertIn("$1.00 cap", report_md)
        self.assertIn("$54.00", report_md)
        self.assertIn("python3 -m evals.run ab --held-out --model <model-id> --attempts 3 --max-budget-usd 1 --change <patch>", report_md)

    def test_playbook_mode_eval_coverage_title_and_scope(self):
        # Covered playbook shows only its own tuning fires cases.
        feat_dir = self.tmp / "pb-feat-paid"
        self.assertEqual(run_audit(LAUNCH, "plan", "bmode", "feature", "--paid", "--out", str(feat_dir)).returncode, 0)
        self.assertEqual(run_audit(LAUNCH, "report", str(feat_dir)).returncode, 0)
        feat_report = (feat_dir / "report.md").read_text(encoding="utf-8")
        self.assertTrue(feat_report.startswith("# Audit: bmode feature ("))
        feat_scope = section_text(feat_report, "Scope")
        self.assertIn("feature", feat_scope)
        self.assertIn("skills/bmode/playbooks/feature.md", feat_scope)
        self.assertIn("pr35-fires", feat_report)
        self.assertIn("pr95-fires", feat_report)
        self.assertNotIn("pr85-fires", feat_report)
        for cid in ("pr87-fires", "pr88-fires", "pr223-fires", "pr252-fires", "pr271-fires", "pr277-fires"):
            self.assertNotIn(cid, feat_report)
        self.assertIn("$12.00", feat_report)
        self.assertNotIn("weak coverage", feat_report.lower())
        feat_cov = section_text(feat_report, "Coverage and passes not run")
        self.assertIn("Unreferenced-file checks: skipped in playbook mode", feat_cov)
        feat_findings = json.loads((feat_dir / "findings.json").read_text(encoding="utf-8"))
        self.assertEqual(feat_findings["target"], "bmode feature")
        self.assertFalse(any(f["kind"] == "unreferenced file" for f in feat_findings["findings"]))

        # Uncovered playbook reports no eval coverage.
        inv_dir = self.tmp / "pb-inv-paid"
        self.assertEqual(run_audit(LAUNCH, "plan", "bmode", "investigation", "--paid", "--out", str(inv_dir)).returncode, 0)
        self.assertEqual(run_audit(LAUNCH, "report", str(inv_dir)).returncode, 0)
        inv_report = (inv_dir / "report.md").read_text(encoding="utf-8")
        self.assertTrue(inv_report.startswith("# Audit: bmode investigation ("))
        self.assertIn("Measured: no eval coverage.", inv_report)
        inv_cov = section_text(inv_report, "Coverage and passes not run")
        self.assertIn("Eval coverage: no eval coverage", inv_cov)
        self.assertIn("Unreferenced-file checks: skipped in playbook mode", inv_cov)
        self.assertNotRegex(inv_report, r"\bpr\d+-fires\b")
        inv_findings = json.loads((inv_dir / "findings.json").read_text(encoding="utf-8"))
        self.assertFalse(any(f["kind"] == "unreferenced file" for f in inv_findings["findings"]))

    def test_wrong_line_quote_rejected_and_duplicate_quote_matches_claimed_line(self):
        run_dir = self.tmp / "quote-line"
        self.assertEqual(run_audit(LAUNCH, "plan", "docs-review", "--out", str(run_dir)).returncode, 0)
        target = run_dir / "plugin/skills/docs-review/SKILL.md"
        # Add a repeated line so we verify matching occurs at the claimed line, not only first match.
        target.write_text(
            target.read_text(encoding="utf-8") + "\nGive an independent refuter the quotes and locations.\n",
            encoding="utf-8",
        )
        last_line = len(target.read_text(encoding="utf-8").splitlines())
        (run_dir / "findings-1.json").write_text(
            json.dumps({
                "group": 1,
                "status": "COMPLETE",
                "inline": False,
                "findings": [
                    {
                        "kind": "broken flow",
                        "severity": "High",
                        "confidence": "high",
                        "path": "skills/docs-review/SKILL.md",
                        "line": 1,
                        "quote": "Give an independent refuter the quotes and locations",
                        "claim": "wrong line",
                        "proposed": "fix",
                        "removal_candidate": False,
                    },
                    {
                        "kind": "wasted work",
                        "severity": "Low",
                        "confidence": "medium",
                        "path": "skills/docs-review/SKILL.md",
                        "line": last_line,
                        "quote": "Give an independent refuter the quotes and locations",
                        "claim": "second occurrence",
                        "proposed": "dedup note",
                        "removal_candidate": False,
                    },
                ],
            }),
            encoding="utf-8",
        )
        self.assertEqual(run_audit(LAUNCH, "report", str(run_dir)).returncode, 0)
        data = json.loads((run_dir / "findings.json").read_text(encoding="utf-8"))
        by_claim = {f["problem"]: f for f in data["findings"] if f["evidence"] == "judgment"}
        self.assertEqual(by_claim["wrong line"]["status"], "unverified")
        self.assertEqual(by_claim["second occurrence"]["status"], "not run")
        self.assertEqual(by_claim["second occurrence"]["line"], last_line)

    def test_verify_runs_before_dedup_and_assigns_ids_after(self):
        run_dir = self.tmp / "verify-before-dedup"
        self.assertEqual(run_audit(LAUNCH, "plan", "docs-review", "--out", str(run_dir)).returncode, 0)
        (run_dir / "findings-1.json").write_text(
            json.dumps({
                "group": 1,
                "status": "COMPLETE",
                "inline": False,
                "findings": [
                    {
                        "kind": "broken flow",
                        "severity": "High",
                        "confidence": "high",
                        "path": "skills/docs-review/SKILL.md",
                        "line": REFUTER_LINE,
                        "quote": "NOT IN FILE",
                        "claim": "bad high",
                        "proposed": "p1",
                        "removal_candidate": False,
                    },
                    {
                        "kind": "broken flow",
                        "severity": "Low",
                        "confidence": "low",
                        "path": "skills/docs-review/SKILL.md",
                        "line": REFUTER_LINE,
                        "quote": "Give an independent refuter the quotes and locations",
                        "claim": "good low",
                        "proposed": "p2",
                        "removal_candidate": False,
                    },
                ],
            }),
            encoding="utf-8",
        )
        self.assertEqual(run_audit(LAUNCH, "report", str(run_dir)).returncode, 0)
        data = json.loads((run_dir / "findings.json").read_text(encoding="utf-8"))
        judgments = [f for f in data["findings"] if f["evidence"] == "judgment"]
        self.assertEqual(len(judgments), 1)
        self.assertEqual(judgments[0]["id"], "J-01")
        self.assertEqual(judgments[0]["status"], "not run")
        self.assertEqual(judgments[0]["severity"], "Low")
        self.assertEqual(judgments[0]["problem"], "good low")

    def test_judgment_removal_candidates_file_gets_patch_section_stays_refactor(self):
        repo, plugin = build_synthetic_plugin(self.tmp / "jcand", source_mode=True)
        run_dir = self.tmp / "jcand-run"
        script = plugin / "skills/bmode/bin/launch.sh"
        self.assertEqual(run_audit(script, "plan", "alpha", "--approve", "--out", str(run_dir)).returncode, 0)
        (run_dir / "tests-before.log").write_text(BEFORE_OK_LOG, encoding="utf-8")
        (run_dir / "findings-1.json").write_text(
            json.dumps({
                "group": 1,
                "status": "COMPLETE",
                "inline": False,
                "findings": [
                    {
                        "kind": "unused content",
                        "severity": "Low",
                        "confidence": "high",
                        "path": "skills/alpha/references/foo-bar.md",
                        "line": 1,
                        "quote": "# Foo bar",
                        "claim": "unused whole file",
                        "proposed": "Remove file.",
                        "removal_candidate": True,
                        "removal_scope": "file",
                    },
                    {
                        "kind": "unused content",
                        "severity": "Low",
                        "confidence": "high",
                        "path": "skills/alpha/references/helper.md",
                        "line": 1,
                        "quote": "# Helper",
                        "claim": "also flagged as unreferenced file",
                        "proposed": "Remove helper.",
                        "removal_candidate": True,
                    },
                    {
                        "kind": "unused content",
                        "severity": "Low",
                        "confidence": "medium",
                        "path": "skills/alpha/SKILL.md",
                        "line": 5,
                        "quote": "Run `<dir>/scripts/named_path.py` and read `references/noext`.",
                        "claim": "unused section",
                        "proposed": "Remove section.",
                        "removal_candidate": True,
                        "removal_scope": "section",
                    },
                ],
            }),
            encoding="utf-8",
        )
        self.assertEqual(run_audit(script, "report", str(run_dir)).returncode, 0)
        draft = json.loads((run_dir / "findings.json").read_text(encoding="utf-8"))
        j_ids = [f["id"] for f in draft["findings"] if f["evidence"] == "judgment"]
        (run_dir / "refute.json").write_text(
            json.dumps({
                "status": "COMPLETE",
                "inline": False,
                "verdicts": [
                    {"id": fid, "verdict": "upheld", "where": "skills/alpha/SKILL.md:1", "evidence": "ok"}
                    for fid in j_ids
                ],
            }),
            encoding="utf-8",
        )
        self.assertEqual(run_audit(script, "report", str(run_dir)).returncode, 0)
        data = json.loads((run_dir / "findings.json").read_text(encoding="utf-8"))
        judgments = {f["problem"]: f for f in data["findings"] if f["evidence"] == "judgment"}
        self.assertTrue(judgments["unused whole file"]["patch"].startswith("patches/"))
        self.assertEqual(judgments["unused whole file"]["removal_label"], "candidate")
        self.assertEqual(judgments["also flagged as unreferenced file"]["patch"], "")
        self.assertEqual(judgments["unused section"]["patch"], "")
        self.assertEqual(judgments["unused section"]["removal_label"], "candidate")

        self.assertEqual(run_audit(script, "apply", str(run_dir)).returncode, 0)
        self.assertFalse((plugin / "skills/alpha/references/foo-bar.md").exists())
        self.assertFalse((plugin / "skills/alpha/references/helper.md").exists())
        self.assertEqual(run_audit(script, "settle", str(run_dir)).returncode, 0)
        settled = json.loads((run_dir / "findings.json").read_text(encoding="utf-8"))
        settled_j = {f["problem"]: f for f in settled["findings"] if f["evidence"] == "judgment"}
        # Whole-file judgment candidates stay labeled candidate even after passing settle.
        self.assertEqual(settled_j["unused whole file"]["removal_label"], "candidate")
        self.assertEqual(settled_j["unused section"]["removal_label"], "candidate")
        # Shared unreferenced static finding reaches removed.
        static_helper = [f for f in settled["findings"] if f["evidence"] == "static" and f["path"].endswith("helper.md")]
        self.assertEqual(static_helper[0]["removal_label"], "removed")
        self.assertTrue(git_cmd(repo, "status", "--porcelain", "--", "plugins/byte-stack").stdout.strip())

    def test_non_bmode_eval_coverage_derived_from_snapshot(self):
        cases = (
            ("blast-radius", True, ("pr85-fires", "pr87-fires", "pr223-fires", "pr252-fires", "pr271-fires", "pr277-fires"),
             "$36.00"),
            ("architect", True, ("pr35-fires", "pr95-fires"), "$12.00"),
            ("unslop", False, (), ""),
            ("docs-review", False, (), ""),
        )
        for skill_name, reachable, expected_cases, expected_cost in cases:
            with self.subTest(skill=skill_name):
                run_dir = self.tmp / f"cov-{skill_name}"
                self.assertEqual(run_audit(LAUNCH, "plan", skill_name, "--paid", "--out", str(run_dir)).returncode, 0)
                self.assertEqual(run_audit(LAUNCH, "report", str(run_dir)).returncode, 0)
                report_md = (run_dir / "report.md").read_text(encoding="utf-8")
                if reachable:
                    for cid in expected_cases:
                        self.assertIn(cid, report_md)
                    self.assertIn(expected_cost, report_md)
                    self.assertIn("weak coverage", report_md.lower())
                    self.assertIn("only as needed", report_md.lower())
                    self.assertIn("--held-out", report_md)
                else:
                    self.assertIn("Measured: no eval coverage.", report_md)
                    self.assertIn("Eval coverage: no eval coverage", report_md)

    def test_refuter_rejects_missing_extra_and_duplicate_ids(self):
        run_dir = self.tmp / "refute-strict"
        self.assertEqual(run_audit(LAUNCH, "plan", "docs-review", "--out", str(run_dir)).returncode, 0)
        (run_dir / "findings-1.json").write_text(
            json.dumps({
                "group": 1,
                "status": "COMPLETE",
                "inline": False,
                "findings": [
                    {
                        "kind": "broken flow",
                        "severity": "Low",
                        "confidence": "medium",
                        "path": "skills/docs-review/SKILL.md",
                        "line": REFUTER_LINE,
                        "quote": "Give an independent refuter the quotes and locations",
                        "claim": "c1",
                        "proposed": "p1",
                        "removal_candidate": False,
                    },
                    {
                        "kind": "wasted work",
                        "severity": "Low",
                        "confidence": "medium",
                        "path": "skills/docs-review/SKILL.md",
                        "line": POST_LINE,
                        "quote": "Honor `--no-post` and omit empty reports from the tracker.",
                        "claim": "c2",
                        "proposed": "p2",
                        "removal_candidate": False,
                    },
                ],
            }),
            encoding="utf-8",
        )
        self.assertEqual(run_audit(LAUNCH, "report", str(run_dir)).returncode, 0)
        bad_payloads = {
            "missing": [
                {"id": "J-01", "verdict": "upheld", "where": f"skills/docs-review/SKILL.md:{REFUTER_LINE}", "evidence": "ok"},
            ],
            "extra": [
                {"id": "J-01", "verdict": "upheld", "where": f"skills/docs-review/SKILL.md:{REFUTER_LINE}", "evidence": "ok"},
                {"id": "J-02", "verdict": "upheld", "where": f"skills/docs-review/SKILL.md:{POST_LINE}", "evidence": "ok"},
                {"id": "J-99", "verdict": "refuted", "where": "skills/docs-review/SKILL.md:1", "evidence": "extra"},
            ],
            "duplicate": [
                {"id": "J-01", "verdict": "upheld", "where": f"skills/docs-review/SKILL.md:{REFUTER_LINE}", "evidence": "ok"},
                {"id": "J-01", "verdict": "refuted", "where": f"skills/docs-review/SKILL.md:{REFUTER_LINE}", "evidence": "dup"},
                {"id": "J-02", "verdict": "upheld", "where": f"skills/docs-review/SKILL.md:{POST_LINE}", "evidence": "ok"},
            ],
        }
        for label, verdicts in bad_payloads.items():
            with self.subTest(case=label):
                (run_dir / "refute.json").write_text(
                    json.dumps({"status": "COMPLETE", "inline": False, "verdicts": verdicts}),
                    encoding="utf-8",
                )
                self.assertEqual(run_audit(LAUNCH, "report", str(run_dir)).returncode, 0)
                data = json.loads((run_dir / "findings.json").read_text(encoding="utf-8"))
                report_md = (run_dir / "report.md").read_text(encoding="utf-8")
                self.assertEqual(data["refuter_status"], "invalid")
                self.assertIn("Refuter: invalid", report_md)
                self.assertNotIn("Refuter: COMPLETE", report_md)
                judgments = [f for f in data["findings"] if f["evidence"] == "judgment"]
                self.assertTrue(all(f["status"] == "not run" for f in judgments))
                approval = section_text(report_md, "Approval list")
                self.assertNotIn("J-01", approval)
                self.assertNotIn("J-02", approval)
                self.assertIn("2 judgment finding(s) left out because the refuter was invalid.", approval)

    def test_dangling_refs_skip_external_repo_scripts_and_check_sentence_optional(self):
        _repo, plugin = build_synthetic_plugin(self.tmp / "extref", source_mode=False)
        (plugin / "skills/extskill").mkdir(parents=True)
        (plugin / "skills/extskill/SKILL.md").write_text(
            "---\nname: extskill\ndescription: External ref fixture.\n---\n"
            "- The local path of the home repo (`Bytefloww1013/home-repo`), when present, for optional helper scripts (`scripts/next_issues.py`, `scripts/names-check.ts`, `scripts/public_scan.py`).\n\n"
            "If the home repo (`Bytefloww1013/home-repo`) has `scripts/next_issues.py`, run it with `--help` first.\n\n"
            "This check is optional and\n"
            "may read `references/multi-line-opt.md` when needed.\n\n"
            "This check is optional. Read `references/other-sent.md`.\n\n"
            "This check is not optional, read `references/not-opt.md`.\n\n"
            "This check is non-optional, read `references/non-opt.md`.\n\n"
            "This check is required. Read `references/required-1.md`. Optional cleanup. Read `references/optional-2.md`.\n\n"
            "Optional `references/sent-opt.md`.\n"
            "Required `references/sent-req.md`.\n\n"
            "The home repo uses shared standards. Run `scripts/local-missing.py`.\n",
            encoding="utf-8",
        )
        run_dir = self.tmp / "extref-run"
        self.assertEqual(run_audit(plugin / "skills/bmode/bin/launch.sh", "plan", "extskill", "--out", str(run_dir)).returncode, 0)
        static = json.loads((run_dir / "static.json").read_text(encoding="utf-8"))
        dangling = [(f["severity"], f["problem"]) for f in static["findings"] if f["kind"] == "dangling reference"]
        self.assertFalse(any("next_issues.py" in p or "names-check.ts" in p or "public_scan.py" in p for _, p in dangling))
        self.assertTrue(any(sev == "Info" and "multi-line-opt.md" in p for sev, p in dangling))
        self.assertTrue(any(sev == "Info" and "sent-opt.md" in p for sev, p in dangling))
        self.assertTrue(any(sev == "Low" and "other-sent.md" in p for sev, p in dangling))
        self.assertTrue(any(sev == "Low" and "not-opt.md" in p for sev, p in dangling))
        self.assertTrue(any(sev == "Low" and "non-opt.md" in p for sev, p in dangling))
        self.assertTrue(any(sev == "Low" and "required-1.md" in p for sev, p in dangling))
        self.assertTrue(any(sev == "Low" and "optional-2.md" in p for sev, p in dangling))
        self.assertTrue(any(sev == "Low" and "sent-req.md" in p for sev, p in dangling))
        self.assertTrue(any(sev == "Low" and "local-missing.py" in p for sev, p in dangling))

    def test_scope_lists_files_and_approval_counts_match_summary(self):
        run_dir = self.tmp / "scope-counts"
        self.assertEqual(run_audit(LAUNCH, "plan", "docs-review", "--out", str(run_dir)).returncode, 0)
        (run_dir / "findings-1.json").write_text(
            json.dumps({
                "group": 1,
                "status": "COMPLETE",
                "inline": False,
                "findings": [
                    {
                        "kind": "broken flow",
                        "severity": "Low",
                        "confidence": "medium",
                        "path": "skills/docs-review/SKILL.md",
                        "line": REFUTER_LINE,
                        "quote": "Give an independent refuter the quotes and locations",
                        "claim": "actionable item",
                        "proposed": "Name the brief.",
                        "removal_candidate": False,
                    },
                    {
                        "kind": "unused content",
                        "severity": "Info",
                        "confidence": "low",
                        "path": "skills/docs-review/SKILL.md",
                        "line": POST_LINE,
                        "quote": "Honor `--no-post` and omit empty reports from the tracker.",
                        "claim": "no proposal item",
                        "proposed": "",
                        "removal_candidate": False,
                    },
                ],
            }),
            encoding="utf-8",
        )
        self.assertEqual(run_audit(LAUNCH, "report", str(run_dir)).returncode, 0)
        report_md = (run_dir / "report.md").read_text(encoding="utf-8")
        scope = section_text(report_md, "Scope")
        self.assertIn("skills/docs-review/SKILL.md", scope)
        approval = section_text(report_md, "Approval list")
        self.assertIn("Refuted, unverified, unupheld judgment findings, report-only test findings", approval)
        self.assertNotIn("J-01", approval)
        self.assertNotIn("J-02", approval)
        self.assertIn("1 judgment finding(s) left out because the refuter did not run.", approval)
        summary = section_text(report_md, "Summary")
        self.assertIn("0 actionable", summary)
        self.assertIn("2 with no proposed change", summary)
        self.assertIn("1 not upheld", summary)

        (run_dir / "refute.json").write_text(
            json.dumps({
                "status": "COMPLETE",
                "inline": False,
                "verdicts": [
                    {"id": "J-01", "verdict": "upheld", "where": f"skills/docs-review/SKILL.md:{REFUTER_LINE}", "evidence": "ok"},
                    {"id": "J-02", "verdict": "upheld", "where": f"skills/docs-review/SKILL.md:{POST_LINE}", "evidence": "ok"},
                ],
            }),
            encoding="utf-8",
        )
        self.assertEqual(run_audit(LAUNCH, "report", str(run_dir)).returncode, 0)
        upheld_md = (run_dir / "report.md").read_text(encoding="utf-8")
        upheld_approval = section_text(upheld_md, "Approval list")
        self.assertIn("J-01", upheld_approval)
        self.assertNotIn("J-02", upheld_approval)
        self.assertNotIn("left out because", upheld_approval)
        upheld_summary = section_text(upheld_md, "Summary")
        self.assertIn("1 actionable", upheld_summary)
        self.assertIn("2 with no proposed change", upheld_summary)

    def parallel_modules(self, repo):
        """Give the repository two test modules that end only when both have started. Returns the folder of their marks."""
        marks = self.tmp / "marks"
        marks.mkdir()
        (repo / "scripts/verify.sh").write_text("echo tests/test_left.py\necho tests/test_right.py\n", encoding="utf-8")
        for name, other in (("left", "right"), ("right", "left")):
            (repo / f"tests/test_{name}.py").write_text(
                "from pathlib import Path\n"
                "import time\n"
                "import unittest\n"
                f"marks = Path({str(marks)!r})\n"
                "class T(unittest.TestCase):\n"
                "    def test_meet(self):\n"
                f"        with (marks / '{name}').open('a') as mark:\n"
                "            mark.write('run\\n')\n"
                "        end = time.monotonic() + 30\n"
                f"        while not (marks / '{other}').exists():\n"
                "            self.assertLess(time.monotonic(), end, 'the other module did not start')\n"
                "            time.sleep(0.01)\n",
                encoding="utf-8",
            )
        self.assertEqual(git_cmd(repo, "add", "-A").returncode, 0)
        self.assertEqual(git_cmd(repo, "commit", "-qm", "parallel modules").returncode, 0)
        return marks

    def assert_met(self, marks, log):
        """Each module passed in its first run. A module that ran without the other one fails, and then runs again."""
        self.assertEqual({mark.name: mark.read_text(encoding="utf-8") for mark in marks.iterdir()},
                         {"left": "run\n", "right": "run\n"})
        self.assertEqual(re.findall(r"(?m)^=== test_.* ===$", log.read_text(encoding="utf-8")),
                         ["=== test_left (exit 0) ===", "=== test_right (exit 0) ==="])

    @unittest.skipIf(CORES < 2, "one core runs one module at a time")
    def test_tests_and_settle_run_the_modules_at_the_same_time(self):
        repo, plugin = build_synthetic_plugin(self.tmp / "par", source_mode=True)
        marks = self.parallel_modules(repo)
        run_dir = self.tmp / "par-run"
        script = plugin / "skills/bmode/bin/launch.sh"
        self.assertEqual(run_audit(script, "plan", "alpha", "--out", str(run_dir)).returncode, 0)
        proc = run_audit(script, "tests", str(run_dir))
        self.assertEqual((proc.returncode, proc.stdout, proc.stderr), (0, "", ""))
        self.assert_met(marks, run_dir / "tests-before.log")

        self.assertEqual(run_audit(script, "report", str(run_dir)).returncode, 0)
        self.assertEqual(run_audit(script, "apply", str(run_dir)).returncode, 0)
        for mark in marks.iterdir():
            mark.unlink()
        self.assertEqual(run_audit(script, "settle", str(run_dir)).returncode, 0)
        self.assert_met(marks, run_dir / "tests-after.log")
        self.assertEqual(json.loads((run_dir / "apply.json").read_text(encoding="utf-8"))["phase"], "settled")

        # The plugin can hold changes now, so its tests no longer say how it was before.
        before = (run_dir / "tests-before.log").read_text(encoding="utf-8")
        late = run_audit(script, "tests", str(run_dir))
        self.assertEqual((late.returncode, late.stderr), (2, "apply already ran for this RUN_DIR\n"))
        self.assertEqual((run_dir / "tests-before.log").read_text(encoding="utf-8"), before)

    def test_a_module_that_a_signal_ends_is_a_failure_before_and_after(self):
        repo, plugin = build_synthetic_plugin(self.tmp / "sig", source_mode=True)
        script = plugin / "skills/bmode/bin/launch.sh"
        (repo / "scripts/verify.sh").write_text("echo tests/test_crash.py\necho tests/test_sample.py\n", encoding="utf-8")
        crash = "import os, signal\nos.kill(os.getpid(), signal.SIGKILL)\n"
        passes = "import unittest\nclass T(unittest.TestCase):\n    def test_pass(self):\n        pass\n"
        for name, before in (("known", crash), ("new", passes)):
            with self.subTest(name):
                (repo / "tests/test_crash.py").write_text(before, encoding="utf-8")
                self.assertEqual(git_cmd(repo, "add", "-A").returncode, 0)
                self.assertEqual(git_cmd(repo, "commit", "-qm", name).returncode, 0)
                run_dir = self.tmp / f"sig-{name}"
                for step in (("plan", "alpha", "--out"), ("tests",), ("report",)):
                    proc = run_audit(script, *step, str(run_dir))
                    self.assertEqual(proc.returncode, 0, proc.stderr)
                problem = "Test module `test_crash` failed before apply."
                self.assertEqual(problem in (run_dir / "findings.json").read_text(encoding="utf-8"), before == crash)
                self.assertEqual(run_audit(script, "apply", str(run_dir)).returncode, 0)
                (repo / "tests/test_crash.py").write_text(crash, encoding="utf-8")
                self.assertEqual(run_audit(script, "settle", str(run_dir)).returncode, 0)
                state = json.loads((run_dir / "apply.json").read_text(encoding="utf-8"))
                self.assertEqual((state["reverted"], state["newly_failed"]), (False, []) if before == crash else (True, ["test_crash"]))
                self.assertEqual(git_cmd(repo, "checkout", "-q", "--", "plugins").returncode, 0)

    def test_nothing_of_a_module_outlives_the_command(self):
        repo, plugin = build_synthetic_plugin(self.tmp / "end", source_mode=True)
        script = plugin / "skills/bmode/bin/launch.sh"
        # A shell starts a background job with SIGINT ignored, and a child process inherits that.
        self.addCleanup(signal.signal, signal.SIGINT, signal.signal(signal.SIGINT, signal.default_int_handler))
        marks = self.tmp / "marks"
        marks.mkdir()
        (repo / "tests/test_sample.py").write_text(
            "from pathlib import Path\n"
            "import os, subprocess, sys, tempfile, time, unittest\n"
            f"marks = Path({str(marks)!r})\n"
            "class T(unittest.TestCase):\n"
            "    def test_hang(self):\n"
            "        folder = tempfile.mkdtemp()\n"
            "        if (marks / 'hang').exists():\n"
            "            child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(300)'])\n"
            "            (marks / 'part').write_text(f'{os.getpid()} {child.pid} {folder}')\n"
            "            (marks / 'part').rename(marks / 'started')\n"
            "            time.sleep(300)\n"
            "        (marks / 'folder').write_text(folder)\n",
            encoding="utf-8",
        )
        self.assertEqual(git_cmd(repo, "add", "-A").returncode, 0)
        self.assertEqual(git_cmd(repo, "commit", "-qm", "a module that hangs").returncode, 0)

        def runs(pid):
            stat = subprocess.run(["ps", "-o", "stat=", "-p", pid], capture_output=True, text=True, check=False).stdout
            return bool(stat.strip()) and not stat.startswith("Z")

        def stop(command, run_dir, number):
            (marks / "hang").touch()
            proc = subprocess.Popen(
                ["/bin/sh", str(script), "byte-stack", "audit", command, str(run_dir)],
                env={**os.environ, "BYTE_STACK_BIN": str(host_program())},
            )
            self.addCleanup(proc.kill)
            end = time.monotonic() + 60
            while not (marks / "started").exists():
                self.assertLess(time.monotonic(), end, "the module did not start")
                time.sleep(0.02)
            worker, child, folder = (marks / "started").read_text(encoding="utf-8").split(" ", 2)
            (marks / "started").unlink()
            (marks / "hang").unlink()
            proc.send_signal(number)
            self.assertEqual(proc.wait(timeout=30), -number)
            end = time.monotonic() + 10
            try:
                while runs(worker) or runs(child) or Path(folder).exists():
                    self.assertLess(time.monotonic(), end, "a process or a folder of the module is left")
                    time.sleep(0.02)
            finally:
                for pid in filter(runs, (worker, child)):
                    os.kill(int(pid), signal.SIGKILL)

        run_dir = self.tmp / "end-run"
        self.assertEqual(run_audit(script, "plan", "alpha", "--out", str(run_dir)).returncode, 0)
        signals = (signal.SIGINT, signal.SIGTERM, signal.SIGKILL)
        for number in signals:
            with self.subTest(command="tests", number=number):
                stop("tests", run_dir, number)
                self.assertFalse((run_dir / "tests-before.log").exists())
        for step in ("tests", "report", "apply"):
            self.assertEqual(run_audit(script, step, str(run_dir)).returncode, 0)
        self.assertFalse(Path((marks / "folder").read_text(encoding="utf-8")).exists())
        for number in signals:
            with self.subTest(command="settle", number=number):
                stop("settle", run_dir, number)
        # An interrupted `settle` can run again.
        self.assertEqual(run_audit(script, "settle", str(run_dir)).returncode, 0)
        self.assertEqual(json.loads((run_dir / "apply.json").read_text(encoding="utf-8"))["phase"], "settled")
        self.assertEqual(list(repo.rglob("__pycache__")), [])

    def test_a_relative_temporary_folder_leaves_nothing_in_the_checkout(self):
        repo, plugin = build_synthetic_plugin(self.tmp / "rel", source_mode=True)
        script = plugin / "skills/bmode/bin/launch.sh"
        caller = self.tmp / "caller"
        (caller / "reltmp").mkdir(parents=True)
        run_dir = self.tmp / "rel-run"
        self.assertEqual(run_audit(script, "plan", "alpha", "--out", str(run_dir)).returncode, 0)
        env = {**os.environ, "BYTE_STACK_BIN": str(host_program()), "TMPDIR": "reltmp"}
        # With this variable Python writes no compiled file at all.
        env.pop("PYTHONDONTWRITEBYTECODE", None)
        proc = subprocess.run(["/bin/sh", str(script), "byte-stack", "audit", "tests", str(run_dir)], cwd=caller, env=env,
                              capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(git_cmd(repo, "status", "--porcelain", "--ignored").stdout, "")
        self.assertEqual(list((caller / "reltmp").iterdir()), [])

    def test_a_log_that_was_cut_off_counts_as_not_run(self):
        _, plugin = build_synthetic_plugin(self.tmp / "cut", source_mode=True)
        script = plugin / "skills/bmode/bin/launch.sh"
        run_dir = self.tmp / "cut-run"
        self.assertEqual(run_audit(script, "plan", "alpha", "--out", str(run_dir)).returncode, 0)
        self.assertEqual(run_audit(script, "tests", str(run_dir)).returncode, 0)
        log = run_dir / "tests-before.log"
        whole = log.read_text(encoding="utf-8")
        cut = whole[:whole.rindex("=== end of the log")] + "=== test_b (ex"
        log.write_text(cut, encoding="utf-8")
        self.assertEqual(run_audit(script, "report", str(run_dir)).returncode, 0)
        self.assertIn("before could not run", (run_dir / "report.md").read_text(encoding="utf-8"))
        proc = run_audit(script, "apply", str(run_dir))
        self.assertEqual(proc.returncode, 2)
        self.assertIn("tests could not run: tests-before.log is cut off", proc.stderr)
        self.assertIn("Run `audit tests` again", proc.stderr)
        # After a complete log, `settle` can still meet one that was cut off. It then takes the change back.
        log.write_text(whole, encoding="utf-8")
        for step in ("report", "apply"):
            self.assertEqual(run_audit(script, step, str(run_dir)).returncode, 0)
        log.write_text(cut, encoding="utf-8")
        self.assertEqual(run_audit(script, "settle", str(run_dir)).returncode, 0)
        state = json.loads((run_dir / "apply.json").read_text(encoding="utf-8"))
        self.assertEqual((state["tests_could_not_run"], state["reverted"]), (True, True))
        self.assertIn("Run `audit tests` again", (run_dir / "tests-after.log").read_text(encoding="utf-8"))

    def test_a_module_that_prints_the_last_line_of_a_log_hides_no_failure(self):
        repo, plugin = build_synthetic_plugin(self.tmp / "forged", source_mode=True)
        line = "=== end of the log ===\n"  # as an older program wrote it
        (repo / "tests/test_a.py").write_text(
            "import sys, unittest\nclass T(unittest.TestCase):\n    def test_x(self): pass\n"
            f"import atexit; atexit.register(sys.stderr.write, {line!r})\n", encoding="utf-8")
        (repo / "tests/test_b.py").write_text(
            "import unittest\nclass T(unittest.TestCase):\n    def test_x(self): self.fail()\n", encoding="utf-8")
        (repo / "scripts/verify.sh").write_text("echo tests/test_a.py\necho tests/test_b.py\n", encoding="utf-8")
        git_cmd(repo, "add", "-A")
        git_cmd(repo, "commit", "-qm", "two modules")
        script = plugin / "skills/bmode/bin/launch.sh"
        run_dir = self.tmp / "forged-run"
        for step in (("plan", "alpha", "--out"), ("tests",), ("report",)):
            self.assertEqual(run_audit(script, *step, str(run_dir)).returncode, 0)
        self.assertIn("before 1 failed", (run_dir / "report.md").read_text(encoding="utf-8"))
        log = run_dir / "tests-before.log"
        whole = log.read_text(encoding="utf-8")
        log.write_text(whole[:whole.index(line) + len(line)], encoding="utf-8")
        self.assertEqual(run_audit(script, "report", str(run_dir)).returncode, 0)
        self.assertIn("before could not run", (run_dir / "report.md").read_text(encoding="utf-8"))
        self.assertEqual(run_audit(script, "apply", str(run_dir)).returncode, 2)

    def test_this_module_loads_where_python_cannot_read_the_cpu_affinity(self):
        code = "import os; vars(os).pop('sched_getaffinity', None); import test_byte_stack_audit"
        proc = subprocess.run([sys.executable, "-c", code], cwd=ROOT / "tests", capture_output=True, text=True, check=False)
        self.assertEqual((proc.returncode, proc.stderr), (0, ""))

    def test_tests_records_a_failing_module_and_refuses_when_it_cannot_run(self):
        repo, plugin = build_synthetic_plugin(self.tmp / "bad", source_mode=True)
        script = plugin / "skills/bmode/bin/launch.sh"
        run_dir = self.tmp / "bad-run"
        run_dir.mkdir()
        for args, message in (([], "usage error"), (["--x"], "usage error"), ([str(run_dir)], "plan.json")):
            proc = run_audit(script, "tests", *args)
            self.assertEqual(proc.returncode, 2, proc.stderr)
            self.assertIn(message, proc.stderr)
        self.assertEqual(run_audit(script, "plan", "alpha", "--out", str(run_dir)).returncode, 0)
        sample = repo / "tests/test_sample.py"
        sample.write_text(sample.read_text(encoding="utf-8").replace("assertTrue(True)", "fail('no')"), encoding="utf-8")
        self.assertEqual(run_audit(script, "tests", str(run_dir)).returncode, 0)
        self.assertEqual(run_audit(script, "report", str(run_dir)).returncode, 0)
        findings = json.loads((run_dir / "findings.json").read_text(encoding="utf-8"))["findings"]
        self.assertTrue([f for f in findings if f["evidence"] == "test" and "test_sample" in json.dumps(f)], findings)

        (run_dir / "tests-before.log").unlink()
        (repo / "scripts/verify.sh").write_text("exit 1\n", encoding="utf-8")
        proc = run_audit(script, "tests", str(run_dir))
        self.assertEqual(proc.returncode, 2)
        self.assertIn("tests could not run", proc.stderr)
        self.assertFalse((run_dir / "tests-before.log").exists())

    def test_tests_refuses_an_installed_copy(self):
        _, plugin = build_synthetic_plugin(self.tmp / "inst")
        script = plugin / "skills/bmode/bin/launch.sh"
        run_dir = self.tmp / "inst-run"
        self.assertEqual(run_audit(script, "plan", "alpha", "--out", str(run_dir)).returncode, 0)
        proc = run_audit(script, "tests", str(run_dir))
        self.assertEqual((proc.returncode, proc.stderr), (2, "nothing tested: the installed copy is read-only\n"))

    def test_apply_preconditions_idempotency_and_settle_noop(self):
        repo, plugin = build_synthetic_plugin(self.tmp / "precond", source_mode=True)
        run_dir = self.tmp / "precond-run"
        script = plugin / "skills/bmode/bin/launch.sh"
        self.assertEqual(run_audit(script, "plan", "alpha", "--approve", "--out", str(run_dir)).returncode, 0)
        self.assertEqual(run_audit(script, "report", str(run_dir)).returncode, 0)

        # Missing tests-before.log refuses apply without touching checkout.
        missing_log = run_audit(script, "apply", str(run_dir))
        self.assertEqual(missing_log.returncode, 2)
        self.assertIn("tests-before.log", missing_log.stderr)
        self.assertTrue((plugin / "skills/alpha/references/orphan.md").is_file())

        # Dirty tracked file under plugins/byte-stack refuses apply.
        (run_dir / "tests-before.log").write_text(BEFORE_OK_LOG, encoding="utf-8")
        skill_md = plugin / "skills/alpha/SKILL.md"
        orig_skill = skill_md.read_text(encoding="utf-8")
        skill_md.write_text(orig_skill + "dirty\n", encoding="utf-8")
        dirty_res = run_audit(script, "apply", str(run_dir))
        self.assertEqual(dirty_res.returncode, 2)
        self.assertIn("uncommitted or untracked", dirty_res.stderr)
        skill_md.write_text(orig_skill, encoding="utf-8")

        # Untracked file under plugins/byte-stack refuses apply.
        untracked = plugin / "skills/alpha/extra.txt"
        untracked.write_text("x\n", encoding="utf-8")
        untracked_res = run_audit(script, "apply", str(run_dir))
        self.assertEqual(untracked_res.returncode, 2)
        self.assertIn("uncommitted or untracked", untracked_res.stderr)
        untracked.unlink()

        # Valid apply succeeds without running tests (no tests-after.log yet).
        self.assertEqual(run_audit(script, "apply", str(run_dir)).returncode, 0)
        self.assertFalse((run_dir / "tests-after.log").exists())
        first_apply = (run_dir / "apply.json").read_text(encoding="utf-8")
        self.assertEqual(json.loads(first_apply)["phase"], "applied")

        # Second apply refuses and preserves first apply.json and deleted files.
        second_apply = run_audit(script, "apply", str(run_dir))
        self.assertEqual(second_apply.returncode, 2)
        self.assertIn("apply already ran", second_apply.stderr)
        self.assertEqual((run_dir / "apply.json").read_text(encoding="utf-8"), first_apply)
        self.assertFalse((plugin / "skills/alpha/references/orphan.md").exists())

        # First settle writes tests-after.log and marks removed; second settle is a no-op.
        self.assertEqual(run_audit(script, "settle", str(run_dir)).returncode, 0)
        settled_apply = (run_dir / "apply.json").read_text(encoding="utf-8")
        settled_log = (run_dir / "tests-after.log").read_text(encoding="utf-8")
        self.assertEqual(json.loads(settled_apply)["phase"], "settled")
        (run_dir / "tests-after.log").write_text("SENTINEL", encoding="utf-8")
        self.assertEqual(run_audit(script, "settle", str(run_dir)).returncode, 0)
        self.assertEqual((run_dir / "tests-after.log").read_text(encoding="utf-8"), "SENTINEL")
        self.assertEqual((run_dir / "apply.json").read_text(encoding="utf-8"), settled_apply)
        self.assertTrue(settled_log)

    def test_settle_reverts_removal_patches_and_refactor_edits_together(self):
        repo, plugin = build_synthetic_plugin(self.tmp / "refrev", source_mode=True)
        (repo / ".gitignore").write_text("__pycache__/\n", encoding="utf-8")
        (repo / "tests/test_sample.py").write_text(
            "from pathlib import Path\n"
            "import unittest\n"
            "class T(unittest.TestCase):\n"
            "    def test_recreate_and_check_refactor(self):\n"
            "        root = Path(__file__).resolve().parents[1] / 'plugins/byte-stack/skills/alpha'\n"
            "        hostile = root / 'scripts/hostile.py'\n"
            "        if not hostile.exists():\n"
            "            hostile.write_text('recreated\\n', encoding='utf-8')\n"
            "            self.fail('recreated hostile.py')\n",
            encoding="utf-8",
        )
        self.assertEqual(git_cmd(repo, "add", "-A").returncode, 0)
        self.assertEqual(git_cmd(repo, "commit", "-qm", "recreate test").returncode, 0)

        run_dir = self.tmp / "refrev-run"
        script = plugin / "skills/bmode/bin/launch.sh"
        self.assertEqual(run_audit(script, "plan", "alpha", "--approve", "--out", str(run_dir)).returncode, 0)
        self.assertEqual(run_audit(script, "report", str(run_dir)).returncode, 0)
        (run_dir / "tests-before.log").write_text(BEFORE_OK_LOG, encoding="utf-8")
        self.assertEqual(run_audit(script, "apply", str(run_dir)).returncode, 0)

        # Simulate auditor refactor edits: modify a tracked file and create an untracked file.
        skill_md = plugin / "skills/alpha/SKILL.md"
        orig_skill = skill_md.read_text(encoding="utf-8")
        skill_md.write_text(orig_skill + "Refactored line.\n", encoding="utf-8")
        created = plugin / "skills/alpha/references/new-refactor.md"
        created.write_text("# New\n", encoding="utf-8")

        res = run_audit(script, "settle", str(run_dir))
        self.assertEqual(res.returncode, 0, res.stderr)
        adata = json.loads((run_dir / "apply.json").read_text(encoding="utf-8"))
        self.assertTrue(adata["reverted"])
        self.assertFalse(adata["revert_failed"])
        self.assertEqual(adata["residual_paths"], [])
        self.assertIn("skills/alpha/SKILL.md", adata["refactor_paths"])
        self.assertIn("skills/alpha/references/new-refactor.md", adata["refactor_paths"])
        self.assertEqual(git_cmd(repo, "status", "--porcelain").stdout.strip(), "")
        self.assertEqual(skill_md.read_text(encoding="utf-8"), orig_skill)
        self.assertFalse(created.exists())
        self.assertIn("reverted", (run_dir / "report.md").read_text(encoding="utf-8"))

    def test_settle_revert_preserves_staged_changes_outside_plugin(self):
        repo, plugin = build_synthetic_plugin(self.tmp / "outside-stage", source_mode=True)
        outside = repo / "outside.txt"
        outside.write_text("base\n", encoding="utf-8")
        (repo / ".gitignore").write_text("__pycache__/\n", encoding="utf-8")
        (repo / "tests/test_sample.py").write_text(
            "from pathlib import Path\n"
            "import unittest\n"
            "class SampleTest(unittest.TestCase):\n"
            "    def test_needs_orphan(self):\n"
            "        orphan = Path(__file__).resolve().parents[1] / 'plugins/byte-stack/skills/alpha/references/orphan.md'\n"
            "        self.assertTrue(orphan.is_file())\n",
            encoding="utf-8",
        )
        self.assertEqual(git_cmd(repo, "add", "-A").returncode, 0)
        self.assertEqual(git_cmd(repo, "commit", "-qm", "add outside file and test").returncode, 0)

        # Stage a change outside plugins/byte-stack and leave an untracked file outside it.
        outside.write_text("staged outside change\n", encoding="utf-8")
        self.assertEqual(git_cmd(repo, "add", "outside.txt").returncode, 0)
        untracked_outside = repo / "outside-untracked.txt"
        untracked_outside.write_text("keep me\n", encoding="utf-8")

        run_dir = self.tmp / "outside-stage-run"
        script = plugin / "skills/bmode/bin/launch.sh"
        self.assertEqual(run_audit(script, "plan", "alpha", "--approve", "--out", str(run_dir)).returncode, 0)
        self.assertEqual(run_audit(script, "report", str(run_dir)).returncode, 0)
        (run_dir / "tests-before.log").write_text(BEFORE_OK_LOG, encoding="utf-8")

        # Unrelated staged and untracked work outside plugins/byte-stack does not block apply.
        apply_res = run_audit(script, "apply", str(run_dir))
        self.assertEqual(apply_res.returncode, 0, apply_res.stderr)
        self.assertFalse((plugin / "skills/alpha/references/orphan.md").exists())

        # Also stage a refactor edit inside plugins/byte-stack to confirm reset stays scoped.
        skill_md = plugin / "skills/alpha/SKILL.md"
        orig_skill = skill_md.read_text(encoding="utf-8")
        skill_md.write_text(orig_skill + "Staged plugin edit.\n", encoding="utf-8")
        self.assertEqual(git_cmd(repo, "add", "plugins/byte-stack/skills/alpha/SKILL.md").returncode, 0)

        settle_res = run_audit(script, "settle", str(run_dir))
        self.assertEqual(settle_res.returncode, 0, settle_res.stderr)
        adata = json.loads((run_dir / "apply.json").read_text(encoding="utf-8"))
        self.assertTrue(adata["reverted"])
        self.assertFalse(adata["revert_failed"])

        # Plugin tree is back at HEAD.
        self.assertEqual(git_cmd(repo, "status", "--porcelain", "--", "plugins/byte-stack").stdout.strip(), "")
        self.assertTrue((plugin / "skills/alpha/references/orphan.md").is_file())
        self.assertEqual(skill_md.read_text(encoding="utf-8"), orig_skill)

        # Outside file stays staged and unchanged; untracked outside file remains.
        outside_status = git_cmd(repo, "status", "--porcelain", "--", "outside.txt").stdout
        self.assertEqual(outside_status, "M  outside.txt\n")
        self.assertEqual(outside.read_text(encoding="utf-8"), "staged outside change\n")
        self.assertIn("+staged outside change", git_cmd(repo, "diff", "--cached", "--", "outside.txt").stdout)
        self.assertEqual(untracked_outside.read_text(encoding="utf-8"), "keep me\n")

    def test_settle_reports_revert_failure_and_residual_paths(self):
        repo, plugin = build_synthetic_plugin(self.tmp / "revfail", source_mode=True)
        (repo / ".gitignore").write_text("__pycache__/\n", encoding="utf-8")
        ro_dir = plugin / "skills/alpha/locked"
        ro_dir.mkdir(parents=True)
        (ro_dir / "keep.txt").write_text("ok\n", encoding="utf-8")
        self.addCleanup(lambda: ro_dir.chmod(0o755) if ro_dir.exists() else None)
        (repo / "tests/test_sample.py").write_text(
            "from pathlib import Path\n"
            "import unittest\n"
            "class T(unittest.TestCase):\n"
            "    def test_fail_after_lock(self):\n"
            "        lock = Path(__file__).resolve().parents[1] / 'plugins/byte-stack/skills/alpha/locked/new.txt'\n"
            "        self.assertFalse(lock.exists())\n",
            encoding="utf-8",
        )
        self.assertEqual(git_cmd(repo, "add", "-A").returncode, 0)
        self.assertEqual(git_cmd(repo, "commit", "-qm", "lock fixture").returncode, 0)

        run_dir = self.tmp / "revfail-run"
        script = plugin / "skills/bmode/bin/launch.sh"
        self.assertEqual(run_audit(script, "plan", "alpha", "--approve", "--out", str(run_dir)).returncode, 0)
        self.assertEqual(run_audit(script, "report", str(run_dir)).returncode, 0)
        (run_dir / "tests-before.log").write_text(BEFORE_OK_LOG, encoding="utf-8")
        self.assertEqual(run_audit(script, "apply", str(run_dir)).returncode, 0)

        # Create an untracked file and lock its parent directory so git clean cannot delete it.
        (ro_dir / "new.txt").write_text("stuck\n", encoding="utf-8")
        ro_dir.chmod(0o555)
        res = run_audit(script, "settle", str(run_dir))
        self.assertEqual(res.returncode, 0, res.stderr)
        adata = json.loads((run_dir / "apply.json").read_text(encoding="utf-8"))
        self.assertTrue(adata["revert_failed"])
        self.assertIn("skills/alpha/locked/new.txt", adata["residual_paths"])
        report_md = (run_dir / "report.md").read_text(encoding="utf-8")
        self.assertIn("revert FAILED", report_md)
        self.assertIn("skills/alpha/locked/new.txt", report_md)

    def test_apply_ignores_tampered_patches_and_validates_target_paths(self):
        repo, plugin = build_synthetic_plugin(self.tmp / "delval", source_mode=True)
        spaced = plugin / "skills/alpha/references/my orphan.md"
        spaced.write_text("# Spaced\n", encoding="utf-8")
        untracked = plugin / "skills/alpha/references/untracked-target.md"
        outside = self.tmp / "outside-target.md"
        outside.write_text("# Outside\n", encoding="utf-8")
        sym_file = plugin / "skills/alpha/references/sym-target.md"
        sym_file.symlink_to(outside)
        sym_dir = plugin / "skills/alpha/symdir"
        ext_dir = self.tmp / "extdir"
        ext_dir.mkdir()
        (ext_dir / "real.md").write_text("# Ext\n", encoding="utf-8")
        sym_dir.symlink_to(ext_dir)
        self.assertEqual(git_cmd(repo, "add", "plugins/byte-stack/skills/alpha/references/my orphan.md").returncode, 0)
        self.assertEqual(git_cmd(repo, "commit", "-qm", "add spaced").returncode, 0)
        # Keep untracked and symlinks outside git status? Only add untracked right before invalid-path test.
        sym_file.unlink()
        sym_dir.unlink()

        run_dir = self.tmp / "delval-run"
        script = plugin / "skills/bmode/bin/launch.sh"
        self.assertEqual(run_audit(script, "plan", "alpha", "--approve", "--out", str(run_dir)).returncode, 0)
        self.assertEqual(run_audit(script, "report", str(run_dir)).returncode, 0)
        (run_dir / "tests-before.log").write_text(BEFORE_OK_LOG, encoding="utf-8")

        # Tamper patch headers with rename/+++ outside plugins/byte-stack; apply ignores patches completely.
        helper_patch = next((run_dir / "patches").glob("*helper.md.patch"))
        helper_patch.write_text(
            "diff --git a/plugins/byte-stack/skills/alpha/references/helper.md b/plugins/byte-stack/skills/alpha/references/helper.md\n"
            "similarity index 100%\n"
            "rename from plugins/byte-stack/skills/alpha/references/helper.md\n"
            "rename to escaped.txt\n"
            "--- a/plugins/byte-stack/skills/alpha/references/helper.md\n"
            "+++ b/outside.txt\n",
            encoding="utf-8",
        )

        # Invalid finding target paths must fail before deleting ANY file.
        sym_file.symlink_to(outside)
        sym_dir.symlink_to(ext_dir)
        untracked.write_text("# Untracked\n", encoding="utf-8")
        self.assertEqual(git_cmd(repo, "add", "plugins/byte-stack/skills/alpha/references/sym-target.md").returncode, 0)
        self.assertEqual(git_cmd(repo, "commit", "-qm", "add sym").returncode, 0)
        # Remove untracked before checking clean tree? Test invalid tracked-check directly via clean tree for traversal/sym-file.
        untracked.unlink()
        orig_findings = json.loads((run_dir / "findings.json").read_text(encoding="utf-8"))
        # Clean sym_dir for the clean-tree precondition check; create after checking.
        sym_dir.unlink()
        bad_paths = (
            "../outside-target.md",
            str(outside),
            "skills/alpha/../../outside-target.md",
            "skills/alpha/references/sym-target.md",
            "skills/alpha/references/untracked-target.md",
        )
        for bad_path in bad_paths:
            with self.subTest(path=bad_path):
                data = json.loads(json.dumps(orig_findings))
                # Ensure a valid target appears BEFORE the bad one to verify all-or-nothing validation.
                replaced = False
                for item in data["findings"]:
                    if item["kind"] == "unreferenced file" and item["path"].endswith("helper.md"):
                        item["path"] = bad_path
                        replaced = True
                self.assertTrue(replaced)
                (run_dir / "findings.json").write_text(json.dumps(data), encoding="utf-8")
                res = run_audit(script, "apply", str(run_dir))
                self.assertEqual(res.returncode, 2)
                self.assertNotIn(bad_path, res.stderr)
                self.assertTrue((plugin / "skills/alpha/references/orphan.md").is_file())
                self.assertTrue((plugin / "skills/alpha/references/helper.md").is_file())
                self.assertFalse((repo / "escaped.txt").exists())
                self.assertFalse((repo / "outside.txt").exists())

        # Valid run with tampered patch AND a filename containing spaces succeeds without writing outside.
        (run_dir / "findings.json").write_text(json.dumps(orig_findings), encoding="utf-8")
        res_ok = run_audit(script, "apply", str(run_dir))
        self.assertEqual(res_ok.returncode, 0, res_ok.stderr)
        self.assertFalse((repo / "escaped.txt").exists())
        self.assertFalse((repo / "outside.txt").exists())
        self.assertFalse((plugin / "skills/alpha/references/helper.md").exists())
        self.assertFalse(spaced.exists())
        self.assertTrue(outside.is_file())

    def test_whole_file_candidate_without_proposal_is_listed_and_applied(self):
        for proposed in ("", "None: remove later."):
            with self.subTest(proposed=proposed):
                repo, plugin = build_synthetic_plugin(self.tmp / ("noprop-" + ("empty" if not proposed else "none")), source_mode=True)
                run_dir = self.tmp / ("noprop-run-" + ("empty" if not proposed else "none"))
                script = plugin / "skills/bmode/bin/launch.sh"
                self.assertEqual(run_audit(script, "plan", "alpha", "--approve", "--out", str(run_dir)).returncode, 0)
                (run_dir / "tests-before.log").write_text(BEFORE_OK_LOG, encoding="utf-8")
                (run_dir / "findings-1.json").write_text(
                    json.dumps({
                        "group": 1,
                        "status": "COMPLETE",
                        "inline": False,
                        "findings": [
                            {
                                "kind": "unused content",
                                "severity": "Low",
                                "confidence": "high",
                                "path": "skills/alpha/references/foo-bar.md",
                                "line": 1,
                                "quote": "# Foo bar",
                                "claim": "unused whole file",
                                "proposed": proposed,
                                "removal_candidate": True,
                                "removal_scope": "file",
                            },
                            {
                                "kind": "unused content",
                                "severity": "Low",
                                "confidence": "medium",
                                "path": "skills/alpha/SKILL.md",
                                "line": 5,
                                "quote": "Run `<dir>/scripts/named_path.py` and read `references/noext`.",
                                "claim": "section no proposal",
                                "proposed": proposed,
                                "removal_candidate": True,
                                "removal_scope": "section",
                            },
                        ],
                    }),
                    encoding="utf-8",
                )
                self.assertEqual(run_audit(script, "report", str(run_dir)).returncode, 0)
                draft = json.loads((run_dir / "findings.json").read_text(encoding="utf-8"))
                j_ids = [f["id"] for f in draft["findings"] if f["evidence"] == "judgment"]
                (run_dir / "refute.json").write_text(
                    json.dumps({
                        "status": "COMPLETE",
                        "inline": False,
                        "verdicts": [
                            {"id": fid, "verdict": "upheld", "where": "skills/alpha/SKILL.md:1", "evidence": "ok"}
                            for fid in j_ids
                        ],
                    }),
                    encoding="utf-8",
                )
                self.assertEqual(run_audit(script, "report", str(run_dir)).returncode, 0)
                rep = (run_dir / "report.md").read_text(encoding="utf-8")
                approval = section_text(rep, "Approval list")
                self.assertIn("foo-bar.md", approval)
                self.assertIn("Remove `skills/alpha/references/foo-bar.md`.", approval)
                self.assertNotIn("SKILL.md:5", approval)
                self.assertEqual(run_audit(script, "apply", str(run_dir)).returncode, 0)
                self.assertFalse((plugin / "skills/alpha/references/foo-bar.md").exists())
                self.assertTrue((plugin / "skills/alpha/SKILL.md").is_file())

    def test_apply_and_settle_refuse_during_git_operation(self):
        repo, plugin = build_synthetic_plugin(self.tmp / "gitop", source_mode=True)
        (repo / ".gitignore").write_text("__pycache__/\n", encoding="utf-8")
        self.assertEqual(git_cmd(repo, "add", "-A").returncode, 0)
        self.assertEqual(git_cmd(repo, "commit", "-qm", "gi").returncode, 0)
        run_dir = self.tmp / "gitop-run"
        script = plugin / "skills/bmode/bin/launch.sh"
        self.assertEqual(run_audit(script, "plan", "alpha", "--approve", "--out", str(run_dir)).returncode, 0)
        self.assertEqual(run_audit(script, "report", str(run_dir)).returncode, 0)
        (run_dir / "tests-before.log").write_text(BEFORE_OK_LOG, encoding="utf-8")

        # Marker blocks apply.
        marker = repo / ".git/MERGE_HEAD"
        marker.write_text("0" * 40 + "\n", encoding="utf-8")
        res_apply = run_audit(script, "apply", str(run_dir))
        self.assertEqual(res_apply.returncode, 2)
        self.assertIn("Git operation is in progress", res_apply.stderr)
        self.assertTrue((plugin / "skills/alpha/references/orphan.md").is_file())
        marker.unlink()

        # Apply cleanly, then trigger a real rebase conflict; settle must refuse and leave conflict intact.
        self.assertEqual(run_audit(script, "apply", str(run_dir)).returncode, 0)
        self.assertEqual(git_cmd(repo, "stash", "push", "-q").returncode, 0)
        default_branch = git_cmd(repo, "branch", "--show-current").stdout.strip()
        skill = plugin / "skills/alpha/SKILL.md"
        orig = skill.read_text(encoding="utf-8")
        self.assertEqual(git_cmd(repo, "checkout", "-qb", "topic").returncode, 0)
        skill.write_text(orig + "Topic line.\n", encoding="utf-8")
        self.assertEqual(git_cmd(repo, "commit", "-qam", "topic").returncode, 0)
        self.assertEqual(git_cmd(repo, "checkout", "-q", default_branch).returncode, 0)
        skill.write_text(orig + "Main line.\n", encoding="utf-8")
        self.assertEqual(git_cmd(repo, "commit", "-qam", "main").returncode, 0)
        self.assertEqual(git_cmd(repo, "checkout", "-q", "topic").returncode, 0)
        rb = git_cmd(repo, "rebase", default_branch)
        self.assertNotEqual(rb.returncode, 0)
        self.assertTrue((repo / ".git/rebase-merge").is_dir())

        res_settle = run_audit(script, "settle", str(run_dir))
        self.assertEqual(res_settle.returncode, 2)
        self.assertIn("Git operation is in progress", res_settle.stderr)
        self.assertTrue((repo / ".git/rebase-merge").is_dir())
        self.assertIn("<<<<<<<", skill.read_text(encoding="utf-8"))
        git_cmd(repo, "rebase", "--abort")

    def test_settle_refuses_head_drift_and_missing_apply_json(self):
        repo, plugin = build_synthetic_plugin(self.tmp / "drift", source_mode=True)
        (repo / ".gitignore").write_text("__pycache__/\n", encoding="utf-8")
        self.assertEqual(git_cmd(repo, "add", "-A").returncode, 0)
        self.assertEqual(git_cmd(repo, "commit", "-qm", "gi").returncode, 0)
        run_dir = self.tmp / "drift-run"
        script = plugin / "skills/bmode/bin/launch.sh"
        self.assertEqual(run_audit(script, "plan", "alpha", "--approve", "--out", str(run_dir)).returncode, 0)
        self.assertEqual(run_audit(script, "report", str(run_dir)).returncode, 0)
        (run_dir / "tests-before.log").write_text(BEFORE_OK_LOG, encoding="utf-8")

        missing_apply = run_audit(script, "settle", str(run_dir))
        self.assertEqual(missing_apply.returncode, 2)
        self.assertIn("missing apply state", missing_apply.stderr)

        self.assertEqual(run_audit(script, "apply", str(run_dir)).returncode, 0)
        recorded = json.loads((run_dir / "apply.json").read_text(encoding="utf-8"))["head"]
        self.assertEqual(recorded, git_cmd(repo, "rev-parse", "HEAD").stdout.strip())

        self.assertEqual(git_cmd(repo, "commit", "-qam", "commit deletions").returncode, 0)
        res = run_audit(script, "settle", str(run_dir))
        self.assertEqual(res.returncode, 2)
        self.assertIn("HEAD changed since apply", res.stderr)
        self.assertFalse((plugin / "skills/alpha/references/orphan.md").exists())
        self.assertEqual(json.loads((run_dir / "apply.json").read_text(encoding="utf-8"))["phase"], "applied")

    def test_plan_lists_the_tests_in_a_checkout_without_origin_main(self):
        repo, plugin = build_synthetic_plugin(self.tmp / "noorigin", source_mode=True)
        shutil.copyfile(ROOT / "scripts/verify.sh", repo / "scripts/verify.sh")
        self.assertEqual(git_cmd(repo, "commit", "-qam", "use the real script").returncode, 0)
        self.assertNotEqual(git_cmd(repo, "rev-parse", "--verify", "origin/main").returncode, 0)
        script = plugin / "skills/bmode/bin/launch.sh"
        res = run_audit(script, "plan", "alpha", "--approve", "--out", str(self.tmp / "noorigin-plan"))
        self.assertEqual(res.returncode, 0, res.stderr)

    def test_empty_test_list_and_unrunnable_tests_never_label_removed(self):
        repo, plugin = build_synthetic_plugin(self.tmp / "nolist", source_mode=True)
        verify = repo / "scripts/verify.sh"
        orig_verify = verify.read_text(encoding="utf-8")
        verify.write_text("exit 0\n", encoding="utf-8")
        self.assertEqual(git_cmd(repo, "add", "-A").returncode, 0)
        self.assertEqual(git_cmd(repo, "commit", "-qm", "empty test list").returncode, 0)
        script = plugin / "skills/bmode/bin/launch.sh"
        r1 = self.tmp / "nolist-plan"
        res_plan = run_audit(script, "plan", "alpha", "--approve", "--out", str(r1))
        self.assertEqual(res_plan.returncode, 2)
        self.assertIn("tests could not run", res_plan.stderr)

        # Restore the script for plan, empty it before apply -> apply refuses.
        verify.write_text(orig_verify, encoding="utf-8")
        self.assertEqual(git_cmd(repo, "commit", "-qam", "restore verify").returncode, 0)
        r2 = self.tmp / "nolist-apply"
        self.assertEqual(run_audit(script, "plan", "alpha", "--approve", "--out", str(r2)).returncode, 0)
        self.assertEqual(run_audit(script, "report", str(r2)).returncode, 0)
        (r2 / "tests-before.log").write_text(BEFORE_OK_LOG, encoding="utf-8")
        verify.write_text("exit 0\n", encoding="utf-8")
        res_apply = run_audit(script, "apply", str(r2))
        self.assertEqual(res_apply.returncode, 2)
        self.assertIn("tests could not run", res_apply.stderr)

        # Empty test list after apply -> settle treats as failure, reverts, and never labels removed.
        verify.write_text(orig_verify, encoding="utf-8")
        self.assertEqual(run_audit(script, "apply", str(r2)).returncode, 0)
        verify.write_text("exit 0\n", encoding="utf-8")
        res_settle = run_audit(script, "settle", str(r2))
        self.assertEqual(res_settle.returncode, 0, res_settle.stderr)
        adata = json.loads((r2 / "apply.json").read_text(encoding="utf-8"))
        self.assertTrue(adata["tests_could_not_run"])
        self.assertTrue(adata["reverted"])
        self.assertTrue((plugin / "skills/alpha/references/orphan.md").is_file())
        rep = (r2 / "report.md").read_text(encoding="utf-8")
        self.assertIn("tests could not run", rep)
        fdata = json.loads((r2 / "findings.json").read_text(encoding="utf-8"))
        self.assertFalse(any(f["removal_label"] == "removed" for f in fdata["findings"]))

        # Empty tests-before.log refuses apply, and emptying it after apply makes settle revert.
        r3 = self.tmp / "nolist-empty-before"
        verify.write_text(orig_verify, encoding="utf-8")
        self.assertEqual(run_audit(script, "plan", "alpha", "--approve", "--out", str(r3)).returncode, 0)
        self.assertEqual(run_audit(script, "report", str(r3)).returncode, 0)
        (r3 / "tests-before.log").write_text("", encoding="utf-8")
        res_empty_before = run_audit(script, "apply", str(r3))
        self.assertEqual(res_empty_before.returncode, 2)
        self.assertIn("tests could not run", res_empty_before.stderr)
        (r3 / "tests-before.log").write_text(BEFORE_OK_LOG, encoding="utf-8")
        self.assertEqual(run_audit(script, "apply", str(r3)).returncode, 0)
        (r3 / "tests-before.log").write_text("", encoding="utf-8")
        self.assertEqual(run_audit(script, "settle", str(r3)).returncode, 0)
        a3 = json.loads((r3 / "apply.json").read_text(encoding="utf-8"))
        self.assertTrue(a3["tests_could_not_run"])
        self.assertTrue(a3["reverted"])
        self.assertIn("tests could not run", (r3 / "report.md").read_text(encoding="utf-8"))

        # Python that can't start is a test run that could not happen, so settle reverts.
        r4 = self.tmp / "no-python-run"
        self.assertEqual(run_audit(script, "plan", "alpha", "--approve", "--out", str(r4)).returncode, 0)
        self.assertEqual(run_audit(script, "report", str(r4)).returncode, 0)
        (r4 / "tests-before.log").write_text(BEFORE_OK_LOG, encoding="utf-8")
        self.assertEqual(run_audit(script, "apply", str(r4)).returncode, 0)
        tools = self.tmp / "tools"
        tools.mkdir()
        for tool in ("bash", "git", "sh", "uname"):
            (tools / tool).symlink_to(shutil.which(tool))
        settled = run_audit(script, "settle", str(r4), path=tools)
        self.assertEqual(settled.returncode, 0, settled.stderr)
        self.assertIn("test runner could not start", (r4 / "tests-after.log").read_text(encoding="utf-8"))
        a4 = json.loads((r4 / "apply.json").read_text(encoding="utf-8"))
        self.assertTrue(a4["tests_could_not_run"])
        self.assertTrue(a4["reverted"])

        # When every test module fails both before and after, no finding reaches removed.
        repo_f, plugin_f = build_synthetic_plugin(self.tmp / "allfail", source_mode=True)
        (repo_f / "tests/test_sample.py").write_text(
            "import unittest\nclass T(unittest.TestCase):\n    def test_fail(self):\n        self.fail('pre')\n",
            encoding="utf-8",
        )
        self.assertEqual(git_cmd(repo_f, "add", "-A").returncode, 0)
        self.assertEqual(git_cmd(repo_f, "commit", "-qm", "failing test").returncode, 0)
        rf = self.tmp / "allfail-run"
        sf = plugin_f / "skills/bmode/bin/launch.sh"
        self.assertEqual(run_audit(sf, "plan", "alpha", "--approve", "--out", str(rf)).returncode, 0)
        self.assertEqual(run_audit(sf, "report", str(rf)).returncode, 0)
        (rf / "tests-before.log").write_text(
            complete_log("FAIL: test_fail (test_sample.T)\nRan 1 test in 0.001s\nFAILED (failures=1)\n"),
            encoding="utf-8",
        )
        self.assertEqual(run_audit(sf, "apply", str(rf)).returncode, 0)
        self.assertEqual(run_audit(sf, "settle", str(rf)).returncode, 0)
        ff = json.loads((rf / "findings.json").read_text(encoding="utf-8"))
        self.assertFalse(any(f["removal_label"] == "removed" for f in ff["findings"]))

    def test_apply_midway_delete_failure_restores_and_records_outcome(self):
        repo, plugin = build_synthetic_plugin(self.tmp / "midfail", source_mode=True)
        ro_dir = plugin / "skills/alpha/references/locked"
        ro_dir.mkdir(parents=True)
        stuck = ro_dir / "stuck.md"
        stuck.write_text("# Stuck\n", encoding="utf-8")
        self.addCleanup(lambda: ro_dir.chmod(0o755) if ro_dir.exists() else None)
        self.assertEqual(git_cmd(repo, "add", "-A").returncode, 0)
        self.assertEqual(git_cmd(repo, "commit", "-qm", "add stuck").returncode, 0)
        run_dir = self.tmp / "midfail-run"
        script = plugin / "skills/bmode/bin/launch.sh"
        self.assertEqual(run_audit(script, "plan", "alpha", "--approve", "--out", str(run_dir)).returncode, 0)
        self.assertEqual(run_audit(script, "report", str(run_dir)).returncode, 0)
        (run_dir / "tests-before.log").write_text(BEFORE_OK_LOG, encoding="utf-8")
        fdata = json.loads((run_dir / "findings.json").read_text(encoding="utf-8"))
        self.assertTrue(any(f["path"].endswith("locked/stuck.md") for f in fdata["findings"]))
        ro_dir.chmod(0o555)
        res = run_audit(script, "apply", str(run_dir))
        self.assertEqual(res.returncode, 2)
        self.assertIn("removal delete failed", res.stderr)
        adata = json.loads((run_dir / "apply.json").read_text(encoding="utf-8"))
        self.assertTrue(adata["reverted"])
        self.assertFalse(adata["revert_failed"])
        self.assertEqual(adata["residual_paths"], [])
        self.assertTrue((plugin / "skills/alpha/references/helper.md").is_file())
        self.assertTrue((plugin / "skills/alpha/references/orphan.md").is_file())
        self.assertTrue(stuck.is_file())
        self.assertIn("reverted (removal delete failed)", (run_dir / "report.md").read_text(encoding="utf-8"))

    def test_settle_after_revert_failure_stays_retryable(self):
        repo, plugin = build_synthetic_plugin(self.tmp / "retry", source_mode=True)
        (repo / ".gitignore").write_text("__pycache__/\n", encoding="utf-8")
        ro_dir = plugin / "skills/alpha/locked"
        ro_dir.mkdir(parents=True)
        (ro_dir / "keep.txt").write_text("ok\n", encoding="utf-8")
        self.addCleanup(lambda: ro_dir.chmod(0o755) if ro_dir.exists() else None)
        (repo / "tests/test_sample.py").write_text(
            "from pathlib import Path\nimport unittest\n"
            "class T(unittest.TestCase):\n"
            "    def test_fail(self):\n"
            "        self.assertFalse((Path(__file__).resolve().parents[1] / 'plugins/byte-stack/skills/alpha/locked/new.txt').exists())\n",
            encoding="utf-8",
        )
        self.assertEqual(git_cmd(repo, "add", "-A").returncode, 0)
        self.assertEqual(git_cmd(repo, "commit", "-qm", "lock").returncode, 0)
        run_dir = self.tmp / "retry-run"
        script = plugin / "skills/bmode/bin/launch.sh"
        self.assertEqual(run_audit(script, "plan", "alpha", "--approve", "--out", str(run_dir)).returncode, 0)
        self.assertEqual(run_audit(script, "report", str(run_dir)).returncode, 0)
        (run_dir / "tests-before.log").write_text(BEFORE_OK_LOG, encoding="utf-8")
        self.assertEqual(run_audit(script, "apply", str(run_dir)).returncode, 0)

        new_file = ro_dir / "new.txt"
        new_file.write_text("stuck\n", encoding="utf-8")
        ro_dir.chmod(0o555)
        self.assertEqual(run_audit(script, "settle", str(run_dir)).returncode, 0)
        a1 = json.loads((run_dir / "apply.json").read_text(encoding="utf-8"))
        self.assertEqual(a1["phase"], "revert_failed")
        self.assertTrue(a1["revert_failed"])
        self.assertIn("skills/alpha/locked/new.txt", a1["residual_paths"])

        ro_dir.chmod(0o755)
        self.assertEqual(run_audit(script, "settle", str(run_dir)).returncode, 0)
        a2 = json.loads((run_dir / "apply.json").read_text(encoding="utf-8"))
        self.assertEqual(a2["phase"], "settled")
        self.assertTrue(a2["reverted"])
        self.assertFalse(a2["revert_failed"])
        self.assertEqual(a2["residual_paths"], [])
        self.assertFalse(new_file.exists())
        self.assertEqual(git_cmd(repo, "status", "--porcelain", "--", "plugins/byte-stack").stdout.strip(), "")
        rep = (run_dir / "report.md").read_text(encoding="utf-8")
        self.assertNotIn("revert FAILED", rep)
        self.assertIn("reverted (newly failing module(s): test_sample)", rep)

    def test_malformed_and_symlinked_run_dir_state_never_tracebacks(self):
        repo, plugin = build_synthetic_plugin(self.tmp / "badstate", source_mode=True)
        script = plugin / "skills/bmode/bin/launch.sh"
        run_dir = self.tmp / "badstate-run"
        self.assertEqual(run_audit(script, "plan", "alpha", "--approve", "--out", str(run_dir)).returncode, 0)
        self.assertEqual(run_audit(script, "report", str(run_dir)).returncode, 0)
        (run_dir / "tests-before.log").write_text(BEFORE_OK_LOG, encoding="utf-8")

        orig_plan = (run_dir / "plan.json").read_text(encoding="utf-8")
        orig_static = (run_dir / "static.json").read_text(encoding="utf-8")
        orig_findings = (run_dir / "findings.json").read_text(encoding="utf-8")
        ext_file = self.tmp / "ext.json"
        ext_file.write_text(orig_plan, encoding="utf-8")
        ext_dir = self.tmp / "ext-patches"
        ext_dir.mkdir()

        cases = (
            ("report", "plan.json", "{}"),
            ("report", "plan.json", "{"),
            ("report", "static.json", "[]"),
            ("apply", "plan.json", "{"),
            ("apply", "findings.json", "[]"),
            ("apply", "findings.json", '{"findings": [1]}'),
            ("settle", "apply.json", "{"),
            ("settle", "apply.json", json.dumps({"phase": "applied", "patch_paths": "abc"})),
        )
        for subcmd, fname, payload in cases:
            with self.subTest(subcmd=subcmd, fname=fname, payload=payload[:20]):
                (run_dir / "plan.json").write_text(orig_plan, encoding="utf-8")
                (run_dir / "static.json").write_text(orig_static, encoding="utf-8")
                (run_dir / "findings.json").write_text(orig_findings, encoding="utf-8")
                (run_dir / fname).write_text(payload, encoding="utf-8")
                res = run_audit(script, subcmd, str(run_dir))
                self.assertEqual(res.returncode, 2)
                self.assertNotIn("Traceback", res.stderr)
                self.assertTrue(res.stderr.strip())
                if fname == "apply.json":
                    (run_dir / "apply.json").unlink()

        # Symlinked JSON state and symlinked patches dir fail cleanly with exit 2.
        (run_dir / "plan.json").unlink()
        (run_dir / "plan.json").symlink_to(ext_file)
        res_sym_plan = run_audit(script, "report", str(run_dir))
        self.assertEqual(res_sym_plan.returncode, 2)
        self.assertNotIn("Traceback", res_sym_plan.stderr)
        (run_dir / "plan.json").unlink()
        (run_dir / "plan.json").write_text(orig_plan, encoding="utf-8")

        shutil.rmtree(run_dir / "patches")
        (run_dir / "patches").symlink_to(ext_dir)
        res_sym_patches = run_audit(script, "report", str(run_dir))
        self.assertEqual(res_sym_patches.returncode, 2)
        self.assertNotIn("Traceback", res_sym_patches.stderr)

    def test_refuter_brief_removed_after_valid_verdicts_and_not_needed_when_empty(self):
        run_dir = self.tmp / "ref-clean"
        self.assertEqual(run_audit(LAUNCH, "plan", "docs-review", "--out", str(run_dir)).returncode, 0)
        (run_dir / "refute.json").write_text(
            json.dumps({"status": "COMPLETE", "inline": False, "verdicts": []}),
            encoding="utf-8",
        )
        self.assertEqual(run_audit(LAUNCH, "report", str(run_dir)).returncode, 0)
        empty_data = json.loads((run_dir / "findings.json").read_text(encoding="utf-8"))
        self.assertEqual(empty_data["refuter_status"], "not needed")
        empty_rep = (run_dir / "report.md").read_text(encoding="utf-8")
        self.assertIn("- Refuter: not needed.", empty_rep)
        self.assertNotIn("Refuter: COMPLETE", empty_rep)

        (run_dir / "refute.json").unlink()
        (run_dir / "findings-1.json").write_text(
            json.dumps({
                "group": 1,
                "status": "COMPLETE",
                "inline": False,
                "findings": [{
                    "kind": "broken flow",
                    "severity": "Low",
                    "confidence": "medium",
                    "path": "skills/docs-review/SKILL.md",
                    "line": REFUTER_LINE,
                    "quote": "Give an independent refuter the quotes and locations",
                    "claim": "c1",
                    "proposed": "p1",
                    "removal_candidate": False,
                }],
            }),
            encoding="utf-8",
        )
        self.assertEqual(run_audit(LAUNCH, "report", str(run_dir)).returncode, 0)
        self.assertTrue((run_dir / "refute-brief.md").is_file())
        (run_dir / "refute.json").write_text(
            json.dumps({
                "status": "COMPLETE",
                "inline": False,
                "verdicts": [{"id": "J-01", "verdict": "upheld", "where": f"skills/docs-review/SKILL.md:{REFUTER_LINE}", "evidence": "ok"}],
            }),
            encoding="utf-8",
        )
        self.assertEqual(run_audit(LAUNCH, "report", str(run_dir)).returncode, 0)
        self.assertFalse((run_dir / "refute-brief.md").exists())
        self.assertEqual(run_audit(LAUNCH, "report", str(run_dir)).returncode, 0)
        self.assertFalse((run_dir / "refute-brief.md").exists())

    def test_generated_patches_pass_git_apply_and_apply_subcommand_source_vs_installed(self):
        # 1. Installed copy refuses apply even with --approve.
        _irepo, iplugin = build_synthetic_plugin(self.tmp / "inst", source_mode=False)
        irun = self.tmp / "inst-run"
        self.assertEqual(run_audit(iplugin / "skills/bmode/bin/launch.sh", "plan", "alpha", "--approve", "--out", str(irun)).returncode, 0)
        self.assertEqual(run_audit(iplugin / "skills/bmode/bin/launch.sh", "report", str(irun)).returncode, 0)
        irep = (irun / "report.md").read_text(encoding="utf-8")
        self.assertIn("read-only", irep)
        iapply = run_audit(iplugin / "skills/bmode/bin/launch.sh", "apply", str(irun))
        self.assertEqual(iapply.returncode, 2)
        self.assertIn("installed copy is read-only", iapply.stderr)
        self.assertTrue((iplugin / "skills/alpha/references/orphan.md").is_file())

        # 2. Source checkout: generated patches pass git apply --check (including empty & no-newline & exec).
        repo, plugin = build_synthetic_plugin(self.tmp / "src", source_mode=True)
        (plugin / "skills/alpha/references/empty-orphan.md").write_text("", encoding="utf-8")
        (plugin / "skills/alpha/references/nonl-orphan.md").write_text("no newline", encoding="utf-8")
        exec_file = plugin / "skills/alpha/scripts/exec-orphan.sh"
        exec_file.write_text("#!/bin/sh\necho hi\n", encoding="utf-8")
        exec_file.chmod(0o755)
        self.assertEqual(git_cmd(repo, "add", "-A").returncode, 0)
        self.assertEqual(git_cmd(repo, "commit", "-qm", "orphans").returncode, 0)

        srun = self.tmp / "src-run"
        sscript = plugin / "skills/bmode/bin/launch.sh"
        self.assertEqual(run_audit(sscript, "plan", "alpha", "--approve", "--out", str(srun)).returncode, 0)
        self.assertEqual(run_audit(sscript, "report", str(srun)).returncode, 0)
        (srun / "tests-before.log").write_text(BEFORE_OK_LOG, encoding="utf-8")
        patches = sorted((srun / "patches").glob("*.patch"))
        self.assertGreaterEqual(len(patches), 4)
        for patch in patches:
            chk = git_cmd(repo, "apply", "--check", str(patch))
            self.assertEqual(chk.returncode, 0, f"{patch.name}: {chk.stderr}")

        # 3. Apply + settle succeed when tests still pass -> removed label, uncommitted.
        self.assertEqual(run_audit(sscript, "apply", str(srun)).returncode, 0)
        self.assertFalse((plugin / "skills/alpha/references/orphan.md").exists())
        self.assertEqual(run_audit(sscript, "settle", str(srun)).returncode, 0)
        apply_data = json.loads((srun / "apply.json").read_text(encoding="utf-8"))
        self.assertFalse(apply_data["reverted"])
        self.assertIn("removed", (srun / "report.md").read_text(encoding="utf-8"))
        # Commit check: still only 2 commits.
        self.assertEqual(len(git_cmd(repo, "log", "--oneline").stdout.splitlines()), 2)

        # 4. Revert when a module that passed before now fails.
        repo2, plugin2 = build_synthetic_plugin(self.tmp / "src-rev", source_mode=True)
        (repo2 / "tests/test_sample.py").write_text(
            "from pathlib import Path\n"
            "import unittest\n"
            "class SampleTest(unittest.TestCase):\n"
            "    def test_needs_orphan(self):\n"
            "        self.assertTrue((Path(__file__).resolve().parents[1] / 'plugins/byte-stack/skills/alpha/references/orphan.md').is_file())\n",
            encoding="utf-8",
        )
        self.assertEqual(git_cmd(repo2, "add", "-A").returncode, 0)
        self.assertEqual(git_cmd(repo2, "commit", "-qm", "require orphan").returncode, 0)

        rrun = self.tmp / "src-rev-run"
        rscript = plugin2 / "skills/bmode/bin/launch.sh"
        self.assertEqual(run_audit(rscript, "plan", "alpha", "--approve", "--out", str(rrun)).returncode, 0)
        self.assertEqual(run_audit(rscript, "report", str(rrun)).returncode, 0)
        (rrun / "tests-before.log").write_text(BEFORE_OK_LOG, encoding="utf-8")
        self.assertEqual(run_audit(rscript, "apply", str(rrun)).returncode, 0)
        self.assertEqual(run_audit(rscript, "settle", str(rrun)).returncode, 0)
        self.assertTrue((plugin2 / "skills/alpha/references/orphan.md").is_file())
        rdata = json.loads((rrun / "apply.json").read_text(encoding="utf-8"))
        self.assertTrue(rdata["reverted"])
        self.assertIn("test_sample", rdata["newly_failed"])
        rreport = (rrun / "report.md").read_text(encoding="utf-8")
        self.assertIn("reverted", rreport)
        self.assertIn("keep", rreport)

    def test_test_findings_are_report_only_and_never_applied(self):
        repo, plugin = build_synthetic_plugin(self.tmp / "tfind", source_mode=True)
        run_dir = self.tmp / "tfind-run"
        script = plugin / "skills/bmode/bin/launch.sh"
        self.assertEqual(run_audit(script, "plan", "alpha", "--approve", "--out", str(run_dir)).returncode, 0)
        (run_dir / "tests-before.log").write_text(
            complete_log("FAIL: test_broken (test_sample.SampleTest)\nRan 1 test in 0.001s\nFAILED (failures=1)\n"),
            encoding="utf-8",
        )
        self.assertEqual(run_audit(script, "report", str(run_dir)).returncode, 0)
        report_md = (run_dir / "report.md").read_text(encoding="utf-8")
        findings_data = json.loads((run_dir / "findings.json").read_text(encoding="utf-8"))
        test_items = [f for f in findings_data["findings"] if f["evidence"] == "test"]
        self.assertEqual(len(test_items), 1)
        self.assertEqual(test_items[0]["id"], "T-01")
        approval = section_text(report_md, "Approval list")
        self.assertNotIn("T-01", approval)
        self.assertIn("report-only test findings", approval)
        self.assertIn("only files under `plugins/byte-stack` are ever edited", approval)
        self.assertIn("1 report-only test", section_text(report_md, "Summary"))

        # Tampering status to upheld on a test finding still never enters apply; missing evidence fails validation.
        tampered = json.loads(json.dumps(findings_data))
        for item in tampered["findings"]:
            if item["evidence"] == "test":
                item["status"] = "upheld"
                item["kind"] = "unreferenced file"
        (run_dir / "findings.json").write_text(json.dumps(tampered), encoding="utf-8")
        self.assertEqual(run_audit(script, "apply", str(run_dir)).returncode, 0)
        apply_data = json.loads((run_dir / "apply.json").read_text(encoding="utf-8"))
        self.assertNotIn("T-01", apply_data["applied_ids"])
        self.assertTrue((repo / "tests/test_sample.py").is_file())

        missing_ev = json.loads(json.dumps(findings_data))
        del missing_ev["findings"][0]["evidence"]
        (run_dir / "apply.json").unlink()
        (run_dir / "findings.json").write_text(json.dumps(missing_ev), encoding="utf-8")
        bad = run_audit(script, "apply", str(run_dir))
        self.assertEqual(bad.returncode, 2)
        self.assertNotIn("Traceback", bad.stderr)

    def test_unupheld_and_unscoped_judgment_removals_not_actionable_while_static_stays(self):
        _repo, plugin = build_synthetic_plugin(self.tmp / "unupheld", source_mode=True)
        run_dir = self.tmp / "unupheld-run"
        script = plugin / "skills/bmode/bin/launch.sh"
        self.assertEqual(run_audit(script, "plan", "alpha", "--approve", "--out", str(run_dir)).returncode, 0)
        (run_dir / "tests-before.log").write_text(BEFORE_OK_LOG, encoding="utf-8")
        (run_dir / "findings-1.json").write_text(
            json.dumps({
                "group": 1,
                "status": "COMPLETE",
                "inline": False,
                "findings": [
                    {
                        "kind": "unused content",
                        "severity": "Low",
                        "confidence": "high",
                        "path": "skills/alpha/references/foo-bar.md",
                        "line": 1,
                        "quote": "# Foo bar",
                        "claim": "explicit file candidate",
                        "proposed": "",
                        "removal_candidate": True,
                        "removal_scope": "file",
                    },
                    {
                        "kind": "unused content",
                        "severity": "Low",
                        "confidence": "high",
                        "path": "skills/alpha/references/noext.md",
                        "line": 1,
                        "quote": "# Noext",
                        "claim": "missing scope at line 1",
                        "proposed": "",
                        "removal_candidate": True,
                    },
                ],
            }),
            encoding="utf-8",
        )
        # Refuter did not run: neither judgment finding is actionable, static orphan still is.
        self.assertEqual(run_audit(script, "report", str(run_dir)).returncode, 0)
        draft = json.loads((run_dir / "findings.json").read_text(encoding="utf-8"))
        by_claim = {f["problem"]: f for f in draft["findings"] if f["evidence"] == "judgment"}
        self.assertEqual(by_claim["explicit file candidate"]["patch"], "")
        self.assertEqual(by_claim["missing scope at line 1"]["patch"], "")
        draft_rep = (run_dir / "report.md").read_text(encoding="utf-8")
        draft_approval = section_text(draft_rep, "Approval list")
        self.assertIn("skills/alpha/references/orphan.md", draft_approval)
        self.assertNotIn("foo-bar.md", draft_approval)
        self.assertNotIn("noext.md", draft_approval)
        self.assertIn("1 judgment finding(s) left out because the refuter did not run.", draft_approval)

        # Even when upheld, line 1 without removal_scope='file' is not a whole-file removal.
        j_ids = [f["id"] for f in draft["findings"] if f["evidence"] == "judgment"]
        (run_dir / "refute.json").write_text(
            json.dumps({
                "status": "COMPLETE",
                "inline": False,
                "verdicts": [
                    {"id": fid, "verdict": "upheld", "where": "skills/alpha/SKILL.md:1", "evidence": "ok"}
                    for fid in j_ids
                ],
            }),
            encoding="utf-8",
        )
        self.assertEqual(run_audit(script, "report", str(run_dir)).returncode, 0)
        upheld = json.loads((run_dir / "findings.json").read_text(encoding="utf-8"))
        upheld_by_claim = {f["problem"]: f for f in upheld["findings"] if f["evidence"] == "judgment"}
        self.assertTrue(upheld_by_claim["explicit file candidate"]["patch"].startswith("patches/"))
        self.assertEqual(upheld_by_claim["missing scope at line 1"]["patch"], "")
        upheld_approval = section_text((run_dir / "report.md").read_text(encoding="utf-8"), "Approval list")
        self.assertIn("foo-bar.md", upheld_approval)
        self.assertNotIn("noext.md", upheld_approval)

        self.assertEqual(run_audit(script, "apply", str(run_dir)).returncode, 0)
        self.assertFalse((plugin / "skills/alpha/references/foo-bar.md").exists())
        self.assertTrue((plugin / "skills/alpha/references/noext.md").is_file())

    def test_report_rejects_paid_and_approve_flags_and_plan_omits_playbooks_key(self):
        run_dir = self.tmp / "rep-flags"
        self.assertEqual(run_audit(LAUNCH, "plan", "docs-review", "--out", str(run_dir)).returncode, 0)
        plan = json.loads((run_dir / "plan.json").read_text(encoding="utf-8"))
        self.assertNotIn("playbooks", plan["eval_coverage"])
        for flag in ("--paid", "--approve"):
            with self.subTest(flag=flag):
                res = run_audit(LAUNCH, "report", flag, str(run_dir))
                self.assertEqual(res.returncode, 2)
                self.assertNotIn(flag, res.stderr)

    def test_playbook_tuning_fires_matches_eval_cases(self):
        derived: dict[str, list[str]] = {}
        for case_path in sorted((ROOT / "evals/cases").glob("*.json")):
            data = json.loads(case_path.read_text(encoding="utf-8"))
            if data.get("kind") != "fires" or data.get("held_out") is not False:
                continue
            for pb in data.get("playbooks", []):
                stem = pb[:-3] if pb.endswith(".md") else pb
                derived.setdefault(stem, []).append(data["id"])
        expected = {pb: tuple(sorted(cids)) for pb, cids in derived.items()}
        reported = {}
        for playbook in sorted((PLUGIN / "skills/bmode/playbooks").glob("*.md")):
            out = self.tmp / playbook.stem
            self.assertEqual(run_audit(LAUNCH, "plan", "bmode", playbook.stem, "--paid", "--out", str(out)).returncode, 0)
            self.assertEqual(run_audit(LAUNCH, "report", str(out)).returncode, 0)
            cases = set(re.findall(r"\bpr\d+-fires\b", (out / "report.md").read_text(encoding="utf-8")))
            if cases:
                reported[playbook.stem] = tuple(sorted(cases))
        self.assertEqual(reported, expected)

        # The note of a whole-router audit names those playbooks too, so it can't go stale.
        self.assertEqual(run_audit(LAUNCH, "plan", "bmode", "--out", str(self.tmp / "router")).returncode, 0)
        coverage = json.loads((self.tmp / "router/plan.json").read_text(encoding="utf-8"))["eval_coverage"]
        self.assertEqual(set(re.findall(r"([\w-]+)\.md", coverage["note"])), set(expected))
        self.assertEqual(set(coverage["cases"]), {case for cases in expected.values() for case in cases})


if __name__ == "__main__":
    unittest.main()
