"""Run from any directory with python3 tests/test_byte_stack_claims.py.

Covers bmode's check_claims.py, the claims-refuter role of check-report.py, and a replay of a post shaped like the
incident behind the claims gate (crate versions, an MSRV, a PR number and a path:line) through hooks/claims-guard.py.
The fixture repo and its text are synthetic. Every CHECK here is local: no test needs the network. The hook's own
self-check is hooks/check-claims-guard.py; this file also runs it.
"""
import importlib.util
import inspect
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "plugins/byte-stack"
BMODE = PLUGIN / "skills/bmode"
HOOK = PLUGIN / "hooks/claims-guard.py"
SELF_CHECK = PLUGIN / "hooks/check-claims-guard.py"
CHECK_REPORT = BMODE / "references/briefs/check-report.py"
DOCS_COMMON = ROOT / "skills/Custom/byte-docs-review/scripts/docs_common.py"


def load(name, path):
    sys.dont_write_bytecode = True
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


claims = load("check_claims_under_test", BMODE / "scripts/check_claims.py")
CLEAN_ENV = {k: v for k, v in os.environ.items() if k not in ("CLAIMS_GUARD", "CLAIMS_CHECK_TIMEOUT")}

CARGO = """[package]
name = "cache"
version = "0.4.0"
rust-version = "1.80"

[dependencies]
serde = "1.0.210"
rusqlite = "0.32.1"
"""
DB = """use rusqlite::Connection;

pub fn open() -> Connection {
    let pool = Pool::new();
    pool.get()
}
"""
TITLE = "[FEATURE] Upgrade rusqlite to 0.33.0 in the cache crate"
BODY = """## Why

The cache crate pins serde 1.0.210 and rusqlite 0.32.1, and its MSRV is 1.80.
PR #12 moved the pool setup to src/db.rs:4.

## Requirements

- Upgrade rusqlite to 0.33.0.
"""
CLAIMS = """CLAIM serde 1.0.210 || CHECK git grep -q -F 'serde = "1.0.210"' -- Cargo.toml
CLAIM rusqlite 0.32.1 || CHECK git grep -q -F 'rusqlite = "0.32.1"' -- Cargo.toml
CLAIM MSRV 1.80 || CHECK git grep -q -F 'rust-version = "1.80"' -- Cargo.toml
CLAIM PR #12 moved the pool setup || CHECK git grep -q -F "pool setup (#12)" -- CHANGELOG.md
QUOTE src/db.rs:4 || TEXT let pool = Pool::new();
PROPOSED 0.33.0
"""


class Fixture(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.temp = Path(temp.name)
        self.repo = self.temp / "cache repo"
        (self.repo / "src").mkdir(parents=True)
        (self.repo / "Cargo.toml").write_text(CARGO)
        (self.repo / "src/db.rs").write_text(DB)
        (self.repo / "CHANGELOG.md").write_text("- Move the pool setup (#12)\n")
        env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
               "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"}
        for args in (["init", "-q"], ["add", "-A"], ["commit", "-qm", "fixture"]):
            subprocess.run(["git", *args], cwd=self.repo, check=True, env=env, capture_output=True)
        self.scratch = self.temp / "scratch"
        self.scratch.mkdir()

    def post(self, body=BODY, claims_text=None, name="issue.md"):
        path = self.scratch / name
        path.write_text(body)
        Path(f"{path}.claims").unlink(missing_ok=True)
        if claims_text is not None:
            Path(f"{path}.claims").write_text(claims_text)
        return path

    def check(self, body=BODY, claims_text=CLAIMS, title=TITLE, verdicts=None, **kw):
        return claims.check(body, title, claims_text, claims.repo_root(self.repo), verdicts, **kw)

    def hook(self, command, env=None):
        payload = {"hook_event_name": "PreToolUse", "tool_name": "Bash", "session_id": "s", "cwd": str(self.repo),
                   "tool_input": {"command": command}}
        result = subprocess.run([sys.executable, HOOK], input=json.dumps(payload), capture_output=True, text=True,
                                timeout=120, env={**CLEAN_ENV, **(env or {})})
        self.assertEqual(result.returncode, 0, result.stderr)
        if not result.stdout:
            return None
        out = json.loads(result.stdout)["hookSpecificOutput"]
        self.assertEqual(out["permissionDecision"], "deny")
        return out["permissionDecisionReason"]


