#!/usr/bin/env python3
"""Self-check for byte-stack's claims-guard.py.

Usage: python3 check-claims-guard.py [HOOK]

Builds a temporary git checkout and feeds the hook PreToolUse Bash payloads. Verifies:
- --body-file: deny with no claims file, a failing CHECK or a shifted QUOTE; allow with passing claims, also after
  `cd <checkout> &&`, as --body-file=<file>, -F<file> and --body "$(cat <file>)"
- inline --body, -b, a quoted heredoc in "$(cat <<'EOF' ...)" and -F - with a heredoc: deny a version, path:line or URL,
  allow plain text and #N; deny a body the shell computes ($VAR, another command's output)
- inside sh -c the same post is checked; gh issue view, rg and echo mentioning gh posts are left alone
- CLAIMS_GUARD=0 allows; malformed input, an unparseable command and a hook without check_claims.py exit 0 silently
Unit tests of check_claims.py and the replay fixture are in tests/test_byte_stack_claims.py; hook registration is checked
by tests/test_byte_stack_distribution.py. No CHECK here uses the network.
"""
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

if sys.argv[1:2] in (["-h"], ["--help"]):
    sys.exit(print(__doc__.strip()))

HOOK = Path(sys.argv[1] if len(sys.argv) > 1 else Path(__file__).with_name("claims-guard.py")).resolve()
failed = 0


def check(label, ok, detail=""):
    global failed
    failed += not ok
    print(f"{'PASS' if ok else 'FAIL'}: {label}" + ("" if ok else f" ({detail})"))


def invoke(hook, command, cwd, env=None, raw=None):
    payload = raw if raw is not None else json.dumps(
        {"hook_event_name": "PreToolUse", "tool_name": "Bash", "session_id": "s", "cwd": str(cwd), "tool_input": {"command": command}})
    base = {k: v for k, v in os.environ.items() if k not in ("CLAIMS_GUARD", "CLAIMS_CHECK_TIMEOUT")}
    proc = subprocess.run([sys.executable, str(hook)], input=payload, capture_output=True, text=True, timeout=60,
                          env={**base, **(env or {})})
    reason = None
    if proc.stdout:
        try:
            out = json.loads(proc.stdout)["hookSpecificOutput"]
            reason = out["permissionDecisionReason"] if out.get("permissionDecision") == "deny" else None
        except (ValueError, KeyError, TypeError):
            reason = f"unreadable output: {proc.stdout!r}"
    return proc.returncode, reason, proc.stdout


