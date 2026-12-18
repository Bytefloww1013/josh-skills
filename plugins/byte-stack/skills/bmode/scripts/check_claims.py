#!/usr/bin/env python3
"""Check the claims file of an issue, PR or comment body before it is posted.

Usage: check_claims.py [--repo DIR] [--title TEXT] [--claims FILE] [--verdicts FILE] [--json] BODY
       check_claims.py --judgements [--title TEXT] [--claims FILE] BODY

BODY is the body file. Its claims file is BODY.claims unless --claims names another, and the claims-refuter report for its
JUDGEMENT lines is BODY.refuter.md unless --verdicts names another. One claim per line (blank lines are skipped):

  CLAIM <text> || CHECK <command>   the command runs in the checkout and must exit 0
  QUOTE <path>:<line> || TEXT <text> the text is in that repo file word for word, starting on that line
  JUDGEMENT <text>                  no command proves it: an upheld claims-refuter verdict must match it
  PROPOSED <token>                  one covered token that is a target, not a fact (the version an upgrade moves to)
  NO CLAIMS                         alone in the file: the post carries no checkable token

A CHECK is one of the read-only forms in FORMS below (git grep, rg, gh api GET and so on), with only the flags its form
lists. Every CHECK in the file is checked against FORMS before any runs; one that isn't an allowed form fails the file and
nothing runs. A CHECK runs without a shell, from the checkout's top level, with stdin closed, a minimal environment, the
executable found on a fixed system PATH, a timeout (CLAIMS_CHECK_TIMEOUT seconds, default 30) and a total budget (--budget,
default 240). Every URL, #N, RUSTSEC/CVE/GHSA id, version, commit SHA and path:line in the title or body must appear as the
same whole token on some claim line, and every claim must pass. --judgements prints the JUDGEMENT lines with the digest a
claims-refuter verdict must carry, as JSON for the refuter brief's CLAIMS value. Failures name the claim line, its kind
and the form, never the claim's text, command or output.

Exit 0 when every claim passes and covers the text, 1 when one does not, 2 on bad usage or an unreadable body or claims
file. Needs: python3 3.9+ (standard library only).
"""
import argparse
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

sys.dont_write_bytecode = True

CHECK_TIMEOUT = 30
BUDGET = 240

# Covered token kinds, in the order they are found; each found token is masked so a later kind can't match inside it.
URL = re.compile(r"https?://[^\s<>()\[\]{}\"'`]+")
PLACE = re.compile(r"(?<![\w./-])([\w./-]*[\w-]\.([A-Za-z]\w*)):(\d+)\b")
# An extensionless file with a directory, each part holding a letter: .github/CODEOWNERS:9.
PATH_PART = r"(?=[\w.-]*[A-Za-z])[\w.-]+"
DIR_PLACE = re.compile(rf"(?<![\w./-])(?:{PATH_PART}/)+{PATH_PART}:\d+\b")
# A bare extensionless name: a path:line only when the checkout tracks a file of that name (Makefile:8).
BARE_PLACE = re.compile(r"(?<![\w./-])([\w.-]+):\d+\b")
ADVISORY = re.compile(r"\b(?:RUSTSEC-\d{4}-\d{4}|CVE-\d{4}-\d{4,}|GHSA(?:-[0-9a-z]{4}){3})\b", re.I)
# Reserve two dots for ranges so an invalid endpoint cannot pass as punctuation.
UNIT_END = r"""(?:\Z|[\s,;:)\]}!?'"`‘’“”]|\.(?![\w.]))"""
# Percentages, times and byte counts can take a rate denominator.
RATE_UNIT = r"(?:%|[mu\u00b5\u03bcn]?s|[KMG]i?B)"
# Multipliers stand alone.
MULTIPLIER = r"[x×]"
# A unit follows a digit, possibly after one space. A prerelease can end in a letter or dot, so check any digit-hyphen.
MAY_HAVE_UNIT = re.compile(rf"\d(?:-| ?(?:{RATE_UNIT}|{MULTIPLIER}))")
# Only rate units allow a denominator.
UNIT_BODY = rf"(?:{RATE_UNIT}(?:/(?:s|ms|op|req|sec|call|iter))?|{MULTIPLIER})"
# The second endpoint needs its own unit, even for an integer.
RANGE_END = rf"(?:[-–]|\.\.)\d+(?:\.\d+)? ?{UNIT_BODY}"
# A unit or range must end at a measurement boundary.
UNIT = rf"{UNIT_BODY}(?:{RANGE_END})?{UNIT_END}"
# A prerelease consumes its dots. Never retry VERSION_END inside a run of dots.
VERSION_BODY = r"(?<![\w.])v?\d+(?:\.\d+)+(?:-[0-9A-Za-z][0-9A-Za-z.]*(?!\.))?"
# A word after any number of dots continues the identifier.
VERSION_END = r"(?!\.*\w)"
VERSION = re.compile(VERSION_BODY + VERSION_END)
# Compile the unit check only when needed. Try it first because a space or % also satisfies VERSION_END.
VERSION_WITH_UNIT = rf"{VERSION_BODY}(?:(?= ?(?P<unit>{UNIT}))|{VERSION_END})"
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
DIGEST = re.compile(r"[0-9a-f]{16}")