class CheckerTests(Fixture):
    def test_complete_claims_pass(self):
        result = self.check()
        self.assertTrue(result["ok"], claims.describe(result))

    def test_false_check_fails_and_names_claim_and_command(self):
        result = self.check(claims_text=CLAIMS.replace("'serde = \"1.0.210\"'", "'serde = \"1.0.211\"'"))
        self.assertFalse(result["ok"])
        text = "\n".join(claims.describe(result))
        self.assertIn("serde 1.0.210", text)
        self.assertIn("git grep -q -F 'serde = \"1.0.211\"'", text)

    def test_shifted_quote_fails(self):
        result = self.check(claims_text=CLAIMS.replace("QUOTE src/db.rs:4", "QUOTE src/db.rs:5").replace(
            "moved the pool setup to src/db.rs:4", "moved the pool setup to src/db.rs:5"))
        self.assertFalse(result["ok"])
        self.assertIn("the text is not at src/db.rs:5", "\n".join(claims.describe(result)))

    def test_quote_outside_the_checkout_fails(self):
        result = self.check(body="see ../x.md:1\n", claims_text="QUOTE ../x.md:1 || TEXT anything\n", title="")
        self.assertFalse(result["ok"])

    def test_uncovered_version_issue_ref_and_place_fail(self):
        for token, line in (("1.0.210", "CLAIM serde 1.0.210"), ("#12", "CLAIM PR #12"), ("src/db.rs:4", "QUOTE src/db.rs:4"),
                            ("0.33.0", "PROPOSED 0.33.0")):
            with self.subTest(token=token):
                kept = "".join(l + "\n" for l in CLAIMS.splitlines() if not l.startswith(line))
                result = self.check(claims_text=kept)
                self.assertFalse(result["ok"])
                self.assertIn(token, [u["token"] for u in result["uncovered"]])

    def test_a_near_miss_does_not_cover_a_token(self):
        for body, claim in (("serde 1.0.21\n", "CLAIM serde 1.0.210 || CHECK true"),
                            ("see src/db.rs:4\n", "QUOTE src/db.rs:42 || TEXT x"),
                            ("fixed by #1\n", "CLAIM PR #12 || CHECK true"),
                            ("see other/repo#5\n", "CLAIM other/repo#55 || CHECK true")):
            with self.subTest(body=body):
                result = self.check(body=body, title="", claims_text=claim + "\n")
                self.assertEqual(len(result["uncovered"]), 1, result["uncovered"])

    def test_cross_repo_refs_are_tokens(self):
        self.assertEqual(claims.tokens("see other/repo#12 and #3"), [("#N", "other/repo#12"), ("#N", "#3")])

    def test_bad_timeout_setting_falls_back_to_the_default(self):
        os.environ["CLAIMS_CHECK_TIMEOUT"] = "soon"
        self.addCleanup(os.environ.pop, "CLAIMS_CHECK_TIMEOUT", None)
        self.assertTrue(self.check()["ok"])

    def test_title_tokens_need_claims_too(self):
        result = self.check(claims_text=CLAIMS.replace("PROPOSED 0.33.0\n", ""), body=BODY.replace("0.33.0", "the next release"))
        self.assertEqual([u["token"] for u in result["uncovered"]], ["0.33.0"])

    def test_no_claims_passes_only_without_tokens(self):
        self.assertTrue(self.check(body="Thanks, merged.\n", claims_text="NO CLAIMS\n", title="Follow-up")["ok"])
        self.assertFalse(self.check(body="Fixed in 1.2.3.\n", claims_text="NO CLAIMS\n", title="")["ok"])
        self.assertFalse(self.check(body="x\n", claims_text="NO CLAIMS\nPROPOSED 1.2\n", title="")["ok"])

    def test_malformed_line_fails(self):
        result = self.check(claims_text=CLAIMS + "CLAIM serde is fine\n")
        self.assertFalse(result["ok"])
        self.assertIn("CLAIM needs", "\n".join(result["problems"]))

    def test_check_is_one_command_without_shell(self):
        for command in ("git status | head", "git status && true", "git status > out.txt", "echo $(id)", "true; false"):
            with self.subTest(command=command):
                result = self.check(body="x\n", title="", claims_text=f"CLAIM x || CHECK {command}\n")
                self.assertFalse(result["ok"])
                self.assertFalse((self.repo / "out.txt").exists())

    def test_check_timeout_fails_the_claim(self):
        sleeper = f"{sys.executable} -c 'import time; time.sleep(5)'"
        result = self.check(body="x\n", title="", claims_text=f"CLAIM slow || CHECK {sleeper}\n", timeout=0.5)
        self.assertFalse(result["ok"])
        self.assertIn("timed out", result["claims"][0]["why"])
        result = self.check(body="x\n", title="", claims_text=f"CLAIM slow || CHECK {sleeper}\n", budget=0.5)
        self.assertIn("budget", result["claims"][0]["why"])

    def test_tokens_skip_dates_ports_ids_and_hex_words(self):
        text = "On 2026-12-04 at localhost:8080, example.com:443 and 10.0.0.1:5432, comment 7424761427 said deadbeef."
        self.assertEqual(claims.tokens(text), [])
        found = claims.tokens("commit 8ae0bf3, RUSTSEC-2024-0001, CVE-2024-12345, GHSA-abcd-efgh-ijkl, v2.4.3, "
                              "README.md:3 and https://example.com/a/1.2.3#L5 and #7")
        self.assertEqual([k for k, _ in found], ["url", "path:line", "advisory", "advisory", "advisory", "version", "sha", "#N"])
        self.assertNotIn("#N", [k for k, _ in claims.tokens("see #7", claims.INLINE_KINDS)])

    def test_judgement_needs_an_upheld_verdict_bound_to_body_and_claim(self):
        body = BODY + "\nThe upgrade is low risk.\n"
        text = CLAIMS + "JUDGEMENT The upgrade is low risk\n"
        self.assertIn("no upheld", "\n".join(claims.describe(self.check(body=body, claims_text=text))))
        [entry] = claims.judgements(body, text)

        def report(verdict, digest=entry["digest"]):
            return "```json\n" + json.dumps([{"index": 0, "digest": digest, "verdict": verdict,
                                               "evidence": "Cargo.toml:8: a patch-level bump"}]) + "\n```\n"

        self.assertTrue(self.check(body=body, claims_text=text, verdicts=report("upheld"))["ok"])
        self.assertFalse(self.check(body=body, claims_text=text, verdicts=report("refuted"))["ok"])
        stale = body.replace("low risk", "low-risk")
        self.assertFalse(self.check(body=stale, claims_text=text.replace("low risk", "low-risk"), verdicts=report("upheld"))["ok"])


