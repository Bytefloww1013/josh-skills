#!/usr/bin/env python3
"""Claude Code claims gate for byte-stack: check the facts in an issue, PR or comment body before gh posts it.

PreToolUse (Bash). For each `gh issue create`, `gh issue comment`, `gh pr create`, `gh pr comment`, `gh pr edit` and
`gh pr review` in the command (after any leading `cd`, and inside `sh -c`):
- `--body-file <file>` (or `--body "$(cat <file>)"`): `<file>.claims` must exist and pass skills/bmode/scripts/check_claims.py,
  run now from the post's checkout. A saved pass is never trusted.
- `--body <text>`, a quoted heredoc in `--body "$(cat <<'EOF' ... EOF)"`, or `--body-file -` fed by a heredoc: refused when
  the title or body holds a URL, RUSTSEC/CVE/GHSA id, version, commit SHA or path:line, until the text moves to a body file
  with claims. Text without one is allowed, so short replies stay cheap.
- A body the hook can't read (a variable, another command's output, a pipe): refused, with the body-file route.
Anything else, including gh commands that post nothing, is left alone.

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

POSTS = {("issue", "create"), ("issue", "comment"), ("pr", "create"), ("pr", "comment"), ("pr", "edit"), ("pr", "review")}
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


def expand(value, bodies):
    """The literal text of a flag value, ("file", path) for `$(cat <path>)`, or None when the shell computes it."""
    m = FILE_SUB.fullmatch(value)
    if m:
        return ("file", m.group(1))
    for key, text in bodies.items():
        if key in value:
            if text is None:
                return None
            value = value.replace(key, text)
    return None if OPAQUE.search(value) else value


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
    if tuple(positional) not in POSTS:
        return None
    flags, rest = {}, words[i:]
    names = {"--title": "title", "-t": "title", "--body": "body", "-b": "body", "--body-file": "body_file", "-F": "body_file"}
    k = 0
    while k < len(rest):
        w = rest[k]
        if w == "--":
            break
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
    return " ".join(positional), flags


def refuse(label, lines):
    return (f"Claims gate refused `gh {label}`:\n" + "\n".join(f"- {line}" for line in lines) +
            f"\nWrite the body to a file, put one claim per fact in <file>.claims (contract: {BMODE / 'references/claims.md'}), "
            f"run `python3 {BMODE / 'scripts/check_claims.py'} <file>` until it passes, then post with --body-file <file>.")


def check_file(checker, label, path, title, cwd):
    body_path = (cwd / Path(path).expanduser()).resolve()
    claims_path = Path(f"{body_path}.claims")
    try:
        body = body_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return refuse(label, [f"can't read the body file {body_path}"])
    try:
        claims = claims_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return refuse(label, [f"{claims_path} is missing: a post from a body file needs its claims file "
                              "(`NO CLAIMS` when it has no checkable token)"])
    try:
        verdicts = Path(f"{body_path}.refuter.md").read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        verdicts = None
    result = checker.check(body, title, claims, checker.repo_root(cwd), verdicts)
    return None if result["ok"] else refuse(label, checker.describe(result))


def check_inline(checker, label, text, title):
    found = checker.tokens(f"{title}\n{text}", checker.INLINE_KINDS)
    if not found:
        return None
    shown = ", ".join(f"{kind} `{token}`" for kind, token in found[:6]) + (" and more" if len(found) > 6 else "")
    return refuse(label, [f"the inline title or body holds checkable facts: {shown}"])


def classify(checker, drift, cmd, cwd, depth=0, outer=None):
    """The deny reason for the first gh post in `cmd` that fails the gate, else None."""
    cmd, bodies = cut_heredocs(cmd)
    bodies.update(outer or {})
    try:
        groups = drift.pipelines(drift.tokenize(cmd))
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
                    cwd = (cwd / Path(target).expanduser()).resolve()
                continue
            if head in SHELLS and depth < 3:
                flag = next((k for k, a in enumerate(words) if re.fullmatch(r"-[A-Za-z]*c[A-Za-z]*", a)), None)
                if flag is not None and flag + 1 < len(words):
                    reason = classify(checker, drift, words[flag + 1], cwd, depth + 1, bodies)
                    if reason:
                        return reason
                continue
            if head != "gh":
                continue
            post = post_args(words[1:])
            if post is None:
                continue
            label, flags = post
            title = flags.get("title", "")
            title = expand(title, bodies) if title else ""
            title = title if isinstance(title, str) else ""  # a computed title is not scanned
            reason = None
            if "body_file" in flags:
                path = flags["body_file"]
                if path == "-":
                    stdin = "\n".join(stage["stdin"])
                    if not stage["stdin"] or (not stage["literal"] and OPAQUE.search(stdin)):
                        reason = refuse(label, ["the body comes from standard input the hook can't read"])
                    else:
                        reason = check_inline(checker, label, stdin, title)
                elif OPAQUE.search(path):
                    reason = refuse(label, [f"the body file path `{path}` is computed by the shell"])
                else:
                    reason = check_file(checker, label, path, title, cwd)
            elif "body" in flags:
                body = expand(flags["body"], bodies)
                if body is None:
                    reason = refuse(label, ["the body is computed by the shell, so the hook can't read it"])
                elif isinstance(body, tuple):
                    reason = check_file(checker, label, body[1], title, cwd)
                else:
                    reason = check_inline(checker, label, body, title)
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
