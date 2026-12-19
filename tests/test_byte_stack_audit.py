"""Tests for the byte-stack audit skill, its agents, and scripts/audit.py."""
from __future__ import annotations

import ast
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "plugins/byte-stack"
SKILL = PLUGIN / "skills/audit"
AUDIT_SCRIPT = SKILL / "scripts/audit.py"
AGENTS_DIR = PLUGIN / "agents"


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


def run_audit(script: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(script), *args],
        capture_output=True,
        text=True,
        check=False,
    )


def git_cmd(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR"):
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
    (plugin / "skills/audit/scripts").mkdir(parents=True)
    (plugin / "skills/audit/references").mkdir(parents=True)
    (plugin / "skills/audit/SKILL.md").write_text(
        "---\nname: audit\ndescription: Audit helper.\ndisable-model-invocation: true\n---\n"
        "Only the user starts this. Uses `scripts/audit.py`, `references/reviewer.md`, `references/refuter.md`.\n",
        encoding="utf-8",
    )
    (plugin / "skills/audit/agents").mkdir(parents=True)
    (plugin / "skills/audit/agents/openai.yaml").write_text(
        "policy:\n  allow_implicit_invocation: false\n",
        encoding="utf-8",
    )
    shutil.copy2(AUDIT_SCRIPT, plugin / "skills/audit/scripts/audit.py")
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
        (repo / ".github/workflows").mkdir(parents=True)
        (repo / ".github/workflows/byte-stack-release.yml").write_text(
            "          test_sample\n",
            encoding="utf-8",
        )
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
        for token in ("<skill>", "--full", "--paid", "--approve", "--help"):
            self.assertIn(token, hint)

        desc = meta.get("description", "")
        self.assertIn("/audit", desc)
        self.assertRegex(desc, r"\bNot for\b")
        self.assertIn("sharpen", desc)
        self.assertIn("docs-review", desc)
        self.assertIn("/bmode eval", desc)
        self.assertIn("Only the user starts", body)
        self.assertIn("playbooks/eval.md", body)
        self.assertIn("references/plugin-evals.md", body)
        self.assertIn("audit.py", body)
        self.assertIn("settle", body)
        self.assertIn("findings with no proposed change", body)
        self.assertIn("section removal candidates", body)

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

    def test_audit_py_parses_as_python_39(self):
        source = AUDIT_SCRIPT.read_text(encoding="utf-8")
        ast.parse(source, filename=str(AUDIT_SCRIPT), feature_version=(3, 9))
        self.assertNotRegex(source, r"(^|[^.a-z_-])evals/")

    def test_help_text_exact_and_wins_over_other_args(self):
        res = run_audit(AUDIT_SCRIPT, "--help")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(res.stderr, "")
        help_text = res.stdout
        for needle in ("Usage:", "<skill>", "--full", "--paid", "--approve", "--help", "-h"):
            self.assertIn(needle, help_text)
        self.assertNotIn("Audit:", help_text)
        self.assertNotIn("## Summary", help_text)

        for argv in (("-h",), ("--full", "../bad", "--help"), ("plan", "alpha", "beta", "-h")):
            with self.subTest(argv=argv):
                other = run_audit(AUDIT_SCRIPT, *argv)
                self.assertEqual(other.returncode, 0)
                self.assertEqual(other.stdout, help_text)
                self.assertEqual(other.stderr, "")


class AuditInvocationAndStaticTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir="/var/tmp" if Path("/var/tmp").is_dir() else None)
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)

    def test_standalone_install_refuses_cleanly(self):
        standalone = self.tmp / "standalone/skills/audit/scripts/audit.py"
        standalone.parent.mkdir(parents=True)
        shutil.copy2(AUDIT_SCRIPT, standalone)
        res = run_audit(standalone, "plan", "alpha", "--out", str(self.tmp / "run"))
        self.assertEqual(res.returncode, 2)
        self.assertEqual(res.stderr.strip(), "audit needs the byte-stack plugin around it")

    def test_invocation_errors_and_hostile_names_never_echo_input(self):
        out = str(self.tmp / "run")

        empty = run_audit(AUDIT_SCRIPT)
        self.assertEqual(empty.returncode, 2)
        self.assertIn("audit", empty.stderr)

        no_target = run_audit(AUDIT_SCRIPT, "plan", "--out", out)
        self.assertEqual(no_target.returncode, 2)
        self.assertIn("sharpen", no_target.stderr)

        full_with_name = run_audit(AUDIT_SCRIPT, "plan", "--full", "sharpen", "--out", out)
        self.assertEqual(full_with_name.returncode, 2)
        self.assertIn("--full takes no skill name", full_with_name.stderr)

        two_names = run_audit(AUDIT_SCRIPT, "plan", "sharpen", "init", "--out", out)
        self.assertEqual(two_names.returncode, 2)

        playbook = run_audit(AUDIT_SCRIPT, "plan", "feature", "--out", out)
        self.assertEqual(playbook.returncode, 2)
        self.assertIn("unknown skill", playbook.stderr)
        self.assertIn("bmode", playbook.stderr)

        typo = run_audit(AUDIT_SCRIPT, "plan", "sharpn", "--out", out)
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
                res = run_audit(AUDIT_SCRIPT, "plan", bad, "--out", out)
                self.assertEqual(res.returncode, 2)
                if bad:
                    self.assertNotIn(bad, res.stderr)
                    self.assertNotIn(repr(bad), res.stderr)

        bad_flag = run_audit(AUDIT_SCRIPT, "plan", "--evil-flag", "--out", out)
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
                res = run_audit(AUDIT_SCRIPT, "plan", *flags, "--out", str(run_dir))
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
        res = run_audit(plugin / "skills/audit/scripts/audit.py", "plan", "--full", "--out", str(run_dir))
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
        self.assertTrue(any("1024" in p for p in size_probs))
        self.assertTrue(any("500" in p for p in size_probs))
        self.assertTrue(any("111 lines" in p or "no contents list" in p for p in size_probs))

    def test_real_plugin_plan_full_is_deterministic_balanced_and_relative(self):
        d1 = self.tmp / "full-1"
        d2 = self.tmp / "full-2"
        self.assertEqual(run_audit(AUDIT_SCRIPT, "plan", "--full", "--out", str(d1)).returncode, 0)
        self.assertEqual(run_audit(AUDIT_SCRIPT, "plan", "--full", "--out", str(d2)).returncode, 0)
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
        res = run_audit(AUDIT_SCRIPT, "plan", "docs-review", "--out", str(inside))
        self.assertEqual(res.returncode, 2)
        self.assertIn("outside any Git checkout", res.stderr)

        link = self.tmp / "link-out"
        link.symlink_to(repo)
        res_link = run_audit(AUDIT_SCRIPT, "plan", "docs-review", "--out", str(link))
        self.assertEqual(res_link.returncode, 2)


class AuditReportAndApplyTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir="/var/tmp" if Path("/var/tmp").is_dir() else None)
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)

    def test_report_validation_quotes_dedup_refuter_and_summary_cap(self):
        run_dir = self.tmp / "rep"
        self.assertEqual(run_audit(AUDIT_SCRIPT, "plan", "docs-review", "--out", str(run_dir)).returncode, 0)

        # 1. Missing findings file marks group not run.
        self.assertEqual(run_audit(AUDIT_SCRIPT, "report", str(run_dir)).returncode, 0)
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
        self.assertEqual(run_audit(AUDIT_SCRIPT, "report", str(run_dir)).returncode, 0)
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
                        "line": 14,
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
                        "line": 14,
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
                        "line": 15,
                        "quote": "Honor `--no-post` and omit empty reports from the tracker.",
                        "claim": "Will be refuted.",
                        "proposed": "Remove --no-post sentence.",
                        "removal_candidate": False,
                    },
                ],
            }),
            encoding="utf-8",
        )
        self.assertEqual(run_audit(AUDIT_SCRIPT, "report", str(run_dir)).returncode, 0)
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
                    {"id": "J-01", "verdict": "upheld", "where": "skills/docs-review/SKILL.md:14", "evidence": "No brief path named."},
                    {"id": "J-03", "verdict": "refuted", "where": "skills/docs-review/SKILL.md:15", "evidence": "Matches argument-hint."},
                ],
            }),
            encoding="utf-8",
        )
        self.assertEqual(run_audit(AUDIT_SCRIPT, "report", str(run_dir)).returncode, 0)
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
        self.assertEqual(run_audit(AUDIT_SCRIPT, "plan", "bmode", "--paid", "--out", str(run_dir)).returncode, 0)
        self.assertEqual(run_audit(AUDIT_SCRIPT, "report", str(run_dir)).returncode, 0)
        report_md = (run_dir / "report.md").read_text(encoding="utf-8")
        self.assertIn("pr35-fires", report_md)
        self.assertIn("3 attempts", report_md)
        self.assertIn("selected by bmode's eval playbook", report_md)
        self.assertIn("$1.00 cap", report_md)
        self.assertIn("$24.00", report_md)
        self.assertIn("python3 -m evals.run ab --held-out --model <model-id> --attempts 3 --max-budget-usd 1 --change <patch>", report_md)

    def test_wrong_line_quote_rejected_and_duplicate_quote_matches_claimed_line(self):
        run_dir = self.tmp / "quote-line"
        self.assertEqual(run_audit(AUDIT_SCRIPT, "plan", "docs-review", "--out", str(run_dir)).returncode, 0)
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
        self.assertEqual(run_audit(AUDIT_SCRIPT, "report", str(run_dir)).returncode, 0)
        data = json.loads((run_dir / "findings.json").read_text(encoding="utf-8"))
        by_claim = {f["problem"]: f for f in data["findings"] if f["evidence"] == "judgment"}
        self.assertEqual(by_claim["wrong line"]["status"], "unverified")
        self.assertEqual(by_claim["second occurrence"]["status"], "not run")
        self.assertEqual(by_claim["second occurrence"]["line"], last_line)

    def test_verify_runs_before_dedup_and_assigns_ids_after(self):
        run_dir = self.tmp / "verify-before-dedup"
        self.assertEqual(run_audit(AUDIT_SCRIPT, "plan", "docs-review", "--out", str(run_dir)).returncode, 0)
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
                        "line": 14,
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
                        "line": 14,
                        "quote": "Give an independent refuter the quotes and locations",
                        "claim": "good low",
                        "proposed": "p2",
                        "removal_candidate": False,
                    },
                ],
            }),
            encoding="utf-8",
        )
        self.assertEqual(run_audit(AUDIT_SCRIPT, "report", str(run_dir)).returncode, 0)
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
        script = plugin / "skills/audit/scripts/audit.py"
        self.assertEqual(run_audit(script, "plan", "alpha", "--approve", "--out", str(run_dir)).returncode, 0)
        (run_dir / "tests-before.log").write_text("", encoding="utf-8")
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
        data = json.loads((run_dir / "findings.json").read_text(encoding="utf-8"))
        judgments = {f["problem"]: f for f in data["findings"] if f["evidence"] == "judgment"}
        self.assertTrue(judgments["unused whole file"]["patch"].startswith("patches/"))
        self.assertEqual(judgments["unused whole file"]["removal_label"], "candidate")
        self.assertTrue(judgments["also flagged as unreferenced file"]["patch"].startswith("patches/"))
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
            ("unslop", True, ("pr35-fires", "pr85-fires", "pr95-fires"), "$18.00"),
            ("architect", True, ("pr35-fires", "pr95-fires"), "$12.00"),
            ("principle-type-system-discipline", False, (), ""),
        )
        for skill_name, reachable, expected_cases, expected_cost in cases:
            with self.subTest(skill=skill_name):
                run_dir = self.tmp / f"cov-{skill_name}"
                self.assertEqual(run_audit(AUDIT_SCRIPT, "plan", skill_name, "--paid", "--out", str(run_dir)).returncode, 0)
                self.assertEqual(run_audit(AUDIT_SCRIPT, "report", str(run_dir)).returncode, 0)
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
        self.assertEqual(run_audit(AUDIT_SCRIPT, "plan", "docs-review", "--out", str(run_dir)).returncode, 0)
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
                        "line": 14,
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
                        "line": 15,
                        "quote": "Honor `--no-post` and omit empty reports from the tracker.",
                        "claim": "c2",
                        "proposed": "p2",
                        "removal_candidate": False,
                    },
                ],
            }),
            encoding="utf-8",
        )
        self.assertEqual(run_audit(AUDIT_SCRIPT, "report", str(run_dir)).returncode, 0)
        bad_payloads = {
            "missing": [
                {"id": "J-01", "verdict": "upheld", "where": "skills/docs-review/SKILL.md:14", "evidence": "ok"},
            ],
            "extra": [
                {"id": "J-01", "verdict": "upheld", "where": "skills/docs-review/SKILL.md:14", "evidence": "ok"},
                {"id": "J-02", "verdict": "upheld", "where": "skills/docs-review/SKILL.md:15", "evidence": "ok"},
                {"id": "J-99", "verdict": "refuted", "where": "skills/docs-review/SKILL.md:1", "evidence": "extra"},
            ],
            "duplicate": [
                {"id": "J-01", "verdict": "upheld", "where": "skills/docs-review/SKILL.md:14", "evidence": "ok"},
                {"id": "J-01", "verdict": "refuted", "where": "skills/docs-review/SKILL.md:14", "evidence": "dup"},
                {"id": "J-02", "verdict": "upheld", "where": "skills/docs-review/SKILL.md:15", "evidence": "ok"},
            ],
        }
        for label, verdicts in bad_payloads.items():
            with self.subTest(case=label):
                (run_dir / "refute.json").write_text(
                    json.dumps({"status": "COMPLETE", "inline": False, "verdicts": verdicts}),
                    encoding="utf-8",
                )
                self.assertEqual(run_audit(AUDIT_SCRIPT, "report", str(run_dir)).returncode, 0)
                data = json.loads((run_dir / "findings.json").read_text(encoding="utf-8"))
                report_md = (run_dir / "report.md").read_text(encoding="utf-8")
                self.assertEqual(data["refuter_status"], "invalid")
                self.assertIn("Refuter: invalid", report_md)
                self.assertNotIn("Refuter: COMPLETE", report_md)
                judgments = [f for f in data["findings"] if f["evidence"] == "judgment"]
                self.assertTrue(all(f["status"] == "not run" for f in judgments))

    def test_dangling_refs_skip_external_repo_scripts_and_check_paragraph_optional(self):
        _repo, plugin = build_synthetic_plugin(self.tmp / "extref", source_mode=False)
        (plugin / "skills/extskill").mkdir(parents=True)
        (plugin / "skills/extskill/SKILL.md").write_text(
            "---\nname: extskill\ndescription: External ref fixture.\n---\n"
            "- The local path of the home repo (`Bytefloww1013/home-repo`), when present, for optional helper scripts (`scripts/next_issues.py`, `scripts/names-check.ts`, `scripts/public_scan.py`).\n\n"
            "If the home repo (`Bytefloww1013/home-repo`) has `scripts/next_issues.py`, run it with `--help` first.\n\n"
            "This check is optional.\n"
            "Read `references/multi-line-opt.md` when needed.\n\n"
            "Optional `references/sent-opt.md`.\n"
            "Required `references/sent-req.md`.\n\n"
            "The home repo uses shared standards. Run `scripts/local-missing.py`.\n",
            encoding="utf-8",
        )
        run_dir = self.tmp / "extref-run"
        self.assertEqual(run_audit(plugin / "skills/audit/scripts/audit.py", "plan", "extskill", "--out", str(run_dir)).returncode, 0)
        static = json.loads((run_dir / "static.json").read_text(encoding="utf-8"))
        dangling = [(f["severity"], f["problem"]) for f in static["findings"] if f["kind"] == "dangling reference"]
        self.assertFalse(any("next_issues.py" in p or "names-check.ts" in p or "public_scan.py" in p for _, p in dangling))
        self.assertTrue(any(sev == "Info" and "multi-line-opt.md" in p for sev, p in dangling))
        self.assertTrue(any(sev == "Info" and "sent-opt.md" in p for sev, p in dangling))
        self.assertTrue(any(sev == "Low" and "sent-req.md" in p for sev, p in dangling))
        self.assertTrue(any(sev == "Low" and "local-missing.py" in p for sev, p in dangling))

    def test_scope_lists_files_and_approval_counts_match_summary(self):
        run_dir = self.tmp / "scope-counts"
        self.assertEqual(run_audit(AUDIT_SCRIPT, "plan", "docs-review", "--out", str(run_dir)).returncode, 0)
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
                        "line": 14,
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
                        "line": 15,
                        "quote": "Honor `--no-post` and omit empty reports from the tracker.",
                        "claim": "no proposal item",
                        "proposed": "",
                        "removal_candidate": False,
                    },
                ],
            }),
            encoding="utf-8",
        )
        self.assertEqual(run_audit(AUDIT_SCRIPT, "report", str(run_dir)).returncode, 0)
        report_md = (run_dir / "report.md").read_text(encoding="utf-8")
        scope = section_text(report_md, "Scope")
        self.assertIn("skills/docs-review/SKILL.md", scope)
        approval = section_text(report_md, "Approval list")
        self.assertIn("Refuted, unverified, and findings with no proposed change", approval)
        self.assertIn("J-01", approval)
        self.assertNotIn("J-02", approval)
        summary = section_text(report_md, "Summary")
        self.assertIn("1 actionable", summary)
        self.assertIn("2 with no proposed change", summary)

    def test_apply_preconditions_idempotency_and_settle_noop(self):
        repo, plugin = build_synthetic_plugin(self.tmp / "precond", source_mode=True)
        run_dir = self.tmp / "precond-run"
        script = plugin / "skills/audit/scripts/audit.py"
        self.assertEqual(run_audit(script, "plan", "alpha", "--approve", "--out", str(run_dir)).returncode, 0)
        self.assertEqual(run_audit(script, "report", str(run_dir)).returncode, 0)

        # Missing tests-before.log refuses apply without touching checkout.
        missing_log = run_audit(script, "apply", str(run_dir))
        self.assertEqual(missing_log.returncode, 2)
        self.assertIn("tests-before.log", missing_log.stderr)
        self.assertTrue((plugin / "skills/alpha/references/orphan.md").is_file())

        # Dirty tracked file under plugins/byte-stack refuses apply.
        (run_dir / "tests-before.log").write_text("", encoding="utf-8")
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
        script = plugin / "skills/audit/scripts/audit.py"
        self.assertEqual(run_audit(script, "plan", "alpha", "--approve", "--out", str(run_dir)).returncode, 0)
        self.assertEqual(run_audit(script, "report", str(run_dir)).returncode, 0)
        (run_dir / "tests-before.log").write_text("", encoding="utf-8")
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
        script = plugin / "skills/audit/scripts/audit.py"
        self.assertEqual(run_audit(script, "plan", "alpha", "--approve", "--out", str(run_dir)).returncode, 0)
        self.assertEqual(run_audit(script, "report", str(run_dir)).returncode, 0)
        (run_dir / "tests-before.log").write_text("", encoding="utf-8")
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

    def test_apply_rejects_patch_path_traversal_and_symlinks(self):
        repo, plugin = build_synthetic_plugin(self.tmp / "trav", source_mode=True)
        run_dir = self.tmp / "trav-run"
        script = plugin / "skills/audit/scripts/audit.py"
        self.assertEqual(run_audit(script, "plan", "alpha", "--approve", "--out", str(run_dir)).returncode, 0)
        self.assertEqual(run_audit(script, "report", str(run_dir)).returncode, 0)
        (run_dir / "tests-before.log").write_text("", encoding="utf-8")

        real_patch = next((run_dir / "patches").glob("*.patch"))
        evil_patch = self.tmp / "evil.patch"
        evil_patch.write_text(real_patch.read_text(encoding="utf-8"), encoding="utf-8")
        link_patch = run_dir / "patches/symlink.patch"
        link_patch.symlink_to(evil_patch)

        orig_findings = (run_dir / "findings.json").read_text(encoding="utf-8")
        for bad_patch in ("../evil.patch", str(evil_patch), "patches/../evil.patch", "patches/sub/x.patch", "patches/symlink.patch"):
            with self.subTest(patch=bad_patch):
                data = json.loads(orig_findings)
                for item in data["findings"]:
                    if item.get("patch"):
                        item["patch"] = bad_patch
                (run_dir / "findings.json").write_text(json.dumps(data), encoding="utf-8")
                res = run_audit(script, "apply", str(run_dir))
                self.assertEqual(res.returncode, 2)
                self.assertNotIn(bad_patch, res.stderr)
                self.assertEqual(git_cmd(repo, "status", "--porcelain", "--", "plugins/byte-stack").stdout.strip(), "")

    def test_generated_patches_pass_git_apply_and_apply_subcommand_source_vs_installed(self):
        # 1. Installed copy refuses apply even with --approve.
        _irepo, iplugin = build_synthetic_plugin(self.tmp / "inst", source_mode=False)
        irun = self.tmp / "inst-run"
        self.assertEqual(run_audit(iplugin / "skills/audit/scripts/audit.py", "plan", "alpha", "--approve", "--out", str(irun)).returncode, 0)
        self.assertEqual(run_audit(iplugin / "skills/audit/scripts/audit.py", "report", str(irun)).returncode, 0)
        irep = (irun / "report.md").read_text(encoding="utf-8")
        self.assertIn("read-only", irep)
        iapply = run_audit(iplugin / "skills/audit/scripts/audit.py", "apply", str(irun))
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
        sscript = plugin / "skills/audit/scripts/audit.py"
        self.assertEqual(run_audit(sscript, "plan", "alpha", "--approve", "--out", str(srun)).returncode, 0)
        self.assertEqual(run_audit(sscript, "report", str(srun)).returncode, 0)
        (srun / "tests-before.log").write_text("", encoding="utf-8")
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
        rscript = plugin2 / "skills/audit/scripts/audit.py"
        self.assertEqual(run_audit(rscript, "plan", "alpha", "--approve", "--out", str(rrun)).returncode, 0)
        self.assertEqual(run_audit(rscript, "report", str(rrun)).returncode, 0)
        (rrun / "tests-before.log").write_text("", encoding="utf-8")
        self.assertEqual(run_audit(rscript, "apply", str(rrun)).returncode, 0)
        self.assertEqual(run_audit(rscript, "settle", str(rrun)).returncode, 0)
        self.assertTrue((plugin2 / "skills/alpha/references/orphan.md").is_file())
        rdata = json.loads((rrun / "apply.json").read_text(encoding="utf-8"))
        self.assertTrue(rdata["reverted"])
        self.assertIn("test_sample", rdata["newly_failed"])
        rreport = (rrun / "report.md").read_text(encoding="utf-8")
        self.assertIn("reverted", rreport)
        self.assertIn("keep", rreport)


if __name__ == "__main__":
    unittest.main()
