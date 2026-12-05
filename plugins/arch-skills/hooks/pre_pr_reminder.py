#!/usr/bin/env python3
"""PreToolUse hook (and, on Antigravity, PreInvocation hook): when the agent is
about to run `gh pr create`, or a wrapper script whose name ends in
`pr-create.sh` (such as `bash scripts/pr-create.sh`), add a reminder to run
pr-erosion-check first. It never blocks the command.

Supports both Antigravity (`toolCall` / `hookEventName`) and Claude Code
(`tool_input`) payloads, answering each in its own response format.

The reminder is left out when every file the branch changes against the PR's
base is a doc file (DOC_EXTENSIONS). The repo is the last `cd <dir>` that
starts a command in the command line, else the hook's cwd (or first
workspacePath on Antigravity); the base is `--base`/`-B`, else origin's
default branch (origin/HEAD). If git can't answer, or the default branch is
not known, the reminder is shown.

Antigravity does not pass `reason` to the model when the decision is `allow`.
So on Antigravity the PreToolUse call keeps the reminder in a file named after
the conversation, under $PLUGIN_DATA (else the temp folder), and answers a
plain allow. The plugin's PreInvocation hook runs this script before each model
call: it sends a kept reminder once as a system message and deletes it, and
drops reminders older than a day. When the reminder cannot be kept (no
conversationId, or the folder cannot be written), PreToolUse answers with
`reason` as before.

Claude Code runs the script once per handler whose `if` matches, so one command
with both forms (or a `gh pr create` whose text mentions pr-create.sh) runs it
twice for the same tool call. The first run claims the call's `tool_use_id`
with a marker file under $CLAUDE_PLUGIN_DATA and answers; a later run for that
id answers nothing. Without an id, or when the marker cannot be written, every
run answers: two reminders are better than none.

Reads the hook JSON on stdin; prints one JSON object (or nothing on Claude Code
when no reminder applies)."""
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time

PR_CREATE = re.compile(r"\bgh\s+pr\s+create\b")
WRAPPER_SUFFIX = "pr-create.sh"
LAUNCHERS = {"bash", "sh", "env"}
ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
DOC_EXTENSIONS = {".md", ".mdx", ".markdown", ".txt", ".rst", ".adoc"}

REMINDER = (
    "Before this PR is opened: if you have not run the arch-skills:pr-erosion-check skill on this "
    "branch in this session, run it now with the linked issue as the yardstick, fix Critical and "
    "High findings, and include its verdict in your report. If you already ran it, go on. "
    "Skip it for a PR that only changes docs or makes text-only edits to non-code files.")
KEPT_FOR = 24 * 3600  # seconds a kept Antigravity reminder or a Claude Code claim marker is kept


def git(repo, *args):
    out = subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True, timeout=5)
    if out.returncode != 0:
        raise RuntimeError(out.stderr)
    return out.stdout.strip()


