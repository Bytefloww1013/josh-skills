"""Run from any directory with python3 tests/test_byte_stack_claims.py.

Covers byte-stack check-claims, the claims-refuter role of check-report, and a replay of a post shaped like the
incident behind the claims gate (crate versions, an MSRV, a PR number and a path:line) through the plugin's byte-stack-hook.
The fixture repo and its text are synthetic. Every CHECK here is local: no test needs the network. The hook's own
tests are in crates/byte-stack-hook/tests/. This file sends it the same posts that check-claims gets.
"""
import json
import os
from pathlib import Path
import random
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import git_env  # drops the variables that Git sets for its own hooks

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "plugins/byte-stack"
BMODE = PLUGIN / "skills/bmode"
HOOK = ("sh", BMODE / "bin/launch.sh", "byte-stack-hook")
TOOL = ("sh", BMODE / "bin/launch.sh", "byte-stack")
SAFE_PATH = "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin"  # where a CHECK finds its program
BUDGET = 240  # the default of --budget, in seconds
CLEAN_ENV = {k: v for k, v in os.environ.items() if k not in ("CLAIMS_GUARD", "CLAIMS_CHECK_TIMEOUT")}
MARKER = "SYNTHETICMARKERQX"  # stands in for user input that must not come back in a diagnostic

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


def report_text(entries):
    return "```json\n" + json.dumps(entries) + "\n```\n"