def main():
    with tempfile.TemporaryDirectory(prefix="claims-guard-check-") as tmp_str:
        tmp = Path(tmp_str)
        repo = tmp / "checkout"
        (repo / "src").mkdir(parents=True)
        (repo / "src/lib.rs").write_text("pub fn f() {}\npub const V: &str = \"2.1.0\";\n", encoding="utf-8")
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        body = tmp / "post.md"
        body.write_text("Ships 2.1.0, set at src/lib.rs:2.\n", encoding="utf-8")
        claims = Path(f"{body}.claims")
        good = ("CLAIM version 2.1.0 || CHECK git grep -q --untracked -F 2.1.0 -- src/lib.rs\n"
                "QUOTE src/lib.rs:2 || TEXT pub const V: &str = \"2.1.0\";\n")

        def run(command, cwd=repo, **kw):
            return invoke(HOOK, command, cwd, **kw)

        def expect(label, command, deny, says="", cwd=repo, **kw):
            rc, reason, out = run(command, cwd=cwd, **kw)
            ok = rc == 0 and (reason is not None) == deny and (not says or says in (reason or ""))
            check(label, ok, f"rc={rc} reason={reason!r} out={out[:200]!r}")

        post = f"gh issue create --title 'Release' --body-file {body}"
        expect("body file without claims is denied", post, True, "claims file is missing")
        claims.write_text(good.replace("-F 2.1.0", "-F 2.1.9"), encoding="utf-8")
        expect("failing CHECK is denied and named", post, True, "claims line 1: CHECK (git grep) did not pass: exit 1")
        claims.write_text(good.replace("src/lib.rs:2 ||", "src/lib.rs:1 ||"), encoding="utf-8")
        expect("shifted QUOTE is denied", post, True, "claims line 2: QUOTE did not pass")
        claims.write_text(good, encoding="utf-8")
        expect("passing claims are allowed", post, False)
        expect("uncovered title token is denied", post.replace("'Release'", "'Release, see #4'"), True, "uncovered #N `#4`")
        expect("relative body file after cd is allowed", f"cd {repo} && gh pr create -t x --body-file=../post.md", False, cwd="/")
        expect("relative body file resolves against the cd", f"cd {repo} && gh pr create -t x --body-file=post.md", True,
               "can't read the body file", cwd=tmp)
        expect("-F<file> is checked", f"gh pr edit 3 -F{body}", False)
        expect("--body \"$(cat <file>)\" is checked like a body file", f"gh pr comment 3 --body \"$(cat {body})\"", False)
        claims.unlink()
        expect("--body \"$(cat <file>)\" without claims is denied", f"gh pr comment 3 --body \"$(cat {body})\"", True, "claims file is missing")

        expect("inline version is denied", "gh pr comment 3 --body 'Fixed in 2.1.0'", True, "version `2.1.0`")
        expect("inline -b path:line is denied", "gh issue comment 3 -b 'see src/lib.rs:2'", True, "path:line")
        expect("inline --body= URL is denied", "gh pr review 3 --comment --body='docs at https://example.com/x'", True, "url")
        expect("inline plain text and #N are allowed", "gh pr comment 3 --body 'Thanks, done in #4.'", False)
        heredoc = "gh pr create --title t --body \"$(cat <<'EOF'\n## Summary\nIt's \"done\" {}\nEOF\n)\""
        expect("quoted heredoc body with a version is denied", heredoc.format("in 2.1.0"), True, "2.1.0")
        expect("quoted heredoc body without facts is allowed", heredoc.format("now"), False)
        expect("-F - heredoc with a URL is denied", "gh issue comment 3 -F - <<'EOF'\nhttps://example.com\nEOF", True, "url")
        expect("-F - heredoc without facts is allowed", "gh issue comment 3 -F - <<'EOF'\nthanks\nEOF", False)
        expect("$VAR body is denied", "gh pr create --title t --body \"$BODY\"", True, "computed by the shell")
        # Keep successful stdout stable for the perf suite's digest.
        for prefix, option, kind, value in (
            ("", "--body-file", "a literal path", "$R/body.md"),
            ("R=/abs/path; ", "--body-file", "a literal path", "$R/body.md"),
            ("", "--body-file", "a literal path", "${R}/b.md"),
            ("", "--body-file", "a literal path", "$(pwd)/b.md"),
            ("", "--body-file", "a literal path", "`pwd`/b.md"),
            ("", "--title", "literal text", "$T"),
        ):
            rc, reason, out = run(f'{prefix}gh issue create {option} "{value}"')
            if not (rc == 0 and reason and f"{option} requires {kind}" in reason
                    and "can't read a shell variable or command substitution" in reason
                    and value not in reason and "plugins/cache/" not in reason
                    and not re.search(r"(?<![\w.>-])/", reason)
                    and '"<bmode directory>/scripts/assets.py" resolve references claims.md' in reason
                    and '"<bmode directory>/scripts/assets.py" resolve scripts check_claims.py' in reason
                    and "--body-file <literal path>" in reason):
                check(f"{prefix}{option} {value} needs portable recovery instructions", False,
                      f"rc={rc} reason={reason!r} out={out[:200]!r}")
        expect("piped -F - is denied", "printf 'x' | gh issue comment 3 -F -", True, "standard input")
        expect("sh -c post is checked", "bash -c \"gh pr comment 3 --body 'in 2.1.0'\"", True, "2.1.0")
        expect("env-prefixed post is checked", "GH_REPO=a/b gh pr comment 3 --body 'in 2.1.0'", True, "2.1.0")

        expect("gh issue view is left alone", "gh issue view 3 --comments", False)
        expect("posts with no body are left alone", "gh pr review 3 --approve && gh pr create --fill", False)
        expect("rg and echo that mention gh posts are left alone",
               "rg -n \"gh pr create --body 2.1.0\" . ; echo gh issue comment 3 --body 2.1.0", False)
        expect("CLAIMS_GUARD=0 allows", "gh pr comment 3 --body 'Fixed in 2.1.0'", False, env={"CLAIMS_GUARD": "0"})
        for label, raw in (("empty", ""), ("not JSON", "{"), ("a list", "[]"), ("no tool_input", json.dumps(
                {"hook_event_name": "PreToolUse", "tool_name": "Bash"}))):
            rc, reason, out = invoke(HOOK, "", repo, raw=raw)
            check(f"malformed input ({label}) exits 0 silently", rc == 0 and out == "", f"rc={rc} out={out!r}")
        expect("an unparseable command is left alone", "gh pr comment 3 --body 'in 2.1.0", False)

        lone = tmp / "lone" / "hooks"
        lone.mkdir(parents=True)
        shutil.copy2(HOOK, lone / HOOK.name)
        rc, reason, out = invoke(lone / HOOK.name, "gh pr comment 3 --body 'in 2.1.0'", repo)
        check("hook without check_claims.py fails open (exit 0, no output)", rc == 0 and out == "", repr(out))

    print(f"RESULT: {'PASS' if not failed else f'FAIL ({failed} failed)'}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
