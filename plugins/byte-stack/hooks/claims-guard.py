#!/usr/bin/env python3
"""Claude Code claims gate for byte-stack: check the facts in an issue, PR or comment body before gh posts it.

PreToolUse (Bash). For each `gh issue create`, `gh issue comment`, `gh issue edit`, `gh pr create`, `gh pr comment`, `gh pr edit` and
`gh pr review` in the command (also as the built-in alias `gh issue new` or `gh pr new`, after any leading `cd`, and
inside `sh -c`; `gh pr create --dry-run` posts nothing and is left alone):
- `--body-file <file>` (or `--body "$(cat <file>)"`): `<file>.claims` must exist and pass skills/bmode/scripts/check_claims.py,
  run now from the post's checkout. A saved pass is never trusted.
- `--body <text>`, a quoted heredoc in `--body "$(cat <<'EOF' ... EOF)"`, or `--body-file -` fed by a heredoc: refused when
  the title or body holds a URL, RUSTSEC/CVE/GHSA id, version, commit SHA or path:line, until the text moves to a body file
  with claims. Text without one is allowed, so short replies stay cheap.
- A body the hook can't read (a variable, another command's output, a pipe): refused, with the body-file route. A `$`
  inside single quotes or a quoted heredoc is literal text, not a computed body.
- If the check itself breaks on a recognized post, that post is refused.
Anything else, including gh commands that post nothing, is left alone. Denials name claims lines, kinds and tokens,
never file names or the body's text.

Set CLAIMS_GUARD=0 to turn the gate off. The hook exits 0 and stays silent on malformed input, on a command it can't
parse, and whenever check_claims.py or plugin-drift-guard.py (whose shell tokenizer it uses) can't be loaded. It makes no
network call itself: only a claim's CHECK does.
"""
import importlib.util
import json
import os
from pathlib import Path
import re
import sys

POSTS = {("issue", "create"), ("issue", "comment"), ("issue", "edit"), ("pr", "create"), ("pr", "comment"), ("pr", "edit"), ("pr", "review")}
ALIASES = {("issue", "new"): ("issue", "create"), ("pr", "new"): ("pr", "create")}  # gh's built-in aliases
# `gh pr create` flags that take the next word as their value, other than the title and body flags.
PR_CREATE_VALUE_FLAGS = frozenset({"-a", "--assignee", "-B", "--base", "-H", "--head", "-l", "--label", "-m", "--milestone",
                                   "-p", "--project", "--recover", "-r", "--reviewer", "-T", "--template", "-R", "--repo"})
PR_CREATE_SWITCHES = frozenset("dfw")  # `gh pr create` short flags that take no value: --draft, --fill, --web
# A `$` or backquote inside single quotes is marked by the tokenizer, so it is not mistaken for an expansion.
MARK = str.maketrans({"$": "\x01", "`": "\x02"})
UNMARK = str.maketrans({"\x01": "$", "\x02": "`"})
INTERNAL_ERROR = "the claims check stopped on an internal error, so this post is refused; run check_claims.py on its body file"
PREFIX_WORDS = frozenset({"env", "command", "nohup", "exec", "time"})
SHELLS = frozenset({"sh", "bash", "zsh", "dash", "ksh"})
HOOK_DIR = Path(__file__).resolve().parent
BMODE = HOOK_DIR.parent / "skills" / "bmode"
# `$(cat <<'EOF' ... EOF)`: bash reads the heredoc before the quotes around it, so cut it out before tokenizing.
HEREDOC_SUB = re.compile(r"\$\(\s*cat\s*<<(-?)[ \t]*(\\?)(['\"]?)(\w+)\3[ \t]*\n(.*?)\n[ \t]*\4[ \t]*\n\s*\)", re.S)
FILE_SUB = re.compile(r"\$\(\s*(?:cat\s+|<\s*)([^\s$`()|;&<>'\"]+)\s*\)")
OPAQUE = re.compile(r"\$[({A-Za-z_]|`")