class Fixture(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.temp = Path(temp.name)
        self.repo = self.temp / "cache repo"
        (self.repo / "src").mkdir(parents=True)
        (self.repo / ".github").mkdir()
        (self.repo / "Cargo.toml").write_text(CARGO)
        (self.repo / "src/db.rs").write_text(DB)
        (self.repo / "CHANGELOG.md").write_text("- Move the pool setup (#12)\n")
        (self.repo / "Makefile").write_text("all:\n\tcargo build\n")
        (self.repo / ".github/CODEOWNERS").write_text("* @example-owner\n")
        (self.repo / "data.json").write_text('{"a": 1}\n')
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

    def tool(self, *args, env=None):
        return subprocess.run([*TOOL, "check-claims", *args], capture_output=True, text=True, encoding="utf-8", timeout=120,
                              cwd=self.repo, env={**CLEAN_ENV, **(env or {})})

    def save(self, body, claims_text, verdicts=None):
        path = self.scratch / "body.md"
        path.write_bytes(body.encode())
        Path(f"{path}.claims").write_bytes(claims_text.encode())
        refuter = Path(f"{path}.refuter.md")
        refuter.unlink(missing_ok=True)
        if verdicts is not None:
            refuter.write_text(verdicts, encoding="utf-8")
        return path

    def check(self, body=BODY, claims_text=CLAIMS, title=TITLE, verdicts=None, budget=None, env=None):
        """Run the check and return its JSON result."""
        args = ["--repo", self.repo, "--title", title, *(["--budget", str(budget)] if budget else [])]
        result = self.tool(*args, "--json", self.save(body, claims_text, verdicts), env=env)
        self.assertIn(result.returncode, (0, 1), result.stderr)
        data = json.loads(result.stdout)
        self.assertEqual(data["ok"], result.returncode == 0)
        return data

    def describe(self, body=BODY, claims_text=CLAIMS, title=TITLE):
        """Return what the check prints for a person."""
        return self.tool("--repo", self.repo, "--title", title, self.save(body, claims_text)).stdout

    def tokens(self, text):
        """Return each token that needs a claim, as (kind, token)."""
        return [(u["kind"], u["token"]) for u in self.check(body=text, title="", claims_text="NO CLAIMS\n")["uncovered"]]

    def judgements(self, body, claims_text, title):
        result = self.tool("--judgements", "--title", title, self.save(body, claims_text))
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def hook(self, command, env=None):
        payload = {"hook_event_name": "PreToolUse", "tool_name": "Bash", "session_id": "s", "cwd": str(self.repo),
                   "tool_input": {"command": command}}
        result = subprocess.run(HOOK, input=json.dumps(payload), capture_output=True, text=True,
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
        self.assertTrue(result["ok"], result)

    def test_false_check_fails_and_names_the_claim_line_and_form(self):
        said = self.describe(claims_text=CLAIMS.replace("'serde = \"1.0.210\"'", "'serde = \"1.0.211\"'"))
        self.assertIn("claims line 1: CHECK (git grep) did not pass: exit 1", said)
        self.assertTrue(said.endswith("FAIL\n"), said)

    def test_shifted_quote_fails(self):
        said = self.describe(claims_text=CLAIMS.replace("QUOTE src/db.rs:4", "QUOTE src/db.rs:5").replace(
            "moved the pool setup to src/db.rs:4", "moved the pool setup to src/db.rs:5"))
        self.assertIn("claims line 5: QUOTE did not pass: the text is not at the cited line", said)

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
        for body, claim in (("serde 1.0.21\n", "CLAIM serde 1.0.210 || CHECK git rev-parse --verify HEAD"),
                            ("see src/db.rs:4\n", "QUOTE src/db.rs:42 || TEXT x"),
                            ("fixed by #1\n", "CLAIM PR #12 || CHECK git rev-parse --verify HEAD"),
                            ("see other/repo#5\n", "CLAIM other/repo#55 || CHECK git rev-parse --verify HEAD")):
            with self.subTest(body=body):
                result = self.check(body=body, title="", claims_text=claim + "\n")
                self.assertEqual(len(result["uncovered"]), 1, result["uncovered"])

    def test_cross_repo_refs_are_tokens(self):
        self.assertEqual(self.tokens("see other/repo#12 and #3"), [("#N", "other/repo#12"), ("#N", "#3")])

    def test_bad_timeout_setting_falls_back_to_the_default(self):
        self.assertTrue(self.check(env={"CLAIMS_CHECK_TIMEOUT": "soon"})["ok"])

    def test_title_tokens_need_claims_too(self):
        result = self.check(claims_text=CLAIMS.replace("PROPOSED 0.33.0\n", ""), body=BODY.replace("0.33.0", "the next release"))
        self.assertEqual([u["token"] for u in result["uncovered"]], ["0.33.0"])

    def test_no_claims_passes_only_without_tokens(self):
        self.assertTrue(self.check(body="Thanks, merged.\n", claims_text="NO CLAIMS\n", title="Follow-up")["ok"])
        self.assertFalse(self.check(body="Fixed in 1.2.3.\n", claims_text="NO CLAIMS\n", title="")["ok"])
        self.assertFalse(self.check(body="x\n", claims_text="NO CLAIMS\nPROPOSED 1.2\n", title="")["ok"])

    def test_empty_claims_file_fails_with_the_no_claims_form(self):
        for text in ("", "  \n\n"):
            with self.subTest(text=text):
                result = self.check(body="Plain note.\n", title="", claims_text=text)
                self.assertFalse(result["ok"])
                self.assertIn("NO CLAIMS", "\n".join(result["problems"]))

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
        if not shutil.which("rg", path=SAFE_PATH):
            self.skipTest("not on the system PATH: rg")
        os.mkfifo(self.repo / "pipe")  # nothing writes to it, so the read ends only at the time limit
        line = "CLAIM slow || CHECK rg x pipe\n"
        result = self.check(body="x\n", title="", claims_text=line, env={"CLAIMS_CHECK_TIMEOUT": "0.2"})
        self.assertFalse(result["ok"])
        self.assertIn("timed out", result["claims"][0]["why"])
        result = self.check(body="x\n", title="", claims_text=line, budget=0.5)
        self.assertIn("budget", result["claims"][0]["why"])

    def test_tokens_skip_decimal_measurements(self):
        for unit in ("%", "s", "ms", "us", "\u00b5s", "\u03bcs", "ns",
                     "KiB", "MiB", "GiB", "KB", "MB", "GB", "x", "×"):
            for space in ("", " "):
                with self.subTest(unit=unit, space=space):
                    self.assertEqual(self.tokens(f"12.5{space}{unit}, 0.87{space}{unit}"), [])
            with self.subTest(unit=unit):
                self.assertEqual(self.tokens(f"1.5 {unit}2"), [("version", "1.5")])

    def assertVersions(self, text, *expected):
        with self.subTest(text=text):
            result = self.check(body=text, title="", claims_text="NO CLAIMS\n")
            self.assertEqual([u["token"] for u in result["uncovered"] if u["kind"] == "version"], list(expected))

    def test_measurement_endings(self):
        for end in " \t\n,;:)]}!?'\"‘’“”`":
            self.assertVersions("1.5 ms" + end)
        for text in ("12.5%.", "1.5 ms.", "(1.5 ms)", "1.5x,", "1.5 MB/s", "1.5MB/s", "1.5 KiB/s",
                     "1.5 ms/op", "1.5 s/req", "1.5%/s", "1.5 µs/op", "1.5 μs/op", "1.5 µs", "1.5 μs",
                     "1.5x", "1.5 x", "1.5×", "1.5 ×", "1.2%-1.5%", "1.2%–1.5%", "1.2%-5%",
                     "1.2ms-1.5ms", "1.2 ms-1.5 ms", "1.2 ms-1.5 ms.", "1.2 s-2 s", "1.2 s-1.5 s",
                     "1.2 ms - 1.5 ms", "1.2%..1.5%", "1.2 ms: latency", "1.2 ms;", "(1.2 ms)",
                     "`1.2 ms`", "1.2 s:foo", "1.2 x:1", "1.2 s:10", "1.2 us region", "Helm 3.12 ns default",
                     "Node 20.11 x 2"):
            self.assertVersions(text)
        for denominator in ("s", "ms", "op", "req", "sec", "call", "iter"):
            self.assertVersions("1.5 ms/" + denominator)
            self.assertVersions("1.5 ms/" + denominator + "x", "1.5")
            self.assertVersions("1.5 x/" + denominator, "1.5")
            self.assertVersions("1.5 ×/" + denominator, "1.5")

    def test_invalid_measurement_endings(self):
        for suffix in (" KB-5034441", " KB-123", " us-2", " s-1", " ms-2", " GB-1", " x-1", " x--flag",
                       " s--verbose", " x-_foo", " s-_bar", " x-é", " s-über", " ns-lookup", " us-west-2",
                       " us/eu", " s/foo/bar", " s/foo/bar/", " x/y", " ms/foo.py:10", " s/foo.py:10",
                       " ms.foo", " us.example.com", " s.2", " x.y", "%.5", "%.foo", "×.5", " x86",
                       " x86_64", " x64", " s3", " ms2", " x2", "%5", " %5", "×2", " ×2", "%foo", "×foo",
                       "%é", " x_more", " scripts", " seconds", "  ms", "  %", "  x", "  ×", "  KB", " KB2",
                       " MB_max", " x=5", " s=true", " x@latest", " s[0]", " x(1)", " %%", " %s", " ms..foo",
                       " ms_", " s#3", " s.rs:10", " s\u0301", " ms\u0301", " x\u0301", " μs\u0301",
                       "\u00a0ms", "\u2009ms", "\tms", "\nms", "％", " µ", " μ", " ms-5", " ms–5", " ms..5"):
            self.assertVersions("1.2" + suffix, "1.2")
        # A preceding dot already prevents the second number from starting a version.
        self.assertVersions("1.2 ms..1.5 msfoo", "1.2")
        for separator in ("-", "–"):
            self.assertVersions("1.2 ms" + separator + "1.5 msfoo", "1.2", "1.5")
        for text, version in (("TLS 1.3 x-509", "1.3"), ("OpenSSL 1.1 x-509", "1.1"),
                              ("Windows 1.2 KB-5034441", "1.2"), ("API 2.0 us-1", "2.0"), ("Fly 1.2 us-2", "1.2"),
                              ("HTTP 1.1 x-forwarded-for", "1.1"), ("Express 4.19 x-powered-by", "4.19"),
                              ("nginx 1.25 x-accel-redirect", "1.25"), ("CDK 2.15 us-east-1", "2.15"),
                              ("AWS 1.2 us-west-2", "1.2"), ("DOS 6.22 ms-dos", "6.22"),
                              ("Scheme 1.2 s-expr", "1.2"), ("TLS 1.3 s-maxage", "1.3"),
                              ("**1.2%**", "1.2"), ("*1.2 ms*", "1.2"), ("1.5 µ", "1.5"), ("1.5 μ", "1.5")):
            self.assertVersions(text, version)
        for package in ("tools", "crypto", "net", "sys"):
            self.assertVersions("Go 1.22 x/" + package, "1.22")

    def test_no_claims_covers_measurements_only(self):
        body = "Both runs took 1.5 μs (1.5 µs). Throughput rose by 12.5% to 1.5 MB/s."
        self.assertTrue(self.check(body=body, title="", claims_text="NO CLAIMS\n")["ok"])
        result = self.check(body=body + " HTTP 1.1 x-forwarded-for", title="", claims_text="NO CLAIMS\n")
        self.assertFalse(result["ok"])
        self.assertEqual([(u["kind"], u["token"]) for u in result["uncovered"]], [("version", "1.1")])

    def test_tokens_keep_versions_next_to_units(self):
        for version in ("v1.2", "1.2.3", "1.2.3.4"):
            for suffix in ("", "%", " %", " ms", "ms", "KB", " MiB", "×", "\u03bcs"):
                with self.subTest(version=version, suffix=suffix):
                    self.assertEqual(self.tokens(version + suffix), [("version", version)])

        for suffix in ("", " ms", "%", "\u03bcs"):
            with self.subTest(suffix=suffix):
                self.assertEqual(self.tokens("1.2-rc1" + suffix), [("version", "1.2-rc1")])

    def test_attached_unit_boundaries(self):
        for text in ("foo-1.2.3s.bak", "foo-1.2.3.bak", "v1.2ms.log", "1.2.3x.y", "1.2.3s.4", "v1.2s.3",
                     "foo-1.2.3s-1.bak", "v1.2ms-2.log", "pkg-1.2.3s-0", "1.2.3s-2.tar.gz", "1.2.3s-foo",
                     "v1.2ms-foo", "v1.2s..bak", "1.2.3s/bar", "v1.2x/foo", "1.2.3s_", "1.2.3s-1",
                     "1.2.3s--bar", "1.2.3s-é", "1.2x86", "1.2s3", "1.2ms2", "1.2x2", "1.2x_more",
                     "1.2µ", "1.2μ", "_1.2 ms_", "v1.2ms/opx", "v1.2x/s", "v1.2.log", "1.2x3.4",
                     "1.0.2u", "9.6p1", "3.12a1", "1.2.x"):
            self.assertVersions(text)
        for text, version in (("v1.2ms", "v1.2"), ("1.2.3ms", "1.2.3"), ("v1.2%", "v1.2"),
                              ("1.2.3 ms", "1.2.3"), ("1.2-rc1μs", "1.2-rc1"), ("1.0.2s", "1.0.2"),
                              ("1.1.1s", "1.1.1"), ("v1.2μs", "v1.2"), ("1.2.3μs", "1.2.3")):
            self.assertVersions(text, version)

    def test_measurements_next_to_versions(self):
        self.assertVersions("1.2×3.4", "1.2", "3.4")
        self.assertVersions("1.2 x 3.4", "3.4")
        self.assertVersions("1.5×/2.0×", "1.5")
        self.assertVersions("1.2.3s:10", "1.2.3")
        for ending in ("%", " ms"):
            self.assertVersions("1.2-1.5" + ending, "1.2-1.5")
            self.assertVersions("1.2–1.5" + ending, "1.2")
        for text in ("1.2-rc1ms", "1.2-rc1ms.bak", "1.2-rc1s", "1.2-rc1KB"):
            self.assertVersions(text, text)
        self.assertVersions("1.2-rc1-ms", "1.2-rc1")
        self.assertVersions("1.2-rc1μs.bak", "1.2")
        for version in ("1.2-rc1", "v1.2-rc1", "1.2.3-rc1"):
            for suffix in ("%", " ms", "μs", "×"):
                self.assertVersions(version + suffix, version)

    def test_prerelease_backtracks_to_a_complete_unit(self):
        self.assertEqual(self.tokens("1.2-rcms..٢s"), [("version", "1.2-rcm")])
        self.assertEqual(self.tokens("1.2-rcµs"), [("version", "1.2-rc")])
        rng = random.Random(138)
        for _ in range(64):
            version = rng.choice(("1.2", "v1.2", "1.2.3"))
            tag = rng.choice(("-rc", "-rc.1", "-beta", "-a."))
            unit = rng.choice(("s", "KB", "MiB", "x", "µs", "μs"))
            # A non-ASCII digit can start the second endpoint but cannot extend the prerelease.
            tail = unit + ".." + rng.choice(("٢", "३", "４")) + rng.choice(("s", " ms/op", "×", "%"))
            text = version + tag + tail
            with self.subTest(text=text):
                self.assertEqual(self.tokens(text), [("version", version + tag)])
                self.assertEqual(self.tokens(text + ".bak"), [("version", version)])

    def test_tokens_keep_ambiguous_decimals(self):
        for suffix in (" scripts", " seconds", "  ms", " ms2", " x_more", " MB_max", "  GB", " kB",
                       "×2", "  ×", "%5", "%foo", "  %", "\tms", "\nms", " \u00b5", " \u03bc"):
            with self.subTest(suffix=suffix):
                self.assertEqual(self.tokens("1.5" + suffix), [("version", "1.5")])
        self.assertEqual(self.tokens("0.87, Rust 1.80, Python 3.12, 10.0.0.1:5432"),
                         [("version", "0.87"), ("version", "1.80"), ("version", "3.12")])

    def test_tokens_skip_dates_ports_ids_and_hex_words(self):
        text = "On 2026-12-04 at localhost:8080, example.com:443 and 10.0.0.1:5432, comment 7424761427 said deadbeef."
        self.assertEqual(self.tokens(text), [])
        found = self.tokens("commit 8ae0bf3, RUSTSEC-2024-0001, CVE-2024-12345, GHSA-abcd-efgh-ijkl, v2.4.3, "
                              "README.md:3 and https://example.com/a/1.2.3#L5 and #7")
        self.assertEqual([k for k, _ in found], ["url", "path:line", "advisory", "advisory", "advisory", "version", "sha", "#N"])
        self.assertIsNone(self.hook("gh issue comment 12 --body 'see #7'"))  # an inline post may name an issue

    def test_judgement_needs_an_upheld_verdict_bound_to_body_and_claim(self):
        body = BODY + "\nThe upgrade is low risk.\n"
        text = CLAIMS + "JUDGEMENT The upgrade is low risk\n"
        self.assertIn("no upheld", self.describe(body=body, claims_text=text))
        [entry] = self.judgements(body, text, TITLE)

        def report(verdict, digest=entry["digest"]):
            return report_text([{"index": 0, "digest": digest, "verdict": verdict, "evidence": "Cargo.toml:8: a patch-level bump"}])

        self.assertTrue(self.check(body=body, claims_text=text, verdicts=report("upheld"))["ok"])
        self.assertFalse(self.check(body=body, claims_text=text, verdicts=report("refuted"))["ok"])
        stale = body.replace("low risk", "low-risk")
        self.assertFalse(self.check(body=stale, claims_text=text.replace("low risk", "low-risk"), verdicts=report("upheld"))["ok"])


class CheckFormTests(Fixture):
    """Finding 1: a CHECK runs only as one of the allowed read-only forms, checked before anything runs."""

    def need(self, *tools):
        missing = [tool for tool in tools if not shutil.which(tool, path=SAFE_PATH)]
        if missing:
            self.skipTest(f"not on the system PATH: {', '.join(missing)}")

    def refused(self, claims_text):
        result = self.check(body="x\n", title="", claims_text=claims_text)
        self.assertFalse(result["ok"])
        self.assertFalse((self.repo / "made.txt").exists())
        return result

    def test_unapproved_executable_is_refused_before_dispatch(self):
        for command in ("touch made.txt", "python3 -c \"open('made.txt', 'w')\"", "/usr/bin/git grep -q x",
                        "git -c core.pager=touch grep -q x", "sh -c true", "git commit -m x", "gh pr create --fill",
                        "cargo metadata", "curl -fsS https://example.com"):
            with self.subTest(command=command):
                result = self.refused(f"CLAIM x || CHECK {command}\n")
                self.assertIn("not an allowed CHECK form", result["claims"][0]["why"])

    def test_forbidden_flag_on_an_allowed_tool_is_refused(self):
        for command in ("git grep -O touch x", "git grep --open-files-in-pager=touch x", "git grep -qO x",
                        "git grep --out=made.txt x", "git grep --textconv x", "rg --pre touch x", "rg -qz x",
                        "rg --search-zip x", "rg --hostname-bin=touch x", "rg --pre-glob '*' x",
                        "gh api -X POST repos/a/b/issues", "gh api --method=PATCH repos/a/b", "gh api -XPOST repos/a/b",
                        "gh api -f title=x repos/a/b/issues", "gh api --input made.txt repos/a/b", "gh api graphql",
                        "gh api https://example.com/x", "gh api --hostname example.com repos/a/b", "gh pr view 1 --web",
                        "gh issue view 1 -R example.com/a/b", "jq -f prog.jq data.json", "jq --rawfile x made.txt . data.json",
                        "jq --slurpfile x made.txt . data.json"):
            with self.subTest(command=command):
                result = self.refused(f"CLAIM x || CHECK {command}\n")
                self.assertRegex(result["claims"][0]["why"], "doesn't allow|not an allowed|not allowed")

    def test_one_refused_check_stops_every_check_in_the_file(self):
        result = self.refused("CLAIM a || CHECK git rev-parse --verify HEAD\nCLAIM b || CHECK touch made.txt\n")
        self.assertIn("not run", result["claims"][0]["why"])

    def test_allowed_forms_run_and_their_exit_is_honored(self):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "second",
                        "--allow-empty"], cwd=self.repo, check=True)
        for command, ok in (("git grep -q -F 'serde = \"1.0.210\"' -- Cargo.toml", True),
                            ("git grep -qF 'serde = \"9.9.9\"' -- Cargo.toml", False),
                            ("git merge-base --is-ancestor HEAD~1 HEAD", True),
                            ("git merge-base --is-ancestor HEAD~1 HEAD~1", False),
                            ("git cat-file -e HEAD:Makefile", True),
                            ("git cat-file -e HEAD:missing.txt", False),
                            ("git ls-files --error-unmatch src/db.rs", True),
                            ("rg -q -F 'rusqlite = \"0.32.1\"' Cargo.toml", True),
                            ("rg -q -F 'rusqlite = \"0.0.1\"' Cargo.toml", False),
                            ("jq -e '.a == 1' data.json", True),
                            ("jq -e '.a == 2' data.json", False)):
            with self.subTest(command=command):
                self.need(command.split()[0])
                result = self.check(body="x\n", title="", claims_text=f"CLAIM x || CHECK {command}\n")
                self.assertEqual(result["ok"], ok, result)

    def test_a_check_runs_without_the_callers_environment(self):
        self.need("jq")
        result = self.check(body="x\n", title="", claims_text="CLAIM x || CHECK jq -e 'env.CLAIMS_PROBE_VALUE == null' data.json\n",
                            env={"CLAIMS_PROBE_VALUE": MARKER})
        self.assertTrue(result["ok"], result)

    def test_ripgrep_config_is_ignored(self):
        self.need("rg")
        config = self.temp / "rgrc"
        config.write_text("--max-count=0\n")
        result = self.check(body="x\n", title="", claims_text="CLAIM x || CHECK rg -q serde Cargo.toml\n",
                            env={"RIPGREP_CONFIG_PATH": str(config)})
        self.assertTrue(result["ok"], result)

    def test_the_checkers_own_git_calls_run_hardened(self):
        marker = self.temp / "fsmonitor-ran"
        subprocess.run(["git", "config", "core.fsmonitor", f"touch {marker}"], cwd=self.repo, check=True)
        result = self.check(body="See Makefile:2.\n", title="",
                            claims_text="CLAIM Makefile:2 || CHECK git ls-files --error-unmatch Makefile\n")
        self.assertTrue(result["ok"], result)
        self.assertFalse(marker.exists())

    def test_every_documented_check_is_an_allowed_form(self):
        lines = []
        for doc in sorted(PLUGIN.rglob("*.md")):
            lines += [line.split("|| CHECK ", 1)[1].strip().rstrip("`") for line in doc.read_text(encoding="utf-8").splitlines()
                      if line.lstrip().startswith("CLAIM ") and "|| CHECK " in line]
        self.assertGreater(len(lines), 3)
        for command in lines:
            with self.subTest(command=command):
                # The refused second line keeps the first from running, so its reason is about its form only.
                result = self.refused(f"CLAIM a || CHECK {command}\nCLAIM b || CHECK touch made.txt\n")
                self.assertIn("not run", result["claims"][0]["why"])


