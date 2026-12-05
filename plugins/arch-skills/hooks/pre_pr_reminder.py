#!/usr/bin/env python3
"""PreToolUse hook (and, on Antigravity, PreInvocation hook): when the agent is
about to open a PR with `gh pr create`, or with a wrapper script whose name ends
in `pr-create.sh` (such as `bash scripts/pr-create.sh`), add a reminder to run
pr-erosion-check first. It never blocks the command, and any error ends it with
exit 0.

Supports both Antigravity (`toolCall` / `hookEventName`) and Claude Code
(`tool_input`) payloads, answering each in its own response format.

The command line is split into simple commands at `;`, `&`, `|`, `&&`, `||`,
`|&`, brackets and line breaks, outside quotes; `#` comments and heredoc bodies
are skipped. A simple command opens a PR when its command word, after any
`VAR=x`, `bash`/`sh` and their options, or `env` and its options, is `gh pr
create` or a file whose name ends in `pr-create.sh`. A `gh pr create` that the
split does not find (inside `bash -c '...'` or `$(...)`) still counts, with an
unknown base; the argument words of a found PR command are not searched for it,
unless they hold a `$(...)` or backquotes.

The reminder is left out when every PR the command opens is known to be
docs-only: every file its branch changes against its base is a doc file
(DOC_EXTENSIONS). Each PR's repo is the last `cd <dir>` before it (else the
hook's cwd, or first workspacePath on Antigravity); after `env -C`/`--chdir` it
is unknown. Its base is its own `--base`/`--base=`/`-B`, read with the values of
gh pr create's other options skipped, else origin's default branch
(origin/HEAD). If git can't answer, the reminder is shown.

Claude Code: hooks/hooks.json has two handlers. `if: "Bash(gh pr create*)"`
runs this script as it is; `if: "Bash(*pr-create.sh*)"` runs it with
`--wrapper`. With `--wrapper` the script answers only when the command runs a
wrapper and the first handler would not have run (direct_handler_runs), so one
command with both forms gets one reminder. When the two disagree the script
reminds twice rather than not at all.

Antigravity does not pass `reason` to the model when the decision is `allow`.
So on Antigravity the PreToolUse call keeps the reminder in a file named after
the conversation, under $PLUGIN_DATA (else the temp folder), and answers a
plain allow. The plugin's PreInvocation hook runs this script before each model
call: it sends a kept reminder once as a system message and deletes it, and
drops reminders older than a day. When the reminder cannot be kept (no
conversationId, or the folder cannot be written), PreToolUse answers with
`reason` as before.

Reads the hook JSON on stdin; prints one JSON object (or nothing on Claude Code
when no reminder applies)."""
import json
import os
import re
import subprocess
import sys
import tempfile
import time

PR_CREATE = re.compile(r"\bgh\s+pr\s+create\b")
WRAPPER_SUFFIX = "pr-create.sh"
ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
DOC_EXTENSIONS = {".md", ".mdx", ".markdown", ".txt", ".rst", ".adoc"}
KEYWORDS = {"!", "{", "}", "if", "then", "else", "elif", "fi", "do", "done", "while", "until", "time"}
COMPOUND_WORDS = KEYWORDS | {"for", "case", "esac", "select", "function"}  # a body Claude Code's split was not checked on
SHELLS = {"bash", "sh"}
OPERATORS = ("&&", "||", "|&", ";;", "&", "|", ";", "(", ")")  # longest first
REDIRECTS = ("&>>", "<<<", "<<-", "&>", "<<", ">>", "<&", ">&", "<>", ">|", "<", ">")  # longest first
ENV_VALUE_FLAGS = "uCSPaf"  # env -u NAME, -C DIR, -S STRING, -P PATH, -a ARGV0, -f FILE
ENV_VALUE_OPTIONS = {"--unset", "--chdir", "--split-string", "--argv0", "--file"}  # an unambiguous prefix (`--ch`) works too
# gh pr create's options that take a value (`gh pr create --help`), short and long.
GH_VALUE_FLAGS = "aBbFHlmprTtR"
GH_VALUE_OPTIONS = {"--assignee", "--base", "--body", "--body-file", "--head", "--label", "--milestone", "--project",
                    "--recover", "--reviewer", "--template", "--title", "--repo"}