def load(name, path):
    sys.dont_write_bytecode = True
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def cut_heredocs(cmd):
    """(command, {placeholder: text or None}): each `$(cat <<EOF ...)` replaced; None marks a body the shell expands."""
    bodies = {}

    def swap(m):
        key = f"CLAIMSGUARDHEREDOC{len(bodies)}X"
        text = m.group(5)
        if m.group(1):
            text = "\n".join(line.lstrip("\t") for line in text.split("\n"))
        literal = bool(m.group(2) or m.group(3))
        bodies[key] = text if literal or not OPAQUE.search(text) else None
        return key

    return HEREDOC_SUB.sub(swap, cmd), bodies


def expand(value, bodies, literal=True):
    """The literal text of a flag value, ("file", path) for `$(cat <path>)`, or None when the shell computes it.

    The value is checked for expansions before a literal heredoc body is put in, so a `$` in that body stays text.
    With `literal` False (an outer shell may expand the command first, so its quotes prove nothing), `$(cat <path>)`
    and a heredoc body holding a `$` or backquote are computed too.
    """
    m = FILE_SUB.fullmatch(value) if literal else None
    if m:
        return ("file", m.group(1).translate(UNMARK))
    if OPAQUE.search(value):
        return None
    for key, text in bodies.items():
        if key in value:
            if text is None or (not literal and OPAQUE.search(text)):
                return None
            value = value.replace(key, text)
    return value.translate(UNMARK)


def pr_create_bundle(word):
    """For a bundle of `gh pr create` short flags such as -dl, -dt or -dlbug: (letter, attached value or None) for its
    first flag that takes a value, ("", None) when every flag is a switch, or None when a letter is unknown."""
    for i, c in enumerate(word[1:], 1):
        if c in PR_CREATE_SWITCHES:
            continue
        if f"-{c}" in PR_CREATE_VALUE_FLAGS or c in "tbF":
            return c, word[i + 1:] or None
        return None
    return "", None


def post_args(words):
    """(group command, {"title", "body", "body_file"}) for a gh post, else None."""
    positional, i = [], 0
    while i < len(words) and len(positional) < 2:
        w = words[i]
        if w in ("-R", "--repo"):
            i += 2
            continue
        if not w.startswith("-"):
            positional.append(w)
        i += 1
    command = ALIASES.get(tuple(positional), tuple(positional))
    if command not in POSTS:
        return None
    flags, rest, dry_run, unsure = {}, words[i:], False, False
    names = {"--title": "title", "-t": "title", "--body": "body", "-b": "body", "--body-file": "body_file", "-F": "body_file"}
    k = 0
    while k < len(rest):
        w = rest[k]
        if w == "--":
            break
        if w in PR_CREATE_VALUE_FLAGS and command == ("pr", "create"):
            k += 2  # gh reads the next word as this flag's value, even when it is --dry-run
            continue
        if command == ("pr", "create") and len(w) > 2 and w[0] == "-" and w[1] != "-":
            bundle = pr_create_bundle(w)
            if bundle is None:
                unsure = True  # a bundle the hook can't read: no --dry-run is trusted, so the post is gated
                k += 1
                continue
            letter, value = bundle
            name = names.get(f"-{letter}") if letter else None
            if letter and value is None:
                if name and k + 1 < len(rest):
                    flags[name] = rest[k + 1]
                k += 2  # as with -l, gh reads the next word as the value, even when it is --dry-run
                continue
            if name:
                flags[name] = value
            k += 1
            continue
        if command != ("pr", "create") and len(w) > 2 and w[0] == "-" and w[1] != "-":
            at = next((j for j, c in enumerate(w[1:], 1) if c in "tbF"), None)
            if at is not None and at > 1:  # a bundle such as -ab or -wb: the first t, b or F takes the rest or the next word
                name = names[f"-{w[at]}"]
                if w[at + 1:]:
                    flags[name] = w[at + 1:]
                    k += 1
                elif k + 1 < len(rest):
                    flags[name] = rest[k + 1]
                    k += 2
                else:
                    k += 1
                continue
        if w == "--dry-run" or w.startswith("--dry-run="):
            dry_run = w in ("--dry-run", "--dry-run=true", "--dry-run=1", "--dry-run=t", "--dry-run=T",
                            "--dry-run=TRUE", "--dry-run=True")  # the last one wins, as in gh
        if w in names and k + 1 < len(rest):
            flags[names[w]] = rest[k + 1]
            k += 2
            continue
        long_form = re.match(r"^(--title|--body|--body-file)=(.*)$", w, re.S)
        short_form = re.match(r"^-([tbF])(.+)$", w, re.S)
        if long_form:
            flags[names[long_form.group(1)]] = long_form.group(2)
        elif short_form:
            flags[names["-" + short_form.group(1)]] = short_form.group(2)
        k += 1
    if dry_run and not unsure and command == ("pr", "create"):
        return None  # gh prints the post instead of making it
    return " ".join(command), flags