# The CHECK forms a claims file may use, keyed by their leading words; anything else is refused before anything runs.
# switches: flags with no value (short ones may be bundled, as in -qF). options: flags that take the next word, or
# --name=value. values: what an option's value must match. args: how many plain arguments, (least, most or None).
# arg: what each plain argument must match. LEAD: words put after the executable to switch off pagers and config.
REPO_NAME = re.compile(r"[\w.-]+/[\w.-]+")
FORMS = {
    ("git", "grep"): {"switches": "-q --quiet -F --fixed-strings -E --extended-regexp -P --perl-regexp -i --ignore-case "
                                  "-w --word-regexp -n --line-number -l --files-with-matches -c --count -I --untracked --cached",
                      "options": "-e", "args": (0, None)},
    ("git", "merge-base"): {"switches": "--is-ancestor", "args": (2, 2)},
    ("git", "cat-file"): {"switches": "-e -t -s", "args": (1, 1)},
    ("git", "ls-files"): {"switches": "--error-unmatch", "args": (1, None)},
    ("git", "rev-parse"): {"switches": "-q --quiet --verify", "args": (1, 1)},
    ("rg",): {"switches": "-q --quiet -F --fixed-strings -i --ignore-case -s --case-sensitive -w --word-regexp "
                          "-x --line-regexp -U --multiline --hidden -l --files-with-matches -c --count",
              "options": "-e --regexp -g --glob -t --type -m --max-count", "args": (0, None)},
    ("gh", "api"): {"switches": "--paginate", "options": "-q --jq -X --method", "args": (1, 1),
                    "values": {"-X": re.compile("GET"), "--method": re.compile("GET")},
                    "arg": re.compile(r"/?(?!graphql\b)[\w.~%{}/-]+(?:\?[\w.~%{}=&,+-]*)?")},
    ("gh", "issue", "view"): {"switches": "-c --comments", "options": "-R --repo --json -q --jq", "args": (1, 1),
                              "values": {"-R": REPO_NAME, "--repo": REPO_NAME}, "arg": re.compile(r"\d+")},
    ("gh", "pr", "view"): {"switches": "-c --comments", "options": "-R --repo --json -q --jq", "args": (1, 1),
                           "values": {"-R": REPO_NAME, "--repo": REPO_NAME}, "arg": re.compile(r"\d+")},
    ("gh", "release", "view"): {"options": "-R --repo --json -q --jq", "args": (1, 1),
                                "values": {"-R": REPO_NAME, "--repo": REPO_NAME}, "arg": re.compile(r"[\w.+-]+")},
    ("jq",): {"switches": "-e --exit-status -r --raw-output -c --compact-output -s --slurp", "args": (2, None)},
}
LEAD = {"git": ("--no-pager", "-c", "core.fsmonitor=false"), "rg": ("--no-config",)}
SAFE_PATH = os.pathsep.join(("/usr/bin", "/bin", "/usr/local/bin", "/opt/homebrew/bin"))
REFUSED = ("not an allowed CHECK form: use a form from the table in references/claims.md, a QUOTE, or a JUDGEMENT line "
           "with the claims refuter")
REFUSED_FLAG = "a flag or argument this CHECK form doesn't allow: " + REFUSED.split(": ", 1)[1]