SHELL_VALUE_OPTIONS = {"--rcfile", "--init-file"}
# Separators after which a subcommand starting with `gh pr create` was seen to run the `Bash(gh pr create*)` handler
# in a real Claude Code session (None is the start of the command line).
DIRECT_HANDLER_SEPARATORS = {None, "&&", "||", ";", "|", "\n"}

REMINDER = (
    "Before this PR is opened: if you have not run the arch-skills:pr-erosion-check skill on this "
    "branch in this session, run it now with the linked issue as the yardstick, fix Critical and "
    "High findings, and include its verdict in your report. If you already ran it, go on. "
    "Skip it for a PR that only changes docs or makes text-only edits to non-code files.")
KEPT_FOR = 24 * 3600  # seconds a kept Antigravity reminder is kept


def git(repo, *args):
    out = subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True, timeout=5)
    if out.returncode != 0:
        raise RuntimeError(out.stderr)
    return out.stdout.strip()


def skip_quoted(cmd, i):
    """Index just past the quoted part, `$(...)`, `${...}` or backquoted part that starts at `cmd[i]`."""
    n = len(cmd)
    if cmd[i] == "'":
        end = cmd.find("'", i + 1)
        return n if end < 0 else end + 1
    if cmd.startswith("$'", i):
        i += 2
        while i < n and cmd[i] != "'":
            i += 2 if cmd[i] == "\\" else 1
        return min(i + 1, n)
    if cmd[i] in "\"`":
        quote, i = cmd[i], i + 1
        while i < n and cmd[i] != quote:
            if cmd[i] == "\\":
                i += 2
            elif quote == '"' and cmd[i] == "$" and i + 1 < n and cmd[i + 1] in "({":
                i = skip_quoted(cmd, i)
            else:
                i += 1
        return min(i + 1, n)
    # `$(` or `${`: up to the matching bracket.
    opening = cmd[i + 1]
    closing = ")" if opening == "(" else "}"
    depth, i = 1, i + 2
    while i < n and depth:
        c = cmd[i]
        if c == "\\":
            i += 2
            continue
        if c in "'\"`" or (c == "$" and i + 1 < n and cmd[i + 1] in "({"):
            i = skip_quoted(cmd, i)
            continue
        depth += (c == opening) - (c == closing)
        i += 1
    return i


def closed(cmd, i, end):
    """True when the part skip_quoted read from `cmd[i]` to `end` has its closing quote or bracket."""
    closing = {"'": "'", '"': '"', "`": "`"}.get(cmd[i]) or {"'": "'", "(": ")", "{": "}"}[cmd[i + 1]]
    return end - 1 > i + (cmd[i] == "$") and cmd[end - 1] == closing


def unquote(text):
    """The word's value with quotes and backslashes removed (`$...` left as written)."""
    out, i, n = [], 0, len(text)
    while i < n:
        c = text[i]
        if c == "\\":
            out.append("" if text[i + 1:i + 2] == "\n" else text[i + 1:i + 2])  # backslash-newline joins lines
            i += 2
        elif c == "'" or text.startswith("$'", i):
            start = i + (2 if c == "$" else 1)
            end = skip_quoted(text, i)
            out.append(text[start:end - 1] if text[end - 1:end] == "'" and end - 1 >= start else text[start:end])
            i = end
        elif c == '"':
            end = skip_quoted(text, i)
            inner = text[i + 1:end - 1] if text[end - 1:end] == '"' and end - 1 > i else text[i + 1:end]
            out.append(re.sub(r'\\([$`"\\])', r"\1", inner.replace("\\\n", "")))
            i = end
        else:
            out.append(c)
            i += 1
    return "".join(out)