def refuse(label, lines):
    return (f"Claims gate refused `gh {label}`:\n" + "\n".join(f"- {line}" for line in lines) +
            "\nRun `python3 \"<bmode directory>/scripts/assets.py\" resolve references claims.md` to find the claims rules. "
            "Write the body to <file> and put one claim per fact in <file>.claims. "
            "Find the checker with `python3 \"<bmode directory>/scripts/assets.py\" resolve scripts check_claims.py`. "
            "Run `python3 <checker> <file>` until it passes, then post with `--body-file <literal path>`.")


def check_file(checker, label, path, title, cwd):
    body_path = (cwd / Path(path).expanduser()).resolve()
    claims_path = Path(f"{body_path}.claims")
    try:
        body = body_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return refuse(label, ["can't read the body file"])
    try:
        claims = claims_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return refuse(label, ["the claims file is missing: a post from a body file needs <body file>.claims beside it "
                              "(`NO CLAIMS` when it has no checkable token)"])
    try:
        verdicts = Path(f"{body_path}.refuter.md").read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        verdicts = None
    result = checker.check(body, title, claims, checker.repo_root(cwd), verdicts)
    return None if result["ok"] else refuse(label, checker.describe(result))


def check_inline(checker, label, text, title, cwd):
    found = checker.tokens(f"{title}\n{text}", checker.INLINE_KINDS, checker.place_names(checker.repo_root(cwd)))
    if not found:
        return None
    shown = ", ".join(f"{kind} `{checker.shown(kind, token)}`" for kind, token in found[:6]) + (" and more" if len(found) > 6 else "")
    return refuse(label, [f"the inline title or body holds checkable facts: {shown}"])


def check_post(checker, label, flags, stage, bodies, cwd, literal=True):
    """The deny reason for one recognized gh post, else None."""
    title = flags.get("title", "")
    title = expand(title, bodies, literal) if title else ""
    if not isinstance(title, str):  # None (computed) or a $(cat file) form: the hook can't scan it
        return refuse(label, ["The title is computed. --title requires literal text. "
                              "The hook can't read a shell variable or command substitution."])
    if "body_file" in flags:
        path = flags["body_file"]
        if path == "-":
            stdin = "\n".join(stage["stdin"])
            if not stage["stdin"] or ((not stage["literal"] or not literal) and OPAQUE.search(stdin)):
                return refuse(label, ["the body comes from standard input the hook can't read"])
            return check_inline(checker, label, stdin.translate(UNMARK), title, cwd)
        if OPAQUE.search(path):
            return refuse(label, ["--body-file requires a literal path. The hook can't read a shell variable or command substitution."])
        return check_file(checker, label, path.translate(UNMARK), title, cwd)
    if "body" in flags:
        body = expand(flags["body"], bodies, literal)
        if body is None:
            return refuse(label, ["the body is computed by the shell, so the hook can't read it"])
        if isinstance(body, tuple):
            return check_file(checker, label, body[1], title, cwd)
        return check_inline(checker, label, body, title, cwd)
    if title:  # a title-only edit is still a post
        return check_inline(checker, label, "", title, cwd)
    return None