class VerdictTests(Fixture):
    """Finding 2: one typed verdict validator; a malformed or conflicting verdict list is a fixed problem."""

    def judged(self):
        body, text = "Only a note.\n", "JUDGEMENT The note concerns the build.\n"
        [entry] = self.judgements(body, text, "Example")
        return body, text, entry

    def test_malformed_or_conflicting_verdicts_fail_with_a_fixed_problem(self):
        body, text, entry = self.judged()
        good = {"index": 0, "digest": entry["digest"], "verdict": "upheld", "evidence": "Makefile:1 shows it"}
        for label, entries in (("array digest", [{**good, "digest": []}]),
                               ("object digest", [{**good, "digest": {"a": 1}}]),
                               ("bool index", [{**good, "index": False}]),
                               ("conflict", [good, {**good, "index": 1, "verdict": "refuted"}]),
                               ("list evidence", [{**good, "evidence": [MARKER]}])):
            with self.subTest(label=label):
                result = self.check(body=body, title="Example", claims_text=text, verdicts=report_text(entries))
                self.assertFalse(result["ok"])
                self.assertTrue(any(p.startswith("claims-refuter report:") for p in result["problems"]), result["problems"])
                self.assertNotIn(MARKER, json.dumps(result))
        self.assertTrue(self.check(body=body, title="Example", claims_text=text, verdicts=report_text([good]))["ok"])

    def test_hook_denies_a_post_whose_verdict_list_is_malformed(self):
        body, text, entry = self.judged()
        path = self.post(body, text, name="note.md")
        Path(f"{path}.refuter.md").write_text(report_text([{"index": 0, "digest": [], "verdict": "upheld", "evidence": "x"}]))
        self.assertIn("claims-refuter report", self.hook(f"gh issue create --title Example --body-file {path}"))