def tokenize(cmd):
    """Returns (tokens, plain). Each token is (kind, value, start, end) with kind "word", "op" (OPERATORS or "\\n") or
    "redir" (REDIRECTS), and `cmd[start:end]` its text. `plain` is False when the command has a comment, a heredoc, a line continuation, a
    substitution or an unclosed quote: shapes where Claude Code's split was not checked."""
    tokens, heredocs = [], []
    plain = True
    i, n = 0, len(cmd)
    while i < n:
        c = cmd[i]
        if c in " \t\r":
            i += 1
        elif cmd.startswith("\\\n", i):
            plain = False
            i += 2
        elif c == "#":
            plain = False
            end = cmd.find("\n", i)
            i = n if end < 0 else end
        elif c == "\n":
            tokens.append(("op", "\n", i, i + 1))
            i += 1
            for delimiter, strip_tabs in heredocs:  # heredoc bodies follow the line that opened them
                while i < n:
                    end = cmd.find("\n", i)
                    end = n if end < 0 else end
                    line = cmd[i:end]
                    i = min(end + 1, n)
                    if (line.lstrip("\t") if strip_tabs else line) == delimiter:
                        break
            heredocs = []
        elif any(cmd.startswith(r, i) for r in REDIRECTS):
            op = next(r for r in REDIRECTS if cmd.startswith(r, i))
            tokens.append(("redir", op, i, i + len(op)))
            i += len(op)
            if cmd.startswith("(", i):
                plain = False  # process substitution
        elif any(cmd.startswith(o, i) for o in OPERATORS):
            op = next(o for o in OPERATORS if cmd.startswith(o, i))
            tokens.append(("op", op, i, i + len(op)))
            i += len(op)
        else:
            start = i
            while i < n and cmd[i] not in " \t\r\n;&|()<>":
                if cmd[i] == "\\":
                    if cmd.startswith("\\\n", i):
                        plain = False
                    i += 2
                elif cmd[i] in "'\"`" or (cmd[i] == "$" and i + 1 < n and cmd[i + 1] in "('{"):
                    if cmd[i] == "`" or cmd.startswith("$(", i):
                        plain = False
                    end = skip_quoted(cmd, i)
                    if not closed(cmd, i, end):
                        plain = False
                    i = end
                else:
                    i += 1
            i = min(i, n)
            text = cmd[start:i]
            if text.isdigit() and i < n and cmd[i] in "<>":
                continue  # a file descriptor number, as in 2>&1
            if tokens and tokens[-1][0] == "redir" and tokens[-1][1] in ("<<", "<<-"):
                plain = False
                heredocs.append((unquote(text), tokens[-1][1] == "<<-"))
            tokens.append(("word", unquote(text), start, i))
    return tokens, plain


def simple_commands(tokens):
    """Yields (words, separator before it, scope, start of its first word in the command, first token was a word,
    (start, end) of each word in the command), with redirects and their targets left out. `scope` is a tuple of ids,
    one per open `(`: two commands share a subshell when they have the same scope."""
    words, spans, separator, start, lead_is_word = [], [], None, None, None
    scope, opened = (), 0
    skip_next_word = False
    for kind, value, pos, end in tokens:
        if kind == "op":
            if words:
                yield words, separator, scope, start, lead_is_word, spans
            words, spans, separator, start, lead_is_word = [], [], value, None, None
            if value == "(":
                opened += 1
                scope += (opened,)
            elif value == ")":
                scope = scope[:-1]
            skip_next_word = False
            continue
        if lead_is_word is None:
            lead_is_word = kind == "word"
        if kind == "redir":
            skip_next_word = True
        elif skip_next_word:
            skip_next_word = False
        else:
            if not words:
                start = pos
            words.append(value)
            spans.append((pos, end))
    if words:
        yield words, separator, scope, start, lead_is_word, spans


def skip_env_options(words, i):
    """(index of the command word after `env`'s options and `VAR=x` words, True when an option changes the
    directory: `-C DIR`, `-CDIR`, `--chdir DIR`, `--chdir=DIR`)."""
    moved = False
    while i < len(words):
        w = words[i]
        if ASSIGNMENT.match(w):
            i += 1
        elif w == "--":
            i += 1
            while i < len(words) and ASSIGNMENT.match(words[i]):
                i += 1
            return i, moved
        elif w.startswith("--"):
            name, eq, _ = w.partition("=")
            option = next((o for o in ENV_VALUE_OPTIONS if len(name) > 2 and o.startswith(name)), None)
            moved = moved or option == "--chdir"
            i += 2 if option and not eq else 1
        elif w.startswith("-") and w != "-":
            flags = w[1:]
            takes_value = next((k for k, f in enumerate(flags) if f in ENV_VALUE_FLAGS), None)
            moved = moved or (takes_value is not None and flags[takes_value] == "C")
            i += 2 if takes_value == len(flags) - 1 else 1
        elif w == "-":
            i += 1
        else:
            return i, moved
    return i, moved