class QuoteRuleParityTests(unittest.TestCase):
    def test_quote_rule_is_a_copy_of_docs_common(self):
        # bmode ships without byte-docs-review, so check_claims.py holds copies of its quote rule; they must not drift.
        common = load("docs_common_under_test", DOCS_COMMON)
        for name in ("squash", "quote_found", "read_in_repo"):
            with self.subTest(name=name):
                self.assertEqual(inspect.getsource(getattr(claims, name)), inspect.getsource(getattr(common, name)))


class RefuterReportTests(Fixture):
    def run_report(self, entries):
        report = self.scratch / "refuter.md"
        verdicts = "```json\n" + json.dumps(entries) + "\n```" if entries is not None else "no list"
        report.write_text(f"# Claims refuter report: t\n\n**Status:** COMPLETE\n\n## 1. Verdicts\n\n{verdicts}\n\n## 2. Gaps\n\n- none\n")
        result = subprocess.run([sys.executable, "-I", CHECK_REPORT, "claims-refuter", report], cwd=self.repo,
                                capture_output=True, text=True)
        return result.returncode, result.stdout

    def test_check_report_accepts_upheld_and_rejects_refuted_or_missing(self):
        upheld = {"index": 0, "digest": "abc123", "verdict": "upheld", "evidence": "src/db.rs:4 shows it"}
        self.assertEqual(self.run_report([upheld])[0], 0)
        for label, entries, says in (
                ("refuted", [{**upheld, "verdict": "refuted"}], "refuted"),
                ("missing verdict", [{k: v for k, v in upheld.items() if k != "verdict"}], "verdict isn't upheld"),
                ("no digest", [{k: v for k, v in upheld.items() if k != "digest"}], "no claim digest"),
                ("empty", [], "empty"),
                ("no list", None, "no ```json")):
            with self.subTest(label=label):
                code, out = self.run_report(entries)
                self.assertEqual(code, 1, out)
                self.assertIn(says, out)


class ReplayTests(Fixture):
    """A synthetic post shaped like the incident: crate versions, an MSRV, a PR number and a path:line."""

    def test_file_post_is_refused_without_claims_and_with_a_wrong_version(self):
        body = self.post()
        command = f"gh issue create --title '{TITLE}' --body-file {body}"
        self.assertIn(".claims is missing", self.hook(command))
        wrong = BODY.replace("rusqlite 0.32.1", "rusqlite 0.32.2")
        self.post(wrong, CLAIMS.replace("0.32.1", "0.32.2"))
        reason = self.hook(command)
        self.assertIn("rusqlite 0.32.2", reason)
        self.assertIn("git grep -q -F 'rusqlite = \"0.32.2\"'", reason)

    def test_file_post_is_allowed_only_when_every_fact_has_a_passing_claim(self):
        body = self.post(claims_text=CLAIMS.replace("CLAIM MSRV 1.80 || CHECK git grep -q -F 'rust-version = \"1.80\"' -- Cargo.toml\n", ""))
        command = f"gh issue create --title '{TITLE}' --body-file {body}"
        self.assertIn("uncovered version `1.80`", self.hook(command))
        self.post(claims_text=CLAIMS)
        self.assertIsNone(self.hook(command))

    def test_inline_post_is_refused_until_the_text_moves_to_a_file(self):
        reason = self.hook(f"gh issue create --title 'Upgrade' --body '{BODY}'")
        self.assertIn("checkable facts", reason)
        self.assertIn("--body-file", reason)
        body = self.post(claims_text=CLAIMS)
        self.assertIsNone(self.hook(f"gh issue create --title '{TITLE}' --body-file {body}"))


class SelfCheckTests(unittest.TestCase):
    def test_hook_is_registered_on_bash_with_a_long_timeout(self):
        entries = json.loads((PLUGIN / "hooks/hooks.json").read_text(encoding="utf-8"))["hooks"]["PreToolUse"]
        [hook] = [h for e in entries if e.get("matcher") == "Bash" for h in e["hooks"] if "claims-guard.py" in h["command"]]
        self.assertGreaterEqual(hook["timeout"], claims.BUDGET + 30)  # a killed hook would let the post through

    def test_hook_self_check_passes(self):
        result = subprocess.run([sys.executable, SELF_CHECK], capture_output=True, text=True, timeout=300)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