class GhFormTests(Fixture):
    """Finding 3: built-in aliases are posts; a pr create dry run posts nothing."""

    def test_new_alias_is_gated_like_create(self):
        body = self.post("Only a note.\n")
        for group in ("issue", "pr"):
            with self.subTest(group=group):
                self.assertIn("claims file is missing", self.hook(f"gh {group} new --title Example --body-file {body}"))
                self.assertIn("version `1.2.3`", self.hook(f"gh {group} new --title Example --body 'Uses 1.2.3'"))

    def test_pr_create_dry_run_is_left_alone(self):
        self.assertIsNone(self.hook("gh pr create --dry-run --title Example --body 'Uses 1.2.3'"))
        self.assertIsNone(self.hook("gh pr create --title Example --body 'Uses 1.2.3' --dry-run=true"))
        self.assertIsNone(self.hook("gh pr create --dry-run=1 --title Example --body 'Uses 1.2.3'"))
        for command in ("gh pr create --dry-run=false --title Example --body 'Uses 1.2.3'",
                        "gh pr create --dry-run --dry-run=0 --title Example --body 'Uses 1.2.3'",
                        "gh pr create --dry-run --dry-run=F --title Example --body 'Uses 1.2.3'",
                        "gh pr create --label --dry-run --title Example --body 'Uses 1.2.3'",
                        "gh pr create --recover --dry-run --title Example --body 'Uses 1.2.3'",
                        "gh issue create --dry-run --title Example --body 'Uses 1.2.3'"):
            with self.subTest(command=command):
                self.assertIn("1.2.3", self.hook(command) or "")

    def test_help_is_no_post(self):
        for command in ("gh pr create --help", "gh pr create -h", "gh pr create --title Example --body 'Uses 1.2.3' -h"):
            with self.subTest(command=command):
                self.assertIsNone(self.hook(command))
        for command in ("gh pr create --body 'Uses 1.2.3' --title --help",
                        "gh pr create --title 'Uses 1.2.3' --body -h",
                        "gh pr create --title Example --body 'Uses 1.2.3' -- --help",
                        "gh pr create --title Example --body 'Uses 1.2.3' --help=false",
                        "gh pr create --title Example --body 'Uses 1.2.3' $FLAGS --help"):
            with self.subTest(command=command):
                self.assertTrue(self.hook(command))

    def test_bundled_value_flag_before_dry_run_is_a_post(self):
        body = self.post("Uses 1.2.3.\n", name="bundle.md")
        for command, says in (("gh pr create -dl --dry-run --title Example --body 'Uses 1.2.3'", "1.2.3"),
                              ("gh pr create -fl --dry-run --title Example --body 'Uses 1.2.3'", "1.2.3"),
                              ("gh pr create -dt --dry-run --body 'Uses 1.2.3'", "1.2.3"),
                              ("gh pr create -dz --dry-run --title Example --body 'Uses 1.2.3'", "1.2.3"),
                              ("gh pr create -db 'Uses 1.2.3' --title Example", "1.2.3"),
                              (f"gh pr create -dl --dry-run --title Example --body-file {body}", "claims file is missing")):
            with self.subTest(command=command):
                self.assertIn(says, self.hook(command) or "")
        for command in ("gh pr create -df --dry-run --title Example --body 'Uses 1.2.3'",
                        "gh pr create -dlbug --dry-run --title Example --body 'Uses 1.2.3'",
                        "gh pr create -a@me --dry-run --title Example --body 'Uses 1.2.3'"):
            with self.subTest(command=command):
                self.assertIsNone(self.hook(command))


    def test_a_body_in_a_short_flag_bundle_is_read_on_every_post(self):
        for command in ("gh pr review 3 -ab 'Uses 1.2.3'", "gh issue comment 12 -wb 'Uses 1.2.3'",
                        "gh pr comment 3 -wbUses-1.2.3", "gh issue create -wt 'Bump to 1.2.3' --body ok"):
            with self.subTest(command=command):
                self.assertIn("1.2.3", self.hook(command) or "")
        self.assertIsNone(self.hook("gh issue comment 12 -wb 'Looks good'"))


    def test_issue_edit_is_a_post(self):
        body = self.post("Uses 1.2.3.\n", name="edit.md")
        self.assertIn("claims file is missing", self.hook(f"gh issue edit 48 --body-file {body}") or "")
        self.assertIn("1.2.3", self.hook("gh issue edit 48 --body 'Uses 1.2.3'") or "")
        self.assertIsNone(self.hook("gh issue edit 48 --add-label bug"))


    def test_a_computed_or_title_only_title_is_checked(self):
        body = self.post("No facts here.\n", claims_text="NO CLAIMS\n", name="titled.md")
        for command in (f'gh issue create --title "$TITLE" --body-file {body}',
                        f'gh issue create --title "$(cat title.txt)" --body-file {body}'):
            with self.subTest(command=command):
                self.assertIn("title is computed", self.hook(command) or "")
        self.assertIn("9.9.9", self.hook("gh pr edit 3 --title 'Bump to 9.9.9'") or "")
        self.assertIsNone(self.hook("gh pr edit 3 --title 'Tidy the README'"))
        self.assertIsNone(self.hook(f"gh issue create --title 'Tidy the README' --body-file {body}"))


