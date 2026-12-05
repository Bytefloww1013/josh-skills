#!/usr/bin/env python3
"""Check the claims file of an issue, PR or comment body before it is posted.

Usage: check_claims.py [--repo DIR] [--title TEXT] [--claims FILE] [--verdicts FILE] [--json] BODY
       check_claims.py --judgements [--claims FILE] BODY

BODY is the body file. Its claims file is BODY.claims unless --claims names another, and the claims-refuter report for its
JUDGEMENT lines is BODY.refuter.md unless --verdicts names another. One claim per line (blank lines are skipped):

  CLAIM <text> || CHECK <command>   the command runs in the checkout and must exit 0
  QUOTE <path>:<line> || TEXT <text> the text is in that repo file word for word, starting on that line
  JUDGEMENT <text>                  no command proves it: an upheld claims-refuter verdict must match it
  PROPOSED <token>                  a target, not a fact (for example the version an upgrade moves to)
  NO CLAIMS                         alone in the file: the post carries no checkable token

A CHECK is one command with arguments, run without a shell, stdin closed, from the checkout's top level, with a timeout
(CLAIMS_CHECK_TIMEOUT seconds, default 30) inside a total budget (--budget, default 240). It may not hold a pipe, list,
redirection or substitution. Every URL, #N, RUSTSEC/CVE/GHSA id, version, commit SHA and path:line in the title or body
must appear as the same whole token on some claim line, and every claim must pass. --judgements prints the JUDGEMENT lines with the digest a
claims-refuter verdict must carry, as JSON for the refuter brief's CLAIMS value.

Exit 0 when every claim passes and covers the text, 1 when one does not, 2 on bad usage or an unreadable body or claims
file. Needs: python3 3.9+ (standard library only).
"""
import argparse
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path

sys.dont_write_bytecode = True

CHECK_TIMEOUT = 30
BUDGET = 240

# Covered token kinds, in the order they are found; each found token is masked so a later kind can't match inside it.
URL = re.compile(r"https?://[^\s<>()\[\]{}\"'`]+")
PLACE = re.compile(r"(?<![\w./-])([\w./-]*[\w-]\.([A-Za-z]\w*)):(\d+)\b")
ADVISORY = re.compile(r"\b(?:RUSTSEC-\d{4}-\d{4}|CVE-\d{4}-\d{4,}|GHSA(?:-[0-9a-z]{4}){3})\b", re.I)
VERSION = re.compile(r"(?<![\w.])v?\d+(?:\.\d+)+(?:-[0-9A-Za-z][0-9A-Za-z.]*)?(?![\w.]*\w)")
SHA = re.compile(r"(?<![\w-])(?=[0-9a-f]*\d)(?=[0-9a-f]*[a-f])[0-9a-f]{7,40}(?![\w-])")
ISSUE_REF = re.compile(r"(?<![\w&#/])#\d+\b")
CROSS_REF = re.compile(r"(?<![\w./-])[\w.-]+/[\w.-]+#\d+\b")  # owner/repo#N
# host:port is not a path:line.
HOST_SUFFIXES = frozenset({"com", "org", "net", "io", "dev", "app", "ai", "local", "localhost", "internal", "lan"})

INLINE_KINDS = ("url", "path:line", "advisory", "version", "sha")
FILE_KINDS = INLINE_KINDS + ("#N",)

OPERATORS = frozenset("|&;<>()")
LINE = re.compile(r"^(CLAIM|QUOTE|JUDGEMENT|PROPOSED)\s+(.*)$")
QUOTE_AT = re.compile(r"^(\S+):(\d+)$")