def skip_shell_options(words, i):
    """Index of the script word after `bash`/`sh` options, or None when the shell reads a command string (`-c`) or
    stdin (`-s`) instead of a script file."""
    while i < len(words):
        w = words[i]
        if w in ("--", "-"):
            return i + 1
        if w in SHELL_VALUE_OPTIONS:
            i += 2
        elif w.startswith("--"):
            i += 1
        elif len(w) > 1 and w[0] in "-+":
            flags = w[1:]
            if "c" in flags or "s" in flags:
                return None
            i += 1 + flags.count("o") + flags.count("O")
        else:
            return i
    return i


def command_of(words):
    """(command word, its arguments, moved) after `VAR=x`, shell keywords, `env` and `bash`/`sh` with their options,
    or (None, [], moved) when there is none or it is a command string. `moved` is True when `env` changes the
    directory, so the command's repo is unknown."""
    i, moved = 0, False
    while i < len(words) and (ASSIGNMENT.match(words[i]) or words[i] in KEYWORDS):
        i += 1
    while i < len(words) and os.path.basename(words[i]) in SHELLS | {"env"}:
        launcher, i = os.path.basename(words[i]), i + 1
        if launcher == "env":
            i, chdir = skip_env_options(words, i)
            moved = moved or chdir
        else:
            i = skip_shell_options(words, i)
        if i is None:
            return None, [], moved
    if i >= len(words):
        return None, [], moved
    return words[i], words[i + 1:], moved


def base_of(args):
    """(known, base): the last `--base X`, `--base=X`, `-B X`, `-BX` or `-B=X` option in the arguments, None for the
    default branch. Values of the other options in GH_VALUE_OPTIONS/GH_VALUE_FLAGS are skipped, so `--body --base=x`
    sets no base. Not known when the value is missing or holds `$`."""
    base, k = None, 0
    while k < len(args):
        a, k = args[k], k + 1
        if a == "--":
            break
        if a.startswith("--"):
            name, eq, value = a.partition("=")
            if name in GH_VALUE_OPTIONS and not eq:
                value, k = (args[k], k + 1) if k < len(args) else ("$", k)
            if name == "--base":
                base = value
        elif a.startswith("-") and len(a) > 1:
            for j, flag in enumerate(a[1:], 2):
                if flag in GH_VALUE_FLAGS:
                    value = a[j:]
                    value = value[1:] if value.startswith("=") else value
                    if j == len(a):
                        value, k = (args[k], k + 1) if k < len(args) else ("$", k)
                    if flag == "B":
                        base = value
                    break
    return (False, None) if base is not None and (not base or "$" in base) else (True, base)


def find_prs(cmd, cwd):
    """Returns (wrapper PRs, gh PRs, plain, segments). Each PR is (repo, base, known). `segments` is the list of
    simple commands from simple_commands."""
    tokens, plain = tokenize(cmd)
    segments = list(simple_commands(tokens))
    wrappers, ghs = [], []
    rest = list(cmd)  # the command with the words of found PR commands blanked, for the fallback search
    repos = {(): cwd}  # the repo after the last `cd` in each subshell scope; None when a `cd` can't be followed
    for words, _sep, scope, _start, _lead, spans in segments:
        repo = next(repos[scope[:k]] for k in range(len(scope), -1, -1) if scope[:k] in repos)
        name, args, moved = command_of(words)
        if moved:
            repo = None  # `env -C DIR`: the hook does not follow DIR
        is_wrapper = bool(name) and os.path.basename(name).endswith(WRAPPER_SUFFIX)
        is_gh = name == "gh" and args[:2] == ["pr", "create"]
        if is_wrapper or is_gh:
            for a, b in spans[len(words) - len(args) - 1:]:
                if "$(" not in cmd[a:b] and "`" not in cmd[a:b]:  # a substitution may run a real gh pr create
                    rest[a:b] = " " * (b - a)
        if name == "cd":
            target = [a for a in args if a != "--"]
            path = target[0] if target else ""
            if not path or path.startswith("-") or "$" in path or "`" in path:
                repos[scope] = None
            else:
                path = os.path.expanduser(path)
                repos[scope] = path if os.path.isabs(path) else None if repo is None else os.path.join(repo, path)
        elif is_wrapper:
            known, base = base_of(args)
            wrappers.append((repo, base, known and repo is not None))
        elif is_gh:
            known, base = base_of(args[2:])
            ghs.append((repo, base, known and repo is not None))
    if PR_CREATE.search("".join(rest)):
        ghs.append((None, None, False))  # inside a command string, substitution or heredoc: base unknown
    return wrappers, ghs, plain, segments