class PlaceTests(Fixture):
    """Finding 4: path:line citations to extensionless files are tokens; ordinary words are not."""

    def test_each_directory_and_filename_needs_a_letter(self):
        for path in (".github/CODEOWNERS:9", "a/b/c/Makefile:12", "docs/v1.2/README:3"):
            with self.subTest(path=path):
                self.assertEqual(self.tokens(path), [("path:line", path)])
        self.assertEqual(self.tokens("1/2:3 1/file:3 dir/2:3 example.com:8080"), [])

    def test_token_extraction_on_long_inputs(self):
        version = "1.2-" + "a" * 40_000 + "s"
        refs = [f"#{i}" for i in range(20_000)]
        cases = (
            ("version", version, [("version", version)]),
            ("path", "a/" + "b" * 39_998, []),
            ("prerelease dots", "1.2-a" + "." * 160_000 + "_", [("version", "1.2")]),
            ("issue references", " ".join(refs), [("#N", ref) for ref in refs]),
        )
        for name, text, expected in cases:
            with self.subTest(case=name):
                start = time.monotonic()
                actual = self.tokens(text)
                elapsed = time.monotonic() - start
                if name == "version":  # the output cuts a long token
                    [(kind, token)] = actual
                    self.assertTrue(kind == "version" and token.endswith("...") and version.startswith(token[:-3]), token)
                else:
                    self.assertEqual(actual, expected)
                self.assertLess(elapsed, 5)  # quadratic time would take minutes

    def test_extensionless_citations_need_a_claim(self):
        for body, quote in (("See Makefile:2 for the build.\n", "QUOTE Makefile:2 || TEXT cargo build\n"),
                            ("Owners are in .github/CODEOWNERS:1.\n", "QUOTE .github/CODEOWNERS:1 || TEXT * @example-owner\n")):
            with self.subTest(body=body):
                result = self.check(body=body, title="", claims_text="NO CLAIMS\n")
                self.assertEqual([u["kind"] for u in result["uncovered"]], ["path:line"])
                self.assertTrue(self.check(body=body, title="", claims_text=quote)["ok"])

    def test_untracked_bare_words_with_a_number_are_not_tokens(self):
        for body in ("Ratio:3 and note:12 and localhost:8080.\n", "Build:2 passed.\n"):
            with self.subTest(body=body):
                self.assertEqual(self.check(body=body, title="", claims_text="NO CLAIMS\n")["uncovered"], [])

    def test_hook_refuses_an_inline_extensionless_citation(self):
        self.assertIn("path:line", self.hook("gh pr comment 3 --body 'see Makefile:2'"))
        self.assertIsNone(self.hook("gh pr comment 3 --body 'build:2 passed'"))