def tokens(text, kinds=FILE_KINDS):
    """[(kind, token)] for each covered fact in `text`, in kind order, each once."""
    found, text = [], text or ""

    def take(kind, pattern, keep=lambda m: True, group=0):
        nonlocal text
        for m in list(pattern.finditer(text)):
            if not keep(m):
                continue
            token = m.group(group).rstrip(".,;:!?") if kind == "url" else m.group(group)
            if kind in kinds and (kind, token) not in found:
                found.append((kind, token))
            text = text[:m.start()] + " " * (m.end() - m.start()) + text[m.end():]

    take("url", URL)
    take("path:line", PLACE, lambda m: "/" in m.group(1) or m.group(2).lower() not in HOST_SUFFIXES)
    take("advisory", ADVISORY)
    take("version", VERSION, lambda m: not re.match(r":\d", text[m.end():m.end() + 2]))  # not host:port
    take("sha", SHA)
    take("#N", CROSS_REF)
    take("#N", ISSUE_REF)
    return found


# --- The quote rule: copies of squash, quote_found and read_in_repo from byte-docs-review's docs_common.py. bmode is
# installed without that skill, so it can't import them; tests/test_byte_stack_claims.py checks the copies match. ---

def squash(text):
    """`text` with each run of whitespace as one space, and no space at the ends."""
    return re.sub(r"\s+", " ", text).strip()


def quote_found(quote, text):
    """Whether `quote` ({"line", "quote"}) is in `text` word for word, starting on its stated line.

    The quote may start part-way through its line and run on over later lines, however the quote itself wraps.
    An empty quote is found nowhere, since every line would hold it.
    """
    wanted = squash(quote.get("quote", ""))
    line = quote.get("line")
    if not wanted or not isinstance(line, int) or isinstance(line, bool) or line < 1:
        return False
    lines = text.split("\n")
    if line > len(lines):
        return False
    start = len(squash(lines[line - 1]))
    window = ""
    i = line - 1
    while i < len(lines) and len(window) < start + 1 + len(wanted):
        window = squash(window + "\n" + lines[i])
        i += 1
    at = window.find(wanted)
    return 0 <= at < start


def read_in_repo(root, file):
    """The text of repo path `file`, or None when it is missing, absolute, outside the repo or not a regular file."""
    if not isinstance(file, str) or not file or "\0" in file:
        return None
    rel = Path(file)
    if rel.is_absolute() or rel.drive:
        return None
    try:
        target = (root / rel).resolve()
    except (OSError, RuntimeError):
        return None
    if target != root and root not in target.parents:
        return None
    if not target.is_file():
        return None
    try:
        return target.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None

# --- end of the quote rule copies ---


def repo_root(start):
    """The git top level above `start`, or `start` itself outside git."""
    try:
        out = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=start, capture_output=True, text=True,
                             stdin=subprocess.DEVNULL, check=True).stdout.strip()
    except (subprocess.CalledProcessError, OSError):
        out = ""
    return Path(out or start).resolve()


def digest(body, claim):
    """What binds a claims-refuter verdict to this body and claim: an edit to either one makes the verdict stale."""
    return hashlib.sha256(f"{body}\0{claim}".encode("utf-8")).hexdigest()[:16]


def parse_claims(text):
    """(claims, problems): each claim a dict with kind and text, plus command, path, line and quote where they apply."""
    claims, problems = [], []
    lines = [(n, line.strip()) for n, line in enumerate(text.splitlines(), 1) if line.strip()]
    if [line for _, line in lines] == ["NO CLAIMS"]:
        return [], []
    for n, line in lines:
        m = LINE.match(line)
        if line == "NO CLAIMS":
            problems.append(f"claims line {n}: NO CLAIMS must be the file's only line")
            continue
        if not m or not m.group(2).strip():
            problems.append(f"claims line {n}: not CLAIM, QUOTE, JUDGEMENT, PROPOSED or NO CLAIMS: {line[:80]}")
            continue
        kind, rest = m.group(1), m.group(2).strip()
        claim = {"kind": kind, "line": n, "text": rest, "source": line}
        if kind == "CLAIM":
            text_part, sep, command = rest.partition(" || CHECK ")
            if not sep or not text_part.strip() or not command.strip():
                problems.append(f"claims line {n}: CLAIM needs `CLAIM <text> || CHECK <command>`")
                continue
            claim.update(text=text_part.strip(), command=command.strip())
        elif kind == "QUOTE":
            place, sep, quote = rest.partition(" || TEXT ")
            at = QUOTE_AT.match(place.strip())
            if not sep or not at or not quote.strip():
                problems.append(f"claims line {n}: QUOTE needs `QUOTE <path>:<line> || TEXT <exact text>`")
                continue
            claim.update(text=place.strip(), path=at.group(1), at=int(at.group(2)), quote=quote.strip())
        claims.append(claim)
    return claims, problems