def direct_handler_runs(cmd, plain, segments):
    """True only when Claude Code surely runs the `Bash(gh pr create*)` handler for this command: a simple command
    outside brackets, after a separator in DIRECT_HANDLER_SEPARATORS, whose text starts `gh pr create` with single
    spaces, in a command line with no compound command (`if`, `{ }`, loops, functions: COMPOUND_WORDS). Anything else
    is False, so the `--wrapper` handler reminds (twice is better than never)."""
    if not plain or any(words[0] in COMPOUND_WORDS for words, *_ in segments):
        return False
    for words, separator, scope, start, lead_is_word, _spans in segments:
        if (separator in DIRECT_HANDLER_SEPARATORS and not scope and lead_is_word
                and words[:3] == ["gh", "pr", "create"] and cmd.startswith("gh pr create", start)):
            return True
    return False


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


def docs_only(repo, base):
    try:
        files = changed_files(repo, base)
    except (RuntimeError, OSError, ValueError, subprocess.SubprocessError, IndexError):
        return False
    return bool(files) and all(os.path.splitext(f)[1].lower() in DOC_EXTENSIONS for f in files)


def all_docs_only(prs):
    """True when every PR is known and docs-only."""
    checked = {}
    for repo, base, known in prs:
        if not known:
            return False
        if (repo, base) not in checked:
            checked[(repo, base)] = docs_only(repo, base)
        if not checked[(repo, base)]:
            return False
    return True


def should_remind(cmd, cwd, wrapper_handler=False):
    """The reminder decision. `wrapper_handler` is the `--wrapper` run: it answers only for a wrapper, and only when
    the `gh pr create` handler does not run for this command."""
    wrappers, ghs, plain, segments = find_prs(cmd, cwd)
    if wrapper_handler and (not wrappers or direct_handler_runs(cmd, plain, segments)):
        return False
    prs = wrappers + ghs
    return bool(prs) and not all_docs_only(prs)


def data_dir(variable):
    """The plugin data folder named by the environment variable, else a per-user folder in the temp folder."""
    return os.environ.get(variable) or os.path.join(
        tempfile.gettempdir(), f"arch-skills-{getattr(os, 'getuid', lambda: 'user')()}")


def pending_dir():
    return os.path.join(data_dir("PLUGIN_DATA"), "pending-pr-reminders")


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


def keep_reminder(data):
    """Keeps the reminder for the conversation's next model call. Returns False when it can't."""
    try:
        path = pending_path(data)
        if path is None:
            return False
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8"):
            pass
    except (OSError, ValueError):
        return False
    return True


def take_reminder(data):
    """True once for a kept reminder; drops reminders older than KEPT_FOR."""
    try:
        drop_old(pending_dir())
        path = pending_path(data)
        if path is None:
            return False
        os.remove(path)
    except (OSError, ValueError):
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


def main(argv):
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
    remind = should_remind(cmd, cwd, wrapper_handler="--wrapper" in argv)
    if is_antigravity:
        out = {"decision": "allow"}
        if remind and not keep_reminder(data):
            out["reason"] = REMINDER
        print(json.dumps(out))
        return
    if remind:
        print(json.dumps({"hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "additionalContext": REMINDER,
        }}))


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except Exception:  # noqa: BLE001 - a reminder hook must never fail the tool call
        pass
    sys.exit(0)