class TitleBindingTests(Fixture):
    """Finding 5: a verdict is bound to the title as well as the body and claim."""

    def test_changing_the_title_makes_the_verdict_stale(self):
        body, text = "Only a note.\n", "JUDGEMENT Release 1.2.3 is usable\n"
        [entry] = self.judgements(body, text, "Release 1.2.3 is usable")
        verdicts = report_text([{**entry, "verdict": "upheld", "evidence": "Makefile:1 shows it"}])
        self.assertTrue(self.check(body=body, title="Release 1.2.3 is usable", claims_text=text, verdicts=verdicts)["ok"])
        self.assertFalse(self.check(body=body, title="Release 1.2.3 is unusable", claims_text=text, verdicts=verdicts)["ok"])

    def test_cli_judgements_take_the_title(self):
        path = self.post("Only a note.\n", "JUDGEMENT The note is right\n")
        digests = [json.loads(self.tool("--judgements", "--title", title, path).stdout)[0]["digest"] for title in ("A", "B")]
        self.assertNotEqual(*digests)


class ProposedTests(Fixture):
    """Finding 6: one PROPOSED line waives exactly one token."""

    def test_proposed_with_trailing_text_is_refused(self):
        result = self.check(body="Uses 1.2.3; see src/db.rs:4.\n", title="",
                            claims_text="PROPOSED 2.3.4 from 1.2.3 per src/db.rs:4\n")
        self.assertFalse(result["ok"])
        self.assertIn("PROPOSED", "\n".join(result["problems"]))
        self.assertEqual({u["token"] for u in result["uncovered"]}, {"1.2.3", "src/db.rs:4"})

    def test_proposed_with_one_token_covers_only_it(self):
        self.assertTrue(self.check(body="Upgrade to 2.3.4.\n", title="", claims_text="PROPOSED 2.3.4\n")["ok"])
        self.assertFalse(self.check(body="Upgrade to 2.3.4.\n", title="", claims_text="PROPOSED 2.3\n")["ok"])

    def test_attribution_model_versions_need_a_proposed_line(self):
        # leaving-pr-comments and file-pr tell authors to cover the model version this way.
        cases = (("> [!NOTE]\n> \U0001f916 **{} responding on behalf of example-user**\n\nLooks good.\n", "comment.md"),
                 ("Fixes the cache.\n\nCreated with {} in Example Harness.\n", "pr.md"))
        for model, token in (("Claude Opus 5.5", "5.5"), ("GPT-5.4", "5.4"), ("gpt-6.3-astra", "6.3-astra")):
            for template, name in cases:
                body = template.format(model)
                with self.subTest(model=model, name=name):
                    self.assertFalse(self.check(body=body, title="", claims_text="NO CLAIMS\n")["ok"])
                    self.assertTrue(self.check(body=body, title="", claims_text=f"PROPOSED {token}\n")["ok"])
                    path = self.post(body, "NO CLAIMS\n", name)
                    self.assertIn(token, self.hook(f"gh pr comment 3 --body-file {path}") or "")
                    self.post(body, f"PROPOSED {token}\n", name)
                    self.assertIsNone(self.hook(f"gh pr comment 3 --body-file {path}"))
        # The PROPOSED line covers only the model version, not another version beside it.
        body = "> [!NOTE]\n> \U0001f916 **GPT-5.4 responding on behalf of example-user**\n\nBumps serde to 1.0.211.\n"
        result = self.check(body=body, title="", claims_text="PROPOSED 5.4\n")
        self.assertEqual([u["token"] for u in result["uncovered"]], ["1.0.211"])