def shell_words(cmd):
    """The command line as words, with `;`, `&&`, `||`, `|` and brackets as words of their own."""
    lexer = shlex.shlex(cmd, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    try:
        return list(lexer)
    except ValueError:
        return cmd.split()


def runs_wrapper(cmd):
    """True when a subcommand's command word, after any `VAR=x`, `bash`, `sh` or `env` and their options, is a file
    whose name ends in `pr-create.sh`. A mention as an argument (`cat scripts/pr-create.sh`) or a redirect target
    (`echo x > scripts/pr-create.sh`) does not count."""
    starts_command = True
    redirect_target = False
    for word in shell_words(cmd.replace("\n", " ; ")):
        if word and not word.strip("();<>|&"):
            redirect_target = "<" in word or ">" in word
            if not redirect_target:
                starts_command = True
            continue
        if redirect_target:
            redirect_target = False
            continue
        if not starts_command:
            continue
        if word in LAUNCHERS or ASSIGNMENT.match(word) or (word.startswith("-") and word != "-"):
            continue
        if os.path.basename(word).endswith(WRAPPER_SUFFIX):
            return True
        starts_command = False
    return False


def runs_pr_create(cmd):
    return bool(PR_CREATE.search(cmd)) or runs_wrapper(cmd)


def parse(cmd, cwd):
    """Returns (repo dir, base branch or None) from the shell command."""
    words = shell_words(cmd)
    repo, base = cwd, None
    starts_command = True
    for i, word in enumerate(words):
        nxt = words[i + 1] if i + 1 < len(words) else None
        if word and not word.strip("();<>|&"):
            starts_command = True
            continue
        if starts_command and word == "cd" and nxt:
            path = os.path.expanduser(nxt)
            repo = path if os.path.isabs(path) else os.path.join(repo, path)
        elif word in ("--base", "-B") and nxt:
            base = nxt
        elif word.startswith("--base="):
            base = word.split("=", 1)[1]
        starts_command = False
    return repo, base


def changed_files(repo, base):
    if base is None:
        base = git(repo, "symbolic-ref", "--short", "refs/remotes/origin/HEAD").split("/", 1)[1]
    for ref in (f"origin/{base}", base):
        try:
            git(repo, "rev-parse", "--verify", "--quiet", ref)
        except RuntimeError:
            continue
        return [f for f in git(repo, "diff", "--no-renames", "--name-only", f"{ref}...HEAD").splitlines() if f]
    raise RuntimeError(f"no base ref {base}")


def docs_only(cmd, cwd):
    try:
        files = changed_files(*parse(cmd, cwd))
    except (RuntimeError, OSError, ValueError, subprocess.SubprocessError, IndexError):
        return False
    return bool(files) and all(os.path.splitext(f)[1].lower() in DOC_EXTENSIONS for f in files)


def data_dir(variable):
    """The plugin data folder named by the environment variable, else a per-user folder in the temp folder."""
    return os.environ.get(variable) or os.path.join(
        tempfile.gettempdir(), f"arch-skills-{getattr(os, 'getuid', lambda: 'user')()}")


def pending_dir():
    return os.path.join(data_dir("PLUGIN_DATA"), "pending-pr-reminders")


def claims_dir():
    return os.path.join(data_dir("CLAUDE_PLUGIN_DATA"), "claimed-pr-reminders")


def file_name(key):
    """A file name for a payload id, or None when the id is missing."""
    if not isinstance(key, str) or not key:
        return None
    return re.sub(r"[^A-Za-z0-9_-]", "_", key)[:128]


def drop_old(folder):
    """Deletes files in `folder` older than KEPT_FOR."""
    try:
        names = os.listdir(folder)
    except OSError:
        return
    now = time.time()
    for name in names:
        try:
            old = os.path.join(folder, name)
            if now - os.path.getmtime(old) > KEPT_FOR:
                os.remove(old)
        except OSError:
            pass


def pending_path(data):
    """The file that keeps a reminder for this conversation, or None when the payload names no conversation."""
    name = file_name(data.get("conversationId"))
    return None if name is None else os.path.join(pending_dir(), name)


def first_claim(data):
    """False only when another run already answered this Claude Code tool call (same `tool_use_id`)."""
    name = file_name(data.get("tool_use_id"))
    if name is None:
        return True
    folder = claims_dir()
    try:
        os.makedirs(folder, exist_ok=True)
        drop_old(folder)
        os.close(os.open(os.path.join(folder, name), os.O_CREAT | os.O_EXCL | os.O_WRONLY))
    except FileExistsError:
        return False
    except OSError:
        return True
    return True


def keep_reminder(data):
    """Keeps the reminder for the conversation's next model call. Returns False when it can't."""
    path = pending_path(data)
    if path is None:
        return False
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8"):
            pass
    except OSError:
        return False
    return True


def take_reminder(data):
    """True once for a kept reminder; drops reminders older than KEPT_FOR."""
    drop_old(pending_dir())
    path = pending_path(data)
    if path is None:
        return False
    try:
        os.remove(path)
    except OSError:
        return False
    return True


def extract_request(data):
    """Returns (is_antigravity, cmd, cwd) from a Claude Code or Antigravity hook payload."""
    is_antigravity = "toolCall" in data or "hookEventName" in data
    if is_antigravity:
        tool_call = data.get("toolCall")
        args = tool_call.get("args") if isinstance(tool_call, dict) else None
        args = args if isinstance(args, dict) else {}
        cmd = str(args.get("CommandLine") or args.get("command") or "")
        workspaces = data.get("workspacePaths")
        first_ws = workspaces[0] if isinstance(workspaces, list) and workspaces else ""
        cwd = str(args.get("Cwd") or data.get("cwd") or first_ws or os.getcwd())
        return True, cmd, cwd
    tool_input = data.get("tool_input")
    tool_input = tool_input if isinstance(tool_input, dict) else {}
    cmd = str(tool_input.get("command") or "")
    cwd = str(data.get("cwd") or os.getcwd())
    return False, cmd, cwd


def main():
    try:
        data = json.load(sys.stdin)
    except ValueError:
        return
    if not isinstance(data, dict):
        return
    if data.get("hookEventName") == "PreInvocation":
        out = {}
        if take_reminder(data):
            out = {"injectSteps": [{"systemMessage": {"systemMessage": REMINDER}}]}
        print(json.dumps(out))
        return
    is_antigravity, cmd, cwd = extract_request(data)
    remind = runs_pr_create(cmd) and not docs_only(cmd, cwd)
    if is_antigravity:
        out = {"decision": "allow"}
        if remind and not keep_reminder(data):
            out["reason"] = REMINDER
        print(json.dumps(out))
        return
    if not remind or not first_claim(data):
        return
    print(json.dumps({"hookSpecificOutput": {
        "hookEventName": "PreToolUse",
        "additionalContext": REMINDER,
    }}))


if __name__ == "__main__":
    main()