def check_argv(command):
    """The argv of a CHECK, or the reason it can't run: one command, no shell operators or substitutions."""
    if "$(" in command or "`" in command or "\n" in command:
        return None, "a CHECK can't hold a substitution or a line break"
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        words = list(lexer)
    except ValueError as e:
        return None, f"a CHECK must parse as shell words ({e})"
    if not words:
        return None, "empty CHECK"
    if any(w and set(w) <= OPERATORS for w in words):
        return None, "a CHECK is one command: no pipe, list or redirection"
    return shlex.split(command), None


def run_check(command, cwd, timeout):
    """None when the command exits 0, else why it did not pass."""
    argv, problem = check_argv(command)
    if problem:
        return problem
    try:
        done = subprocess.run(argv, cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                              errors="replace", timeout=timeout)
    except subprocess.TimeoutExpired:
        return f"timed out after {timeout:.0f}s"
    except OSError as e:
        return f"could not run: {e.strerror or e}"
    if done.returncode == 0:
        return None
    last = (done.stderr.strip() or done.stdout.strip()).splitlines()[-1:] or [""]
    return f"exit {done.returncode}" + (f": {last[0][:160]}" if last[0] else "")


def read_verdicts(text):
    """The refuter report's ```json verdict list, or the reason it has none."""
    block = re.search(r"```json\n(.*?)\n```", text or "", re.S)
    if not block:
        return "no ```json verdict list"
    try:
        entries = json.loads(block.group(1))
    except json.JSONDecodeError as e:
        return f"the verdict list isn't JSON: {e}"
    return entries if isinstance(entries, list) else "the verdict list isn't a JSON list"


def refuter_problems(entries):
    """Problems with a claims-refuter verdict list; check-report.py uses this for the claims-refuter role.

    Each entry needs its index, the claim's digest, an `upheld` verdict and evidence. A `refuted` verdict is a problem:
    that claim can't be posted.
    """
    if isinstance(entries, str):
        return [entries]
    if not entries:
        return ["the verdict list is empty"]
    problems = []
    for n, e in enumerate(entries):
        if not isinstance(e, dict) or e.get("index") != n:
            problems.append(f"entry {n}: index isn't {n}")
        elif not isinstance(e.get("digest"), str) or not e["digest"]:
            problems.append(f"entry {n}: no claim digest")
        elif e.get("verdict") == "refuted":
            problems.append(f"entry {n}: refuted: {str(e.get('evidence', ''))[:160]}")
        elif e.get("verdict") != "upheld":
            problems.append(f"entry {n}: verdict isn't upheld or refuted")
        elif not str(e.get("evidence", "")).strip():
            problems.append(f"entry {n}: no evidence")
    return problems