def tokens(text, kinds=FILE_KINDS, names=frozenset()):
    """[(kind, token)] for each covered fact in `text`, in kind order, each once.

    `names` holds the checkout's tracked extensionless basenames (see place_names), so `Makefile:8` is a path:line.
    """
    found, text = {}, text or ""

    def take(kind, pattern, keep=lambda m: True, group=0):
        nonlocal text
        parts = []
        offset = 0
        for m in pattern.finditer(text):
            if not keep(m):
                continue
            token = m.group(group).rstrip(".,;:!?") if kind == "url" else m.group(group)
            if kind in kinds:
                found[kind, token] = None
            start, end = m.span()
            parts.append(text[offset:start])
            parts.append(" " * (end - start))
            offset = end
        if parts:
            parts.append(text[offset:])
            text = "".join(parts)

    def keep_version(m):
        # Only a bare two-part decimal can be a measurement.
        if m.lastgroup == "unit" and re.fullmatch(r"\d+\.\d+", m[0]):
            return False
        return not re.match(r":\d", text[m.end():m.end() + 2])  # not host:port

    take("url", URL)
    take("path:line", PLACE, lambda m: "/" in m.group(1) or m.group(2).lower() not in HOST_SUFFIXES)
    take("path:line", DIR_PLACE)
    take("path:line", BARE_PLACE, lambda m: m.group(1) in names)
    take("advisory", ADVISORY)
    version = re.compile(VERSION_WITH_UNIT) if MAY_HAVE_UNIT.search(text) else VERSION
    take("version", version, keep_version)
    take("sha", SHA)
    take("#N", CROSS_REF)
    take("#N", ISSUE_REF)
    return list(found)


def shown(kind, token):
    """A token as a diagnostic may print it: a URL without its user, query or fragment, and at most 80 characters."""
    if kind == "url":
        try:
            parts = urlsplit(token)
            token = f"{parts.scheme}://{parts.hostname or ''}{parts.path}"
        except ValueError:
            token = "a URL"
    token = "".join(ch for ch in token if ch.isprintable())
    return token if len(token) <= 80 else token[:77] + "..."


# --- The quote rule: squash, quote_found and read_in_repo. ---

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

# --- end of the quote rule ---


def own_git(args, cwd):
    """The stdout of a git command the checker runs itself, hardened like a git CHECK; raises when it fails."""
    git = shutil.which("git", path=SAFE_PATH)
    if not git:
        raise OSError("git is not installed on the system PATH")
    return subprocess.run([git, *LEAD["git"], *args], cwd=cwd, capture_output=True, stdin=subprocess.DEVNULL,
                          check=True, timeout=CHECK_TIMEOUT, env=check_env("git")).stdout.decode("utf-8", "replace")


def repo_root(start):
    """The git top level above `start`, or `start` itself outside git."""
    try:
        out = own_git(["rev-parse", "--show-toplevel"], start).strip()
    except (subprocess.SubprocessError, OSError):
        out = ""
    return Path(out or start).resolve()


def place_names(root):
    """The basenames of the checkout's tracked files that have no dotted extension, such as Makefile or CODEOWNERS."""
    try:
        out = own_git(["ls-files", "-z"], root)
    except (subprocess.SubprocessError, OSError):
        return frozenset()
    names = {name.rsplit("/", 1)[-1] for name in out.split("\0") if name}
    return frozenset(name for name in names if not PLACE.fullmatch(f"{name}:1"))


def digest(title, body, claim):
    """What binds a claims-refuter verdict to this title, body and claim: an edit to any of them makes the verdict stale."""
    return hashlib.sha256(json.dumps([title or "", body, claim]).encode("utf-8")).hexdigest()[:16]


def parse_claims(text, names=frozenset()):
    """(claims, problems): each claim a dict with kind and text, plus command, path, line, quote or token where they apply.

    Problems are fixed text that names the claims line, never its content.
    """
    claims, problems = [], []
    lines = [(n, line.strip()) for n, line in enumerate(text.splitlines(), 1) if line.strip()]
    if not lines:
        return [], ["the claims file is empty: write NO CLAIMS when the title and body hold no checkable token"]
    if [line for _, line in lines] == ["NO CLAIMS"]:
        return [], []
    for n, line in lines:
        m = LINE.match(line)
        if line == "NO CLAIMS":
            problems.append(f"claims line {n}: NO CLAIMS must be the file's only line")
            continue
        if not m or not m.group(2).strip():
            problems.append(f"claims line {n}: not CLAIM, QUOTE, JUDGEMENT, PROPOSED or NO CLAIMS")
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
        elif kind == "PROPOSED":
            found = tokens(rest, names=names)
            if len(found) != 1 or found[0][1] != rest:
                problems.append(f"claims line {n}: PROPOSED takes exactly one covered token and nothing else")
                continue
            claim.update(token=rest)
        claims.append(claim)
    return claims, problems


