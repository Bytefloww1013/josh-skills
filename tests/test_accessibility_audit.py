"""Deterministic offline tests for skills/Custom/accessibility-audit/.

Run from any directory with:
    python3 tests/test_accessibility_audit.py
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import tempfile
import unittest

from test_byte_stack_routing import parse_skill_frontmatter

ROOT = Path(__file__).resolve().parents[1]
SKILL_DIR = ROOT / "skills/Custom/accessibility-audit"
SKILL_MD = SKILL_DIR / "SKILL.md"
AUDIT_SCRIPT = SKILL_DIR / "scripts/audit-a11y.sh"

CLEAN_AXE_JSON = json.dumps(
    [
        {
            "url": "https://example.com",
            "violations": [],
            "passes": [{"id": "document-title"}, {"id": "html-has-lang"}],
            "incomplete": [],
            "inapplicable": [],
        }
    ]
)

FINDINGS_AXE_JSON = json.dumps(
    [
        {
            "url": "https://example.com/form",
            "violations": [
                {
                    "id": "label",
                    "impact": "critical",
                    "help": "Form elements must have labels",
                    "description": "Ensure every form element has a label",
                    "helpUrl": "https://dequeuniversity.com/rules/axe/4.10/label",
                    "tags": ["wcag2a", "wcag412"],
                    "nodes": [{"target": ["#email-input"]}],
                }
            ],
            "passes": [{"id": "document-title"}],
            "incomplete": [{"id": "color-contrast"}],
        }
    ]
)

FINDINGS_PA11Y_JSON = json.dumps(
    [
        {
            "code": "WCAG2AA.Principle1.Guideline1_4.1_4_3.G18.Fail",
            "type": "error",
            "typeCode": 1,
            "message": "Insufficient contrast ratio on submit button.",
            "context": "<button class='muted'>Submit</button>",
            "selector": "button.muted",
            "runner": "htmlcs",
        },
        {
            "code": "WCAG2AA.Principle1.Guideline1_3.1_3_1.H48",
            "type": "warning",
            "typeCode": 2,
            "message": "Navigation links may belong in a list.",
            "context": "<nav><a>Home</a></nav>",
            "selector": "nav",
            "runner": "htmlcs",
        },
    ]
)


def _write_executable(path: Path, content: str) -> None:
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _make_isolated_bin(
    base_dir: Path,
    *,
    include_node: bool = True,
    axe_body: str | None = None,
    pa11y_body: str | None = None,
) -> Path:
    """Create a deterministic PATH directory with real core utils + stubbed audit binaries."""
    bin_dir = base_dir / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)

    required_system_tools = ["bash", "cat", "mkdir", "mktemp", "rm"]
    if include_node:
        required_system_tools.append("node")

    for tool in required_system_tools:
        resolved = shutil.which(tool)
        if resolved is None:
            raise RuntimeError(f"required test tool '{tool}' not found on PATH")
        link = bin_dir / tool
        if not link.exists():
            os.symlink(resolved, link)

    if axe_body is not None:
        _write_executable(bin_dir / "axe", "#!/usr/bin/env bash\nset -euo pipefail\n" + axe_body)
    if pa11y_body is not None:
        _write_executable(bin_dir / "pa11y", "#!/usr/bin/env bash\nset -euo pipefail\n" + pa11y_body)
    return bin_dir


def _axe_stub_saving(
    payload: str,
    *,
    exit_code: int = 0,
    args_log: Path | None = None,
    post_hook: str = "",
) -> str:
    log_line = f'printf "%s\\n" "$@" > {json.dumps(str(args_log))}\n' if args_log else ""
    write_payload = (
        '  : > "$save_path"\n'
        if payload == ""
        else "  cat <<'__AXE_PAYLOAD__' > \"$save_path\"\n" + payload + "\n__AXE_PAYLOAD__\n"
    )
    return (
        log_line
        + 'save_name=""\n'
        + 'save_dir=""\n'
        + 'while [ "$#" -gt 0 ]; do\n'
        + '  if [ "$1" = "--save" ]; then\n'
        + '    save_name="$2"\n'
        + "    shift 2\n"
        + "    continue\n"
        + "  fi\n"
        + '  if [ "$1" = "--dir" ]; then\n'
        + '    save_dir="$2"\n'
        + "    shift 2\n"
        + "    continue\n"
        + "  fi\n"
        + "  shift\n"
        + "done\n"
        + 'if [ -n "$save_name" ]; then\n'
        + '  if [ -z "$save_dir" ]; then\n'
        + '    target_dir="$PWD"\n'
        + "  else\n"
        + '    case "$save_dir" in\n'
        + '      /*) target_dir="$save_dir" ;;\n'
        + '      *) target_dir="$PWD/$save_dir" ;;\n'
        + "    esac\n"
        + "  fi\n"
        + '  mkdir -p -- "$target_dir"\n'
        + '  save_path="${target_dir%/}/$save_name"\n'
        + write_payload
        + "fi\n"
        + post_hook
        + f"exit {exit_code}\n"
    )


def _pa11y_stub_emitting(payload: str, *, exit_code: int = 0, args_log: Path | None = None) -> str:
    log_line = f'printf "%s\\n" "$@" > {json.dumps(str(args_log))}\n' if args_log else ""
    return (
        log_line
        + "cat <<'__PA11Y_PAYLOAD__'\n"
        + payload
        + "\n__PA11Y_PAYLOAD__\n"
        + f"exit {exit_code}\n"
    )


class AccessibilityAuditSkillTests(unittest.TestCase):
    def test_skill_frontmatter_is_portable_and_minimal(self):
        self.assertTrue(SKILL_MD.is_file())
        meta, body = parse_skill_frontmatter(SKILL_MD.read_text(encoding="utf-8"), str(SKILL_MD))
        self.assertEqual(set(meta.keys()), {"name", "description", "disable-model-invocation"})
        self.assertIs(meta["disable-model-invocation"], False)
        self.assertEqual(meta["name"], "accessibility-audit")
        desc = str(meta["description"])
        self.assertIn("Not for", desc)
        self.assertIn("web-design-guidelines", desc)
        self.assertIn("impeccable", desc)
        self.assertIn("review-team", desc)
        self.assertNotIn("skills/Third-Party/", desc)
        self.assertNotIn("skills/Third-Party/", body)
        self.assertNotIn("../", body)
        self.assertNotIn("frontend-ui-engineering", body)
        self.assertNotIn("accessibility-auditor", body)

    def test_script_is_executable_and_uses_process_argv(self):
        self.assertTrue(AUDIT_SCRIPT.is_file())
        self.assertTrue(os.access(AUDIT_SCRIPT, os.X_OK), "audit-a11y.sh must be executable")
        text = AUDIT_SCRIPT.read_text(encoding="utf-8")
        self.assertIn("process.argv", text)


@unittest.skipUnless(shutil.which("node"), "node is required for audit-a11y.sh tests")
class AuditA11yScriptTests(unittest.TestCase):
    def _run_script(
        self,
        bin_dir: Path,
        *args: str,
        cwd: Path | None = None,
        extra_env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess:
        env = {"PATH": str(bin_dir), "HOME": str(bin_dir.parent)}
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            ["bash", str(AUDIT_SCRIPT), *args],
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

    def test_clean_run_exits_zero_with_structured_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            axe_args = base / "axe.args"
            pa11y_args = base / "pa11y.args"
            bin_dir = _make_isolated_bin(
                base,
                axe_body=_axe_stub_saving(CLEAN_AXE_JSON, args_log=axe_args),
                pa11y_body=_pa11y_stub_emitting("[]", args_log=pa11y_args),
            )
            url = "http://127.0.0.1:3000/login?next=/dashboard"
            result = self._run_script(bin_dir, url)

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stderr, "")
            report = json.loads(result.stdout)
            self.assertEqual(report["url"], url)
            self.assertNotIn("standard", report)
            self.assertEqual(report["status"], "complete")
            self.assertEqual(
                report["engines"]["axe"]["tags"],
                ["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22aa"],
            )
            self.assertEqual(report["engines"]["axe"]["testedUrls"], ["https://example.com"])
            self.assertEqual(report["engines"]["axe"]["violationCount"], 0)
            self.assertEqual(report["engines"]["axe"]["incompleteCount"], 0)
            self.assertEqual(report["engines"]["axe"]["incompleteRules"], [])
            self.assertEqual(report["engines"]["axe"]["passCount"], 2)
            self.assertEqual(report["engines"]["pa11y"]["standard"], "WCAG2AA")
            self.assertEqual(report["engines"]["pa11y"]["issueCount"], 0)
            self.assertEqual(report["summary"]["totalFindings"], 0)
            self.assertTrue(report["summary"]["automatedChecksOnly"])
            self.assertEqual(
                report["summary"]["manualChecksPending"],
                ["keyboard", "zoom", "contrast", "screen-reader"],
            )
            axe_argv = axe_args.read_text(encoding="utf-8").splitlines()
            self.assertIn(url, axe_argv)
            self.assertIn("--dir", axe_argv)
            self.assertIn("axe.json", axe_argv)
            self.assertIn(url, pa11y_args.read_text(encoding="utf-8").splitlines())

    def test_valid_run_with_findings_and_out_dir_exits_zero(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            out_dir = base / "reports"
            bin_dir = _make_isolated_bin(
                base,
                axe_body=_axe_stub_saving(FINDINGS_AXE_JSON, exit_code=0),
                pa11y_body=_pa11y_stub_emitting(FINDINGS_PA11Y_JSON, exit_code=2),
            )
            result = self._run_script(bin_dir, "--out-dir", str(out_dir), "https://example.com/form")

            self.assertEqual(result.returncode, 0, result.stderr)
            report = json.loads(result.stdout)
            self.assertEqual(report["engines"]["axe"]["testedUrls"], ["https://example.com/form"])
            self.assertEqual(report["engines"]["axe"]["incompleteCount"], 1)
            self.assertEqual(report["engines"]["axe"]["incompleteRules"], ["color-contrast"])
            self.assertEqual(report["engines"]["pa11y"]["standard"], "WCAG2AA")
            self.assertEqual(report["summary"]["axeViolations"], 1)
            self.assertEqual(report["summary"]["pa11yIssues"], 2)
            self.assertEqual(report["summary"]["totalFindings"], 3)
            self.assertEqual(report["engines"]["pa11y"]["errorCount"], 1)
            self.assertEqual(report["engines"]["pa11y"]["warningCount"], 1)
            self.assertEqual(report["findings"]["axe"][0]["id"], "label")
            self.assertEqual(report["findings"]["axe"][0]["targets"], ["#email-input"])
            self.assertEqual(report["findings"]["pa11y"][0]["selector"], "button.muted")

            self.assertTrue((out_dir / "axe.json").is_file())
            self.assertTrue((out_dir / "pa11y-report.json").is_file())
            self.assertFalse((out_dir / "pa11y.json").exists())
            self.assertTrue((out_dir / "summary.json").is_file())
            self.assertEqual(json.loads((out_dir / "summary.json").read_text(encoding="utf-8")), report)

    def test_out_dir_variants_absolute_relative_and_leading_dash(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            work_cwd = base / "cwd"
            work_cwd.mkdir()
            bin_dir = _make_isolated_bin(
                base,
                axe_body=_axe_stub_saving(CLEAN_AXE_JSON),
                pa11y_body=_pa11y_stub_emitting("[]"),
            )
            cases = (
                ("absolute", str((base / "abs-out").resolve()), base / "abs-out"),
                ("relative", "./rel-out", work_cwd / "rel-out"),
                ("leading dash", "-dash-out", work_cwd / "-dash-out"),
            )
            for label, arg_val, expected_dir in cases:
                with self.subTest(case=label):
                    result = self._run_script(bin_dir, "--out-dir", arg_val, "https://example.com", cwd=work_cwd)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stderr, "")
                    self.assertTrue((expected_dir / "axe.json").is_file())
                    self.assertTrue((expected_dir / "pa11y-report.json").is_file())
                    self.assertTrue((expected_dir / "summary.json").is_file())

    def test_summary_strips_url_credentials_while_engines_receive_original(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            out_dir = base / "reports"
            axe_args = base / "axe.args"
            pa11y_args = base / "pa11y.args"
            url_with_creds = "https://audituser:SECRETPW@example.com/private?tab=1"
            axe_payload = json.dumps(
                [
                    {
                        "url": "https://audituser:SECRETPW@example.com/login",
                        "violations": [],
                        "passes": [],
                        "incomplete": [{"id": "color-contrast"}],
                    }
                ]
            )
            bin_dir = _make_isolated_bin(
                base,
                axe_body=_axe_stub_saving(axe_payload, args_log=axe_args),
                pa11y_body=_pa11y_stub_emitting("[]", args_log=pa11y_args),
            )
            result = self._run_script(bin_dir, "--out-dir", str(out_dir), url_with_creds)

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertNotIn("SECRETPW", result.stdout)
            self.assertNotIn("audituser", result.stdout)
            summary_text = (out_dir / "summary.json").read_text(encoding="utf-8")
            self.assertNotIn("SECRETPW", summary_text)
            self.assertNotIn("audituser", summary_text)

            report = json.loads(result.stdout)
            self.assertEqual(report["url"], "https://example.com/private?tab=1")
            self.assertEqual(report["engines"]["axe"]["testedUrls"], ["https://example.com/login"])
            self.assertEqual(report["engines"]["axe"]["incompleteRules"], ["color-contrast"])
            self.assertIn(url_with_creds, axe_args.read_text(encoding="utf-8").splitlines())
            self.assertIn(url_with_creds, pa11y_args.read_text(encoding="utf-8").splitlines())

    def test_axe_non_http_url_exits_one_with_empty_stdout(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            error_page_payload = json.dumps(
                [
                    {
                        "url": "chrome-error://chromewebdata/",
                        "violations": [],
                        "passes": [],
                        "incomplete": [],
                    }
                ]
            )
            bin_dir = _make_isolated_bin(
                base,
                axe_body=_axe_stub_saving(error_page_payload),
                pa11y_body=_pa11y_stub_emitting("[]"),
            )
            result = self._run_script(bin_dir, "https://example.com")

            self.assertEqual(result.returncode, 1)
            self.assertEqual(result.stdout, "")
            self.assertEqual(result.stderr, "error: axe did not load an http or https page\n")

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            no_url_payload = json.dumps([{"violations": [], "passes": [], "incomplete": []}])
            bin_dir = _make_isolated_bin(
                base,
                axe_body=_axe_stub_saving(no_url_payload),
                pa11y_body=_pa11y_stub_emitting("[]"),
            )
            result = self._run_script(bin_dir, "https://example.com")

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stderr, "")
            self.assertEqual(json.loads(result.stdout)["engines"]["axe"]["testedUrls"], [])

    def test_unparseable_axe_url_is_dropped_without_leaking_credentials(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            axe_payload = json.dumps(
                [
                    {
                        "url": "http://user:SECRETPW@bad host/",
                        "violations": [],
                        "passes": [],
                        "incomplete": [],
                    }
                ]
            )
            bin_dir = _make_isolated_bin(
                base,
                axe_body=_axe_stub_saving(axe_payload),
                pa11y_body=_pa11y_stub_emitting("[]"),
            )
            result = self._run_script(bin_dir, "https://example.com")

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stderr, "")
            self.assertNotIn("SECRETPW", result.stdout)
            self.assertNotIn("user:", result.stdout)
            report = json.loads(result.stdout)
            self.assertEqual(report["engines"]["axe"]["testedUrls"], [])

    def test_hostile_out_dir_path_with_quotes_and_subshell_does_not_execute(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            marker = base / "should-not-exist"
            hostile_dir = base / f"out 'q' \"dq\" $(touch {marker})"
            bin_dir = _make_isolated_bin(
                base,
                axe_body=_axe_stub_saving(CLEAN_AXE_JSON),
                pa11y_body=_pa11y_stub_emitting("[]"),
            )
            result = self._run_script(bin_dir, "--out-dir", str(hostile_dir), "https://example.com")

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertFalse(marker.exists(), "shell metacharacters in --out-dir must never execute")
            self.assertTrue((hostile_dir / "summary.json").is_file())

    def test_missing_axe_output_exits_nonzero(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            bin_dir = _make_isolated_bin(
                base,
                axe_body="exit 0\n",
                pa11y_body=_pa11y_stub_emitting("[]"),
            )
            result = self._run_script(bin_dir, "https://example.com")

            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(result.stdout, "")
            self.assertIn("axe did not write an output report", result.stderr)

    def test_empty_engine_outputs_exit_nonzero(self):
        cases = (
            ("empty axe", _axe_stub_saving(""), _pa11y_stub_emitting("[]"), "axe wrote empty output"),
            ("empty pa11y", _axe_stub_saving(CLEAN_AXE_JSON), "exit 0\n", "pa11y wrote empty output"),
        )
        for label, axe_body, pa11y_body, expected_err in cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmp:
                bin_dir = _make_isolated_bin(Path(tmp), axe_body=axe_body, pa11y_body=pa11y_body)
                result = self._run_script(bin_dir, "https://example.com")
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, "")
                self.assertIn(expected_err, result.stderr)

    def test_malformed_json_exits_nonzero_without_echoing_payload(self):
        secret_sentinel = "SENSITIVE_RAW_PAYLOAD_TOKEN"
        cases = (
            ("malformed axe", _axe_stub_saving("{not-json " + secret_sentinel), _pa11y_stub_emitting("[]"), "axe wrote malformed JSON"),
            ("malformed pa11y", _axe_stub_saving(CLEAN_AXE_JSON), _pa11y_stub_emitting("[broken " + secret_sentinel), "pa11y wrote malformed JSON"),
        )
        for label, axe_body, pa11y_body, expected_err in cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmp:
                bin_dir = _make_isolated_bin(Path(tmp), axe_body=axe_body, pa11y_body=pa11y_body)
                result = self._run_script(bin_dir, "https://example.com")
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, "")
                self.assertIn(expected_err, result.stderr)
                self.assertNotIn(secret_sentinel, result.stderr)

    def test_invalid_report_schema_exits_nonzero(self):
        cases = (
            ("axe empty array", _axe_stub_saving("[]"), _pa11y_stub_emitting("[]"), "axe report array is empty"),
            ("axe missing violations", _axe_stub_saving("[{}]"), _pa11y_stub_emitting("[]"), "missing a violations array"),
            ("pa11y non-array", _axe_stub_saving(CLEAN_AXE_JSON), _pa11y_stub_emitting("{}"), "pa11y report must be a JSON array"),
            ("pa11y invalid entry", _axe_stub_saving(CLEAN_AXE_JSON), _pa11y_stub_emitting("[{}]"), "invalid issue entry"),
            ("pa11y exit 2 empty", _axe_stub_saving(CLEAN_AXE_JSON), _pa11y_stub_emitting("[]", exit_code=2), "exited with status 2 but reported no issues"),
        )
        for label, axe_body, pa11y_body, expected_err in cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmp:
                bin_dir = _make_isolated_bin(Path(tmp), axe_body=axe_body, pa11y_body=pa11y_body)
                result = self._run_script(bin_dir, "https://example.com")
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, "")
                self.assertIn(expected_err, result.stderr)

    def test_partial_engine_failure_exits_nonzero(self):
        cases = (
            ("axe fails, pa11y succeeds", "exit 1\n", _pa11y_stub_emitting("[]"), "axe failed with exit status 1"),
            ("axe succeeds, pa11y fails", _axe_stub_saving(CLEAN_AXE_JSON), "exit 1\n", "pa11y failed with exit status 1"),
            ("pa11y exit 3", _axe_stub_saving(CLEAN_AXE_JSON), _pa11y_stub_emitting("[]", exit_code=3), "pa11y failed with exit status 3"),
        )
        for label, axe_body, pa11y_body, expected_err in cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmp:
                bin_dir = _make_isolated_bin(Path(tmp), axe_body=axe_body, pa11y_body=pa11y_body)
                result = self._run_script(bin_dir, "https://example.com")
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, "")
                self.assertIn(expected_err, result.stderr)

    def test_stale_reports_are_removed_before_rerun(self):
        cases = (
            ("axe missing output", "exit 0\n", _pa11y_stub_emitting("[]")),
            ("pa11y fails after axe succeeds", _axe_stub_saving(CLEAN_AXE_JSON), "exit 1\n"),
        )
        for label, broken_axe, broken_pa11y in cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmp:
                base = Path(tmp)
                out_dir = base / "reports"
                good_bin = _make_isolated_bin(
                    base / "good",
                    axe_body=_axe_stub_saving(CLEAN_AXE_JSON),
                    pa11y_body=_pa11y_stub_emitting("[]"),
                )
                first = self._run_script(good_bin, "--out-dir", str(out_dir), "https://example.com")
                self.assertEqual(first.returncode, 0, first.stderr)
                self.assertTrue((out_dir / "axe.json").is_file())
                self.assertTrue((out_dir / "pa11y-report.json").is_file())
                self.assertTrue((out_dir / "summary.json").is_file())

                broken_bin = _make_isolated_bin(
                    base / "broken",
                    axe_body=broken_axe,
                    pa11y_body=broken_pa11y,
                )
                second = self._run_script(broken_bin, "--out-dir", str(out_dir), "https://example.com")
                self.assertNotEqual(second.returncode, 0)
                self.assertEqual(second.stdout, "")
                self.assertFalse((out_dir / "axe.json").exists())
                self.assertFalse((out_dir / "pa11y-report.json").exists())
                self.assertFalse((out_dir / "summary.json").exists())

    def test_missing_node_exits_127(self):
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = _make_isolated_bin(
                Path(tmp),
                include_node=False,
                axe_body=_axe_stub_saving(CLEAN_AXE_JSON),
                pa11y_body=_pa11y_stub_emitting("[]"),
            )
            result = self._run_script(bin_dir, "https://example.com")
            self.assertEqual(result.returncode, 127)
            self.assertEqual(result.stdout, "")
            self.assertEqual(result.stderr, "error: missing required binary: node\n")

    def test_filesystem_and_redirect_failures_emit_fixed_text_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            bin_dir = _make_isolated_bin(
                base,
                axe_body=_axe_stub_saving(CLEAN_AXE_JSON),
                pa11y_body=_pa11y_stub_emitting("[]"),
            )

            missing_tmpdir = base / "SECRET_TMPDIR_MISSING"
            res_mktemp = self._run_script(
                bin_dir,
                "https://example.com",
                extra_env={"TMPDIR": str(missing_tmpdir)},
            )
            self.assertEqual(res_mktemp.returncode, 1)
            self.assertEqual(res_mktemp.stdout, "")
            self.assertEqual(res_mktemp.stderr, "error: could not create a scratch directory\n")

            blocked_out = base / "SECRET_RM_DIR"
            (blocked_out / "axe.json").mkdir(parents=True)
            res_rm = self._run_script(bin_dir, "--out-dir", str(blocked_out), "https://example.com")
            self.assertEqual(res_rm.returncode, 1)
            self.assertEqual(res_rm.stdout, "")
            self.assertEqual(res_rm.stderr, "error: could not clear existing reports in --out-dir\n")

            redir_bin = _make_isolated_bin(
                base / "redir",
                axe_body=_axe_stub_saving(
                    CLEAN_AXE_JSON,
                    post_hook='mkdir -p -- "$target_dir/pa11y-report.json"\n',
                ),
                pa11y_body=_pa11y_stub_emitting("[]"),
            )
            res_redir = self._run_script(redir_bin, "https://example.com")
            self.assertEqual(res_redir.returncode, 1)
            self.assertEqual(res_redir.stdout, "")
            self.assertEqual(res_redir.stderr, "error: pa11y failed with exit status 1\n")

    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root writes to read-only directories")
    def test_read_only_out_dir_emits_fixed_text_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            bin_dir = _make_isolated_bin(
                base,
                axe_body=_axe_stub_saving(CLEAN_AXE_JSON),
                pa11y_body=_pa11y_stub_emitting("[]"),
            )
            ro_out = base / "SECRET_RO_DIR"
            ro_out.mkdir()
            ro_out.chmod(0o555)
            try:
                res_ro = self._run_script(bin_dir, "--out-dir", str(ro_out), "https://example.com")
            finally:
                ro_out.chmod(0o755)
            self.assertEqual(res_ro.returncode, 1)
            self.assertEqual(res_ro.stdout, "")
            self.assertEqual(res_ro.stderr, "error: could not write reports to --out-dir\n")

    def test_accepted_urls_with_shell_metacharacters_pass_verbatim_without_executing(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            marker = base / "should-not-exist"
            axe_args = base / "axe.args"
            pa11y_args = base / "pa11y.args"
            bin_dir = _make_isolated_bin(
                base,
                axe_body=_axe_stub_saving(CLEAN_AXE_JSON, args_log=axe_args),
                pa11y_body=_pa11y_stub_emitting("[]", args_log=pa11y_args),
            )
            urls = (
                f"https://example.com/x;touch${{IFS}}{marker}",
                "https://example.com/x|/usr/local/bin/",
                f"https://example.com/$(touch${{IFS}}{marker})",
                f"https://example.com/'\"`touch${{IFS}}{marker}`",
                "https://example.com/x&&id",
            )
            for url in urls:
                with self.subTest(url=url):
                    result = self._run_script(bin_dir, url)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stderr, "")
                    self.assertFalse(marker.exists(), "shell metacharacters in URL must never execute")
                    self.assertIn(url, axe_args.read_text(encoding="utf-8").splitlines())
                    self.assertIn(url, pa11y_args.read_text(encoding="utf-8").splitlines())
                    self.assertEqual(json.loads(result.stdout)["url"], url)

    def test_missing_required_binaries_exit_nonzero(self):
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = _make_isolated_bin(Path(tmp), axe_body=None, pa11y_body=None)
            result = self._run_script(bin_dir, "https://example.com")
            self.assertEqual(result.returncode, 127)
            self.assertEqual(result.stdout, "")
            self.assertIn("missing required binary: axe", result.stderr)
            self.assertIn("missing required binary: pa11y", result.stderr)

    def test_invalid_arguments_and_hostile_urls_emit_fixed_text_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = _make_isolated_bin(
                Path(tmp),
                axe_body=_axe_stub_saving(CLEAN_AXE_JSON),
                pa11y_body=_pa11y_stub_emitting("[]"),
            )
            bad_option = "--secret-flag-12345"
            res_opt = self._run_script(bin_dir, bad_option, "https://example.com")
            self.assertEqual(res_opt.returncode, 2)
            self.assertIn("error: unknown option", res_opt.stderr)
            self.assertNotIn(bad_option, res_opt.stderr)

            hostile_urls = (
                "file:///etc/passwd",
                "javascript:alert(1)",
                "http://",
                "https:///missing-host",
                "http://example.com/has space",
                "http://example.com\ninjected-line",
                "ftp://example.com/file",
            )
            expected_url_err = "error: target URL must be a valid http:// or https:// URL without whitespace\n"
            for bad_url in hostile_urls:
                with self.subTest(bad_url=bad_url):
                    res = self._run_script(bin_dir, bad_url)
                    self.assertEqual(res.returncode, 2)
                    self.assertEqual(res.stdout, "")
                    self.assertEqual(res.stderr, expected_url_err)


if __name__ == "__main__":
    unittest.main()