class LiteralBodyTests(Fixture):
    """Finding 7: a `$` the shell passes on literally is not a computed body."""

    def test_literal_dollar_text_is_allowed(self):
        heredoc = "gh pr create --title Example --body \"$(cat <<'EOF'\nMention $PATH here\nEOF\n)\""
        self.assertIsNone(self.hook(heredoc))
        self.assertIsNone(self.hook("gh issue comment 12 --body 'Mention $PATH here'"))
        self.assertIsNone(self.hook("gh issue comment 12 -F - <<< 'Mention $PATH here'"))

    def test_computed_bodies_and_facts_are_still_refused(self):
        for command, says in (("gh issue comment 12 --body \"Mention $PATH here\"", "computed"),
                              ("bash -c 'gh pr comment 3 --body \"$X\"'", "computed"),
                              ("gh issue comment 12 --body 'cost $5 in 1.2.3'", "1.2.3"),
                              ("gh pr create --title Example --body \"$(cat <<'EOF'\nUses 1.2.3 and $PATH\nEOF\n)\"", "1.2.3"),
                              ("gh pr create --title Example --body \"$(cat <<EOF\nMention $PATH\nEOF\n)\"", "computed"),
                              ("gh issue comment 12 --body \"$(cat <<'EOF'\nok\nEOF\n) $X\"", "computed")):
            with self.subTest(command=command):
                self.assertIn(says, self.hook(command) or "")

    def test_outer_shell_expansion_in_sh_c_is_computed(self):
        for command, says in (("""bash -c "gh pr comment 3 --body '$X'" """, "computed"),
                              ("""bash -c "gh pr comment 3 --body '$(cat draft.md)'" """, "computed"),
                              ("""sh -c "gh issue comment 12 --body '`cat draft.md`'" """, "computed"),
                              ("""bash -c "gh pr comment 3 --body 'in 2.1.0'" """, "2.1.0"),
                              ("bash -c \"gh pr comment 3 --body \\\"$(cat <<'EOF'\n$(cat draft.md)\nEOF\n)\\\"\"", "can't read the body file"),
                              ("bash -c \"gh pr comment 3 --body \\\"\\$(cat <<'EOF'\n$X\nEOF\n)\\\"\"", "computed"),
                              ("bash -c \"gh issue comment 12 -F - <<'EOF'\n$X\nEOF\"", "computed")):
            with self.subTest(command=command):
                self.assertIn(says, self.hook(command.strip()) or "")
        self.assertIsNone(self.hook(r"""bash -c 'gh pr comment 3 --body '\''Mention $PATH here'\'''"""))