def check_argv(command):
    """(argv, form) for a CHECK that is one of the allowed FORMS, else (None, the fixed reason it is refused)."""
    if "$(" in command or "`" in command or "\n" in command:
        return None, "a CHECK can't hold a substitution or a line break"
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        if any(w and set(w) <= OPERATORS for w in lexer):
            return None, "a CHECK is one command: no pipe, list or redirection"
        words = shlex.split(command)
    except ValueError:
        return None, "a CHECK must parse as shell words"
    key = next((k for k in FORMS if tuple(words[:len(k)]) == k), None)
    if key is None:
        return None, REFUSED
    form, rest = FORMS[key], words[len(key):]
    switches, options = set(form.get("switches", "").split()), set(form.get("options", "").split())
    values, args, k = form.get("values", {}), [], 0
    while k < len(rest):
        word = rest[k]
        if word == "--":
            args += rest[k + 1:]
            break
        if word.startswith("-") and len(word) > 1:
            name, eq, value = word.partition("=") if word.startswith("--") else (word, "", "")
            if name in options:
                if not eq:
                    if k + 1 >= len(rest):
                        return None, REFUSED_FLAG
                    k, value = k + 1, rest[k + 1]
                if name in values and not values[name].fullmatch(value):
                    return None, REFUSED_FLAG
            elif eq or not (word in switches or (not word.startswith("--") and all(f"-{c}" in switches for c in word[1:]))):
                return None, REFUSED_FLAG
        else:
            args.append(word)
        k += 1
    least, most = form["args"]
    if len(args) < least or (most is not None and len(args) > most):
        return None, REFUSED_FLAG
    if "arg" in form and not all(form["arg"].fullmatch(a) for a in args):
        return None, REFUSED_FLAG
    path = shutil.which(key[0], path=SAFE_PATH)
    if not path:
        return None, f"{key[0]} is not installed on the system PATH"
    return [path, *LEAD.get(key[0], ()), *key[1:], *rest], " ".join(key)


def check_env(executable):
    """The minimal environment a CHECK runs with: no pager, no system git config, no lazy fetch, gh's auth only for gh."""
    env = {"PATH": SAFE_PATH, "GIT_CONFIG_NOSYSTEM": "1", "GIT_NO_LAZY_FETCH": "1", "GIT_PAGER": "cat", "PAGER": "cat",
           "GIT_TERMINAL_PROMPT": "0"}
    keep = ("HOME", "LANG")
    if executable == "gh":
        keep += ("GH_TOKEN", "GITHUB_TOKEN", "GH_HOST", "GH_CONFIG_DIR", "XDG_CONFIG_HOME")
        env.update(GH_PAGER="cat", GH_PROMPT_DISABLED="1", GH_NO_UPDATE_NOTIFIER="1", GH_SPINNER_DISABLED="1")
    env.update({k: os.environ[k] for k in keep if os.environ.get(k)})
    return env


def run_check(argv, form, cwd, timeout):
    """None when the CHECK exits 0, else a fixed reason: its exit status, a timeout, or that it couldn't start."""
    try:
        done = subprocess.run(argv, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, timeout=timeout, env=check_env(form.split()[0]))
    except subprocess.TimeoutExpired:
        return f"timed out after {timeout:.0f}s"
    except OSError:
        return "could not start"
    return None if done.returncode == 0 else f"exit {done.returncode}"


def parse_verdicts(text):
    """(entries, problems) from a claims-refuter report's ```json verdict list; check() and check-report.py share it.

    Each entry needs `index` (its position), `digest` (16 hex characters), `verdict` (`upheld` or `refuted`) and
    non-empty string `evidence`. Entries come back as (index, digest, verdict). Problems are fixed text: a malformed entry,
    or two verdicts for one digest that disagree.
    """
    block = re.search(r"```json\n(.*?)\n```", text or "", re.S)
    if not block:
        return [], ["no ```json verdict list"]
    try:
        data = json.loads(block.group(1))
    except (ValueError, RecursionError):
        return [], ["the verdict list isn't JSON"]
    if not isinstance(data, list):
        return [], ["the verdict list isn't a JSON list"]
    if not data:
        return [], ["the verdict list is empty"]
    entries, problems, seen = [], [], {}
    for n, e in enumerate(data):
        if not isinstance(e, dict) or type(e.get("index")) is not int or e["index"] != n:
            problems.append(f"entry {n}: index isn't {n}")
        elif not isinstance(e.get("digest"), str) or not DIGEST.fullmatch(e["digest"]):
            problems.append(f"entry {n}: no claim digest")
        elif e.get("verdict") not in ("upheld", "refuted"):
            problems.append(f"entry {n}: verdict isn't upheld or refuted")
        elif not isinstance(e.get("evidence"), str) or not e["evidence"].strip():
            problems.append(f"entry {n}: no evidence")
        elif seen.setdefault(e["digest"], e["verdict"]) != e["verdict"]:
            problems.append(f"entry {n}: conflicts with an earlier verdict for the same claim")
        else:
            entries.append((n, e["digest"], e["verdict"]))
    return entries, problems