def check(body, title, claims_text, root, verdicts_text=None, budget=BUDGET, timeout=None):
    """The check result: {"ok", "claims": [{"line", "kind", "text", "ok", "why"}], "uncovered", "problems"}."""
    if not timeout:
        try:
            timeout = float(os.environ.get("CLAIMS_CHECK_TIMEOUT") or CHECK_TIMEOUT)
        except ValueError:
            timeout = CHECK_TIMEOUT
        timeout = timeout if timeout > 0 else CHECK_TIMEOUT
    claims, problems = parse_claims(claims_text)
    upheld = set()
    if any(c["kind"] == "JUDGEMENT" for c in claims) and verdicts_text is not None:
        entries = read_verdicts(verdicts_text)
        if isinstance(entries, str):
            problems.append(f"claims-refuter report: {entries}")
        else:
            upheld = {e.get("digest") for e in entries if isinstance(e, dict) and e.get("verdict") == "upheld"
                      and str(e.get("evidence", "")).strip()}
    deadline = time.monotonic() + budget
    results = []
    for c in claims:
        why = None
        if c["kind"] == "CLAIM":
            left = deadline - time.monotonic()
            why = "the checks' time budget ran out" if left <= 1 else run_check(c["command"], root, min(timeout, left))
        elif c["kind"] == "QUOTE":
            text = read_in_repo(root, c["path"])
            if text is None:
                why = f"{c['path']} is not a readable file in the checkout"
            elif not quote_found({"line": c["at"], "quote": c["quote"]}, text):
                why = f"the text is not at {c['path']}:{c['at']}"
        elif c["kind"] == "JUDGEMENT":
            if digest(body, c["text"]) not in upheld:
                why = "no upheld claims-refuter verdict for this body and claim"
        results.append({"line": c["line"], "kind": c["kind"], "text": c["text"], "command": c.get("command"),
                        "ok": why is None, "why": why})
    # A token is covered only by the same whole token on a claim line: 1.0.21 is not covered by 1.0.210.
    covered = {token for c in claims for _, token in tokens(c["source"])}
    uncovered = [{"kind": kind, "token": token} for kind, token in tokens(f"{title or ''}\n{body}") if token not in covered]
    ok = not problems and not uncovered and all(r["ok"] for r in results)
    return {"ok": ok, "claims": results, "uncovered": uncovered, "problems": problems}


def judgements(body, claims_text):
    claims, _ = parse_claims(claims_text)
    return [{"index": n, "claim": c["text"], "digest": digest(body, c["text"])}
            for n, c in enumerate(c for c in claims if c["kind"] == "JUDGEMENT")]


def describe(result, limit=8):
    """Plain-text lines naming each failure: the claim and the command that did not pass, or the uncovered token."""
    lines = list(result["problems"])
    for r in result["claims"]:
        if not r["ok"]:
            what = f"`{r['command']}`" if r["command"] else r["kind"]
            lines.append(f"claims line {r['line']} ({r['text'][:100]}): {what} did not pass: {r['why']}")
    for u in result["uncovered"]:
        lines.append(f"uncovered {u['kind']} `{u['token']}`: add a claim line that names it, or PROPOSED for a target")
    return lines[:limit] + ([f"and {len(lines) - limit} more"] if len(lines) > limit else [])


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0], formatter_class=argparse.RawDescriptionHelpFormatter,
                                epilog=__doc__.split("\n", 1)[1])
    p.add_argument("body", help="the body file")
    p.add_argument("--repo", default=".", help="a folder inside the checkout the claims cite (default: here)")
    p.add_argument("--title", default="", help="the post's title, checked for coverage with the body")
    p.add_argument("--claims", help="the claims file (default: BODY.claims)")
    p.add_argument("--verdicts", help="the claims-refuter report (default: BODY.refuter.md)")
    p.add_argument("--budget", type=float, default=BUDGET, help="seconds for all CHECKs together")
    p.add_argument("--json", action="store_true", help="print the result as JSON")
    p.add_argument("--judgements", action="store_true", help="print the JUDGEMENT lines with their digests and exit")
    a = p.parse_args(argv)
    claims_path = Path(a.claims or f"{a.body}.claims")
    try:
        body = Path(a.body).read_text(encoding="utf-8")
        claims_text = claims_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as e:
        print(f"check_claims: can't read {getattr(e, 'filename', None) or claims_path}", file=sys.stderr)
        return 2
    if a.judgements:
        print(json.dumps(judgements(body, claims_text), indent=2, ensure_ascii=False))
        return 0
    verdicts_path = Path(a.verdicts or f"{a.body}.refuter.md")
    try:
        verdicts_text = verdicts_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        verdicts_text = None
    result = check(body, a.title, claims_text, repo_root(a.repo), verdicts_text, a.budget)
    if a.json:
        print(json.dumps(result, indent=2, ensure_ascii=False))
    else:
        for line in describe(result, limit=1000):
            print(f"- {line}")
        print("PASS" if result["ok"] else "FAIL")
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