class DiagnosticTests(Fixture):
    """Finding 8: failures print fixed text, never the claim text, command, child output or file names."""

    def test_failures_do_not_echo_user_input(self):
        text = (f"CLAIM {MARKER} || CHECK git grep -q {MARKER} -- Cargo.toml\n"
                f"QUOTE {MARKER}.md:1 || TEXT {MARKER}\n"
                f"not a claim {MARKER}\n"
                f"CLAIM {MARKER} || CHECK touch {MARKER}\n")
        post = {"body": f"see https://example.com/a?token={MARKER}#{MARKER}\n", "title": "", "claims_text": text}
        result, said = self.check(**post), self.describe(**post)
        self.assertFalse(result["ok"])
        self.assertNotIn(MARKER, said)
        self.assertNotIn(MARKER, json.dumps(result))
        self.assertIn("uncovered url `https://example.com/a`", said)

    def test_child_output_is_not_echoed(self):
        post = {"body": "x\n", "title": "", "claims_text": f"CLAIM x || CHECK git rev-parse --verify {MARKER}\n"}
        result = self.check(**post)
        self.assertFalse(result["ok"])
        self.assertNotIn(MARKER, json.dumps(result) + self.describe(**post))

    def test_hook_does_not_echo_file_names(self):
        body = self.post("Only a note.\n", name=f"{MARKER}.md")
        reason = self.hook(f"gh issue create --title Example --body-file {body}")
        self.assertIn("claims file is missing", reason)
        self.assertNotIn(MARKER, reason)


class ReadInRepoTests(Fixture):
    """A QUOTE reads files of the repository only."""

    def test_paths_outside_the_repo_are_never_read(self):
        outside = self.repo.parent / "outside.txt"
        outside.write_text("secret outside text\n")
        os.symlink(outside, self.repo / "link.txt")
        (self.repo / "dir").mkdir()
        (self.repo / "code.py").write_text("ok = True\n")
        for path in ("../outside.txt", str(outside), "link.txt", "dir/../../outside.txt",
                     "dir", "code.py\0", "", "./../outside.txt"):
            with self.subTest(path=path):
                result = self.check(body="x\n", title="", claims_text=f"QUOTE {path}:1 || TEXT secret outside text\n")
                self.assertFalse(result["ok"])
                self.assertNotIn("secret", json.dumps(result))
        self.assertTrue(self.check(body="x\n", title="", claims_text="QUOTE code.py:1 || TEXT ok = True\n")["ok"])


class RefuterReportTests(Fixture):
    def run_report(self, entries):
        report = self.scratch / "refuter.md"
        verdicts = "```json\n" + json.dumps(entries) + "\n```" if entries is not None else "no list"
        report.write_text(f"# Claims refuter report: t\n\n**Status:** COMPLETE\n\n## 1. Verdicts\n\n{verdicts}\n\n## 2. Gaps\n\n- none\n")
        result = subprocess.run([*TOOL, "check-report", "claims-refuter", report], cwd=self.repo,
                                capture_output=True, text=True)
        return result.returncode, result.stdout

    def test_check_report_accepts_upheld_and_rejects_refuted_or_missing(self):
        upheld = {"index": 0, "digest": "0123456789abcdef", "verdict": "upheld", "evidence": "src/db.rs:4 shows it"}
        self.assertEqual(self.run_report([upheld])[0], 0)
        for label, entries, says in (
                ("refuted", [{**upheld, "verdict": "refuted"}], "refuted"),
                ("missing verdict", [{k: v for k, v in upheld.items() if k != "verdict"}], "verdict isn't upheld"),
                ("no digest", [{k: v for k, v in upheld.items() if k != "digest"}], "no claim digest"),
                ("array digest", [{**upheld, "digest": []}], "no claim digest"),
                ("conflict", [upheld, {**upheld, "index": 1, "verdict": "refuted"}], "conflicts"),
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
        self.assertIn("claims file is missing", self.hook(command))
        wrong = BODY.replace("rusqlite 0.32.1", "rusqlite 0.32.2")
        self.post(wrong, CLAIMS.replace("0.32.1", "0.32.2"))
        self.assertIn("claims line 2: CHECK (git grep) did not pass: exit 1", self.hook(command))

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


class RegistrationTests(unittest.TestCase):
    def test_hook_is_registered_on_every_tool_with_a_long_timeout(self):
        entries = json.loads((PLUGIN / "hooks/hooks.json").read_text(encoding="utf-8"))["hooks"]["PreToolUse"]
        [hook] = [h for e in entries if e.get("matcher") == "*" for h in e["hooks"] if "byte-stack-hook" in h["command"]]
        self.assertGreaterEqual(hook["timeout"], BUDGET + 30)  # a killed hook would let the post through


if __name__ == "__main__":
    unittest.main()