def refuter_problems(text):
    """Problems with a claims-refuter report for check-report.py: parse_verdicts' problems, plus each refuted claim."""
    entries, problems = parse_verdicts(text)
    return problems + [f"entry {n}: refuted, so that claim can't be posted" for n, _, verdict in entries if verdict == "refuted"]


def check(body, title, claims_text, root, verdicts_text=None, budget=BUDGET, timeout=None, names=None):
    """The check result: {"ok", "claims": [{"line", "kind", "form", "ok", "why"}], "uncovered", "problems"}.

    Every field is fixed text, a claims line number, a kind, a form name or a token cut by shown(): never claim text,
    a command or a child's output.
    """
    if not timeout:
        try:
            timeout = float(os.environ.get("CLAIMS_CHECK_TIMEOUT") or CHECK_TIMEOUT)
        except ValueError:
            timeout = CHECK_TIMEOUT
        timeout = timeout if timeout > 0 else CHECK_TIMEOUT
    names = place_names(root) if names is None else names
    claims, problems = parse_claims(claims_text, names)
    upheld = set()
    if any(c["kind"] == "JUDGEMENT" for c in claims) and verdicts_text is not None:
        entries, verdict_problems = parse_verdicts(verdicts_text)
        problems += [f"claims-refuter report: {p}" for p in verdict_problems]
        if not verdict_problems:
            upheld = {d for _, d, verdict in entries if verdict == "upheld"}
    # Every CHECK is matched to its form before any runs: one refused CHECK means none runs.
    prepared = {c["line"]: check_argv(c["command"]) for c in claims if c["kind"] == "CLAIM"}
    refused = any(argv is None for argv, _ in prepared.values())
    deadline = time.monotonic() + budget
    results = []
    for c in claims:
        why, form = None, None
        if c["kind"] == "CLAIM":
            argv, info = prepared[c["line"]]
            form = info if argv else None
            left = deadline - time.monotonic()
            if argv is None:
                why = info
            elif refused:
                why = "not run: another CHECK in this file is refused"
            else:
                why = "the checks' time budget ran out" if left <= 1 else run_check(argv, info, root, min(timeout, left))
        elif c["kind"] == "QUOTE":
            text = read_in_repo(root, c["path"])
            if text is None:
                why = "the cited path is not a readable file in the checkout"
            elif not quote_found({"line": c["at"], "quote": c["quote"]}, text):
                why = "the text is not at the cited line"
        elif c["kind"] == "JUDGEMENT":
            if digest(title, body, c["text"]) not in upheld:
                why = "no upheld claims-refuter verdict for this title, body and claim"
        results.append({"line": c["line"], "kind": c["kind"], "form": form, "ok": why is None, "why": why})
    # A token is covered only by the same whole token on a claim line: 1.0.21 is not covered by 1.0.210. A PROPOSED
    # line covers its one token and nothing else.
    covered = {token for c in claims for _, token in ([(None, c["token"])] if c["kind"] == "PROPOSED" else tokens(c["source"], names=names))}
    uncovered = [{"kind": kind, "token": shown(kind, token)}
                 for kind, token in tokens(f"{title or ''}\n{body}", names=names) if token not in covered]
    ok = not problems and not uncovered and all(r["ok"] for r in results)
    return {"ok": ok, "claims": results, "uncovered": uncovered, "problems": problems}


def judgements(body, claims_text, title=""):
    claims, _ = parse_claims(claims_text)
    return [{"index": n, "claim": c["text"], "digest": digest(title, body, c["text"])}
            for n, c in enumerate(c for c in claims if c["kind"] == "JUDGEMENT")]


def describe(result, limit=8):
    """Plain-text lines naming each failure by claims line, kind and form, or the uncovered token's kind and token."""
    lines = list(result["problems"])
    for r in result["claims"]:
        if not r["ok"]:
            what = f"CHECK ({r['form']})" if r.get("form") else r["kind"]
            lines.append(f"claims line {r['line']}: {what} did not pass: {r['why']}")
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
    for label, path in (("body", Path(a.body)), ("claims", claims_path)):
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            print(f"check_claims: can't read the {label} file", file=sys.stderr)
            return 2
        body, claims_text = (text, None) if label == "body" else (body, text)
    if a.judgements:
        print(json.dumps(judgements(body, claims_text, a.title), indent=2, ensure_ascii=False))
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