def tokenize(drift, cmd, mark):
    """The sibling tokenizer's tokens, with single-quoted `$` and backquotes marked when `mark` is set.

    An older plugin-drift-guard.py takes no `mark`: then nothing is marked, so a single-quoted `$` reads as computed and
    the post is gated rather than let through.
    """
    if mark is None:
        return drift.tokenize(cmd)
    try:
        return drift.tokenize(cmd, mark)
    except TypeError:
        return drift.tokenize(cmd)


def classify(checker, drift, cmd, cwd, depth=0, outer=None, mark=MARK):
    """The deny reason for the first gh post in `cmd` that fails the gate, else None.

    `mark` is None when the outer shell expands part of `cmd` first: quotes inside it then prove nothing literal.
    """
    cmd, bodies = cut_heredocs(cmd)
    bodies.update(outer or {})
    try:
        groups = drift.pipelines(tokenize(drift, cmd, mark))
    except ValueError:
        return None  # bash would reject it too; nothing to classify
    for stages in groups:
        for stage in stages:
            words = list(stage["words"])
            while words and (words[0] in PREFIX_WORDS or re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", words[0])):
                words.pop(0)
            head = Path(words[0]).name if words else ""
            if head == "cd" and len(stages) == 1:
                target = words[1] if len(words) > 1 else "~"
                if not OPAQUE.search(target):
                    cwd = (cwd / Path(target.translate(UNMARK)).expanduser()).resolve()
                continue
            if head in SHELLS and depth < 3:
                flag = next((k for k, a in enumerate(words) if re.fullmatch(r"-[A-Za-z]*c[A-Za-z]*", a)), None)
                if flag is not None and flag + 1 < len(words):
                    # The inner command is shell source again: a marked `$` in it is one the inner shell expands.
                    # An unmarked one, or a heredoc cut out of it, the outer shell may expand first, so inner quotes
                    # around it prove nothing.
                    raw = words[flag + 1]
                    inner = None if mark is None or OPAQUE.search(raw) or any(key in raw for key in bodies) else MARK
                    reason = classify(checker, drift, raw.translate(UNMARK), cwd, depth + 1, bodies, inner)
                    if reason:
                        return reason
                continue
            if head != "gh":
                continue
            post = post_args(words[1:])
            if post is None:
                continue
            label, flags = post
            try:
                reason = check_post(checker, label, flags, stage, bodies, cwd, literal=mark is not None)
            except Exception:
                reason = refuse(label, [INTERNAL_ERROR])  # a recognized post the gate couldn't check is not let through
            if reason:
                return reason
    return None


def main():
    if os.environ.get("CLAIMS_GUARD", "").strip() == "0":
        return
    raw = sys.stdin.read()
    if not raw.strip():
        return
    data = json.loads(raw)
    if not isinstance(data, dict) or data.get("hook_event_name") != "PreToolUse" or data.get("tool_name") != "Bash":
        return
    tool_input = data.get("tool_input")
    cmd = tool_input.get("command") if isinstance(tool_input, dict) else None
    if not isinstance(cmd, str) or not re.search(r"\bgh\b", cmd) or not re.search(r"\b(issue|pr)\b", cmd):
        return
    checker = load("byte_stack_check_claims", BMODE / "scripts" / "check_claims.py")
    drift = load("byte_stack_plugin_drift_guard", HOOK_DIR / "plugin-drift-guard.py")
    cwd = data.get("cwd") if isinstance(data.get("cwd"), str) and data.get("cwd") else os.getcwd()
    reason = classify(checker, drift, cmd, Path(cwd))
    if reason:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                                 "permissionDecisionReason": reason}}))


if __name__ == "__main__":
    try:
        main()
    except Exception:
        pass
