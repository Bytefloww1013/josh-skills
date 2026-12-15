#!/usr/bin/env python3
"""Claude Code plugin-drift guard for byte-stack.

- SessionStart / UserPromptSubmit: when the loaded plugin root is an installed copy
  and differs from the current install record (or has .orphaned_at), print a
  plain-text warning once per session and installed version naming the versions,
  changed bmode files, and the assets.py check command.
- SessionStart / UserPromptSubmit: when the loaded copy's plugin.json version is
  older than the newest byte-stack its marketplace offers, print a plain-text
  warning once per session and newest version with the update commands. The newest
  version is the higher of the marketplace clone's checkout and its remote HEAD,
  which a `git fetch` reads at most once per BYTE_STACK_UPDATE_CHECK_HOURS (default
  24; 0 turns the check off), so a stale clone still shows a newer release.
- PreToolUse (Write|Edit): deny writing a local versioned byte-stack cache path into
  a script file; warn for Markdown, briefs and cache-shaped paths of unclear origin.
- PreToolUse (Bash): deny only a literal write (echo/printf or a heredoc redirected
  into a file, tee, sh -c of one of these, or sed -i whose `s` replacement or
  addressed a/i/c text holds no command substitution) whose literal data holds a local
  versioned byte-stack cache path. Warn on other commands that may write one (any
  other sed -i among them) and on stale versions; `assets.py check --scan` catches the
  resulting file. Reads are never denied.

The cache matcher, registry decoder, install selection and hash diff live in bmode's
assets.py; this hook only adapts them to Claude events. Set
BYTE_STACK_ALLOW_PINNED_PATHS=1 to permit deliberate pins. It exits 0 and stays silent on malformed input, on a clean
call, and whenever assets.py cannot be loaded.
"""
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time

STATE_TTL_SECONDS = 3 * 86400
SCRIPT_EXTENSIONS = frozenset({
    ".sh", ".bash", ".zsh", ".ksh", ".fish",
    ".py", ".js", ".mjs", ".cjs", ".ts", ".mts", ".cts",
    ".rb", ".pl", ".ps1", ".bat", ".cmd", ".awk", ".sed", ".mk",
})
SCRIPT_NAMES = frozenset({"Makefile", "makefile", "Justfile", "justfile"})
NULL_TARGETS = frozenset({"/dev/null", "/dev/stdout", "/dev/stderr"})
SHELLS = frozenset({"sh", "bash", "zsh", "dash", "ksh"})
INTERPRETERS = frozenset({"python", "python3", "node", "ruby", "perl"})
PREFIX_WORDS = frozenset({"env", "sudo", "command", "nohup", "exec", "time"})
CHECK_CMD = 'python3 "${CLAUDE_PLUGIN_ROOT}/skills/bmode/scripts/assets.py" check'
DENY_SUFFIX = ("Resolve bmode assets with assets.py instead of pinning a cache version directory, "
               "or set BYTE_STACK_ALLOW_PINNED_PATHS=1 for a deliberate pin.")


def load_assets():
    """Import this plugin's bmode assets.py by path; any failure makes the hook fail open."""
    path = Path(__file__).resolve().parents[1] / "skills" / "bmode" / "scripts" / "assets.py"
    sys.dont_write_bytecode = True
    spec = importlib.util.spec_from_file_location("byte_stack_bmode_assets", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def loaded_plugin_root():
    env_root = os.environ.get("CLAUDE_PLUGIN_ROOT", "").strip()
    return Path(env_root) if env_root else Path(__file__).resolve().parents[1]


def session_project(data):
    """The project that selects the Claude Code install: $CLAUDE_PROJECT_DIR, else the event cwd (as record/check)."""
    return os.environ.get("CLAUDE_PROJECT_DIR", "").strip() or data.get("cwd") or ""


def version_of(assets, path, fallback="unknown"):
    parts = assets.cache_path_components(path)
    return parts[2] if parts else fallback


def state_file_for(assets, session_id):
    safe_sid = re.sub(r"[^0-9A-Za-z._-]", "_", str(session_id or "unknown"))[:64] or "unknown"
    state_dir = assets.claude_config_dir() / "plugin-drift-state"
    state_dir.mkdir(parents=True, exist_ok=True)
    return state_dir / f"{safe_sid}.json"


def load_handled(sfile):
    try:
        data = json.loads(sfile.read_text(encoding="utf-8"))
        handled = data.get("warned") if isinstance(data, dict) else None
        return [str(x) for x in handled] if isinstance(handled, list) else []
    except (OSError, ValueError):
        return []


def save_handled(sfile, handled):
    fd, tmp_name = tempfile.mkstemp(prefix=".drift-state-", suffix=".tmp", dir=str(sfile.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps({"warned": handled}) + "\n")
        os.replace(tmp_name, sfile)
    except OSError:
        Path(tmp_name).unlink(missing_ok=True)
    cutoff = time.time() - STATE_TTL_SECONDS
    try:
        for entry in sfile.parent.glob("*.json"):
            if entry.stat().st_mtime < cutoff:
                entry.unlink(missing_ok=True)
    except OSError:
        pass


def handle_session_or_prompt(assets, data):
    plugin_root = loaded_plugin_root()
    installed_copy = assets.cache_path_components(plugin_root) is not None or assets._is_under(
        plugin_root, assets.claude_config_dir() / "plugins")
    if not installed_copy:
        return
    records = assets.discover_claude_installs(cli_fallback=False)
    current = assets.effective_claude_install(records, session_project(data))
    if current is None:
        return
    installed_root = current["plugin_root"]
    orphaned = (plugin_root / ".orphaned_at").exists()
    if plugin_root.resolve() == installed_root.resolve() and not orphaned:
        return

    loaded_ver = version_of(assets, plugin_root)
    installed_ver = current["version"] or version_of(assets, installed_root)
    # Check the once-per-version key before hashing, so repeat prompts cost one registry read.
    key = f"{installed_ver}:{installed_root}"
    sfile = state_file_for(assets, data.get("session_id"))
    handled = load_handled(sfile)
    if key in handled:
        return
    added, changed, removed = assets.diff_hashes(
        assets.collect_skill_hashes(plugin_root / "skills" / "bmode"), assets.collect_skill_hashes(current["skill_root"]))
    save_handled(sfile, handled + [key])
    if not (added or changed or removed or orphaned):
        return

    summary = [f"changed:{rel}" for rel in changed] + [f"added:{rel}" for rel in added] + [f"removed:{rel}" for rel in removed]
    shown = ", ".join(summary[:12]) + (f", and {len(summary) - 12} more" if len(summary) > 12 else "")
    print(
        f"byte-stack plugin drift detected: loaded version {loaded_ver}, installed version {installed_ver}. "
        f"Changed bmode files: {shown or 'none (loaded root marked .orphaned_at)'}. "
        f"Before the next merge or issue boundary, run: {CHECK_CMD} "
        "(add --manifest <manifest> if recorded), re-read each changed file from the new install root "
        "(or run /reload-plugins), apply any new gate, and from then on run record, resolve "
        "and check with the new root's scripts/assets.py."
    )


def manifest_version(text):
    try:
        data = json.loads(text)
    except ValueError:
        return None
    return data.get("version") if isinstance(data, dict) else None


def plugin_source_dir(clone, plugin="byte-stack"):
    """The plugin's folder inside a marketplace clone, from .claude-plugin/marketplace.json."""
    try:
        listing = json.loads((clone / ".claude-plugin" / "marketplace.json").read_text(encoding="utf-8"))
        entry = next(e for e in listing.get("plugins", []) if isinstance(e, dict) and e.get("name") == plugin)
    except (OSError, ValueError, StopIteration, AttributeError):
        return None
    source = entry.get("source")
    if not isinstance(source, str) or not source.startswith("./"):
        return None
    return source[2:].strip("/")


def remote_version(assets, clone, rel, marketplace):
    """Newest version on the clone's remote HEAD, fetched at most once per BYTE_STACK_UPDATE_CHECK_HOURS."""
    try:
        hours = float(os.environ.get("BYTE_STACK_UPDATE_CHECK_HOURS", "24"))
    except ValueError:
        hours = 24.0
    if hours <= 0 or not (clone / ".git").exists():
        return None
    state = assets.claude_config_dir() / "plugin-drift-state" / f"latest-{re.sub(r'[^0-9A-Za-z._-]', '_', marketplace)}.json"
    try:
        cached = json.loads(state.read_text(encoding="utf-8"))
        if time.time() - float(cached.get("checked", 0)) < hours * 3600:
            return cached.get("version")
    except (OSError, ValueError, AttributeError, TypeError):
        pass
    version = None
    try:
        git = ["git", "-C", str(clone)]
        fetched = subprocess.run(git + ["fetch", "--quiet", "origin", "HEAD"], capture_output=True, timeout=4,
                                 env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
        if fetched.returncode == 0:
            shown = subprocess.run(git + ["show", f"FETCH_HEAD:{rel}/.claude-plugin/plugin.json"],
                                   capture_output=True, text=True, timeout=2)
            if shown.returncode == 0:
                version = manifest_version(shown.stdout)
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        state.parent.mkdir(parents=True, exist_ok=True)
        state.write_text(json.dumps({"checked": time.time(), "version": version}) + "\n", encoding="utf-8")
    except OSError:
        pass
    return version


def handle_outdated(assets, data):
    """Warn once per session and newest version when the loaded byte-stack is older than its marketplace offers."""
    plugin_root = loaded_plugin_root()
    parts = assets.cache_path_components(plugin_root)
    if parts is None:
        return
    marketplace, plugin = parts[0], parts[1]
    loaded = assets._manifest_version(plugin_root)

    def numeric_key(version):
        key = assets._codex_version_sort_key(version) if isinstance(version, str) else (0,)
        return key[1] if key[0] == 1 else None

    loaded_key = numeric_key(loaded)
    clone = assets.claude_config_dir() / "plugins" / "marketplaces" / marketplace
    rel = plugin_source_dir(clone, plugin)
    if loaded_key is None or rel is None:
        return
    candidates = [assets._manifest_version(clone / rel), remote_version(assets, clone, rel, marketplace)]
    newer = [(numeric_key(v), v) for v in candidates if numeric_key(v) and numeric_key(v) > loaded_key]
    if not newer:
        return
    latest = max(newer)[1]
    key = f"outdated:{latest}"
    sfile = state_file_for(assets, data.get("session_id"))
    handled = load_handled(sfile)
    if key in handled:
        return
    records = assets.discover_claude_installs(cli_fallback=False)
    current = assets.effective_claude_install(records, session_project(data))
    scope = (current or {}).get("scope") or "user"
    print(
        f"byte-stack is out of date: this session loaded {plugin} {loaded}, but the {marketplace} marketplace offers {latest}. "
        f"The old copy's hooks and skills keep running until you update. Run `claude plugin marketplace update {marketplace}` "
        f"and `claude plugin update {plugin}@{marketplace} --scope {scope}` (from the project folder for a project scope), "
        f"then restart the session. Refresh other harness copies too (for example Antigravity's with `agy plugin install`)."
    )
    save_handled(sfile, handled + [key])


def byte_stack_pins(assets, text):
    """Return [(version, local)] for each versioned byte-stack cache path in text."""
    return [(version, assets.is_local_cache_pin(text, start))
            for _, plugin, version, start in assets.find_pinned_cache_matches(text) if plugin == "byte-stack"]


def substitution_end(text, i):
    """Return the index after the $(...) or `...` span starting at text[i]."""
    close, depth, j = ("`", 1, i + 1) if text[i] == "`" else (")", 1, i + 2)
    while j < len(text) and depth:
        depth += (text[j] == "(" and close == ")") - (text[j] == close)
        j += 1
    return j


def has_local_pin(assets, text, literal=False):
    """Test written data; outside a quoted heredoc a command substitution writes its output, not its text."""
    text, kept, i = text or "", [], 0
    while i < len(text) and not literal:
        if text.startswith("$(", i) or text[i] == "`":
            i = substitution_end(text, i)
        else:
            kept.append(text[i])
            i += 1
    return any(local for _, local in byte_stack_pins(assets, text if literal else "".join(kept)))


def emit(decision=None, context=None):
    out = {"hookEventName": "PreToolUse"}
    if decision:
        out["permissionDecision"] = decision
        out["permissionDecisionReason"] = context
    else:
        out["additionalContext"] = context
    print(json.dumps({"hookSpecificOutput": out}))


def is_script_path(file_path, text):
    path = Path(file_path)
    if path.name in SCRIPT_NAMES or path.suffix.lower() in SCRIPT_EXTENSIONS:
        return True
    return not path.suffix and text.lstrip().startswith("#!")


def handle_write_edit(assets, file_path, text):
    pins = byte_stack_pins(assets, text)
    if not pins:
        return
    if is_script_path(file_path, text) and any(local for _, local in pins):
        emit("deny", "Blocked writing a versioned byte-stack plugin cache path into a script file. " + DENY_SUFFIX)
    else:
        emit(context="Warning: this edit includes a versioned byte-stack plugin cache path. Pinned cache paths go "
                     "stale across plugin updates; prefer assets.py or a <version> placeholder "
                     "(set BYTE_STACK_ALLOW_PINNED_PATHS=1 to silence deliberate pins).")


def tokenize(cmd, mark=None):
    """Split a shell command into words, operators, redirections and heredoc bodies (quotes removed).

    `mark`, a str.translate table, is applied to the text of each single-quoted part, so a caller can tell a `$` the
    shell passes on literally from one it expands.
    """
    tokens, pending, word, i, n = [], [], None, 0, len(cmd)

    def flush():
        nonlocal word
        if word is not None:
            tokens.append(["word", word])
            word = None

    while i < n:
        c = cmd[i]
        if c == "'" or c == '"':
            end = cmd.find(c, i + 1) if c == "'" else re.compile(r'(?:\\.|[^"\\])*"').match(cmd, i + 1)
            if end is None or end == -1:
                raise ValueError("unbalanced quote")
            end = end if c == "'" else end.end() - 1
            part = cmd[i + 1:end]
            word = (word or "") + (part.translate(mark) if mark and c == "'" else part)
            i = end + 1
        elif c == "\\" and i + 1 < n:
            word = (word or "") + ("" if cmd[i + 1] == "\n" else cmd[i + 1])
            i += 2
        elif c == "#" and word is None:
            i = cmd.find("\n", i) if "\n" in cmd[i:] else n
        elif c == "\n":
            flush()
            tokens.append(["op", ";"])
            i += 1
            for delim, strip_tabs, index in pending:
                body = []
                while i < n:
                    end = cmd.find("\n", i)
                    end = n if end == -1 else end
                    line, i = cmd[i:end], end + 1
                    if (line.lstrip("\t") if strip_tabs else line) == delim:
                        break
                    body.append(line)
                tokens[index][1] = "\n".join(body)
            pending = []
        elif c in " \t":
            flush()
            i += 1
        elif c in "<>" or cmd.startswith("&>", i):
            fd = word if word is not None and word.isdigit() and cmd[i - 1].isdigit() else None
            if fd is not None:
                word = None
            flush()
            op = re.compile(r"<<<|<<-|<<|<>|<&|&>>|&>|>>|>&|>\||<|>").match(cmd, i).group()
            i += len(op)
            if op in ("<<", "<<-"):
                m = re.compile(r"[ \t]*(?:'([^']*)'|\"([^\"]*)\"|\\?([^\s;&|<>()]+))").match(cmd, i)
                if not m:
                    raise ValueError("missing heredoc delimiter")
                i = m.end()
                # A quoted or escaped delimiter keeps the body literal: the shell expands nothing in it.
                tokens.append(["stdin", "", m.group(3) is None or m.group(0).lstrip(" \t").startswith("\\")])
                pending.append((next(g for g in m.groups() if g is not None), op == "<<-", len(tokens) - 1))
            else:
                tokens.append(["redir", fd, op])
        elif c in ";&|()":
            flush()
            op = re.compile(r"&&|\|\||;;|\|&|[;&|()]").match(cmd, i).group()
            tokens.append(["op", op])
            i += len(op)
        elif cmd.startswith("$(", i) or c == "`":
            j = substitution_end(cmd, i)
            word = (word or "") + cmd[i:j]
            i = j
        else:
            word = (word or "") + c
            i += 1
    flush()
    return tokens


def pipelines(tokens):
    """Group tokens into pipelines of stages: {"words", "outs", "stdin", "literal", "piped"}."""
    result, stages = [], []
    stage = {"words": [], "outs": [], "stdin": [], "literal": False, "piped": False}
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        if tok[0] == "word":
            stage["words"].append(tok[1])
        elif tok[0] == "stdin":
            stage["stdin"].append(tok[1])
            stage["literal"] = stage["literal"] or tok[2]
        elif tok[0] == "redir":
            _, fd, op = tok
            target = tokens[idx + 1][1] if idx + 1 < len(tokens) and tokens[idx + 1][0] == "word" else None
            if target is not None:
                idx += 1
                if op == "<<<":
                    stage["stdin"].append(target)
                elif op.startswith(("<", ">&")) and (op != ">&" or target.isdigit() or target == "-"):
                    pass
                elif (fd in (None, "1") or op.startswith("&")) and target not in NULL_TARGETS:
                    stage["outs"].append(target)
        elif tok[1] in ("|", "|&"):
            stages.append(stage)
            stage = {"words": [], "outs": [], "stdin": [], "literal": False, "piped": True}
        else:
            stages.append(stage)
            result.append(stages)
            stages, stage = [], {"words": [], "outs": [], "stdin": [], "literal": False, "piped": False}
        idx += 1
    stages.append(stage)
    result.append(stages)
    return result


SED_ADDRESS = r"(?:\d+|\$|/(?:\\.|[^/\\\n])*/)"
SED_TEXT_COMMAND = re.compile(rf"\s*{SED_ADDRESS}(?:\s*,\s*{SED_ADDRESS})?\s*[aic]\\?\n?(.*)", re.S)


def sed_written_text(args):
    """The text sed -i writes: each simple `s` replacement plus the text of simple addressed a, i, c commands.

    Returns None when any expression is neither, so the caller falls back to a warning instead of guessing.
    """
    exprs = [args[k + 1] for k, a in enumerate(args[:-1]) if a in ("-e", "--expression")]
    exprs += [a.split("=", 1)[1] for a in args if a.startswith("--expression=")]
    exprs = exprs or [a for a in args if not a.startswith("-")][:1]
    out = []
    for expr in exprs:
        text_cmd = SED_TEXT_COMMAND.fullmatch(expr)
        if text_cmd:
            out.append(text_cmd.group(1))
            continue
        if len(expr) < 4 or expr[0] != "s" or expr[1].isalnum() or expr[1] in "\\\n":
            return None
        d, parts, cur, k = expr[1], [], "", 2
        while k < len(expr):
            ch = expr[k]
            if ch == "\\" and k + 1 < len(expr):
                cur += expr[k:k + 2]
                k += 2
                continue
            if ch == d:
                parts.append(cur)
                cur = ""
            else:
                cur += ch
            k += 1
        if len(parts) != 2 or not re.fullmatch(r"[gpiIwe0-9]*", cur):
            return None
        out.append(parts[1])
    return out


def classify_bash(assets, cmd, depth=0):
    """Return "deny" for a literal pinned write (redirect, tee, heredoc, or sed -i written text), "warn" for a possible one, else None."""
    try:
        groups = pipelines(tokenize(cmd))
    except ValueError:
        return "warn" if byte_stack_pins(assets, cmd) else None
    verdict = None
    for stages in groups:
        carry, carry_literal = None, False
        for stage in stages:
            words = list(stage["words"])
            while words and (words[0] in PREFIX_WORDS or re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", words[0])):
                words.pop(0)
            head = Path(words[0]).name if words else ""
            args = words[1:]
            in_place = head == "sed" and any(re.fullmatch(r"-[A-Za-z]*i\S*|--in-place\S*", a) for a in args)
            stdin = "\n".join(stage["stdin"]) or (carry if stage["piped"] else None)
            literal = stage["literal"] if stage["stdin"] else (stage["piped"] and carry_literal)
            data, data_literal = None, False
            if head in ("echo", "printf"):
                data = " ".join(args)
            elif head == "cat" and all(a.startswith("-") for a in args):
                data, data_literal = stdin, literal
            elif head == "tee" and has_local_pin(assets, stdin, literal) and [a for a in args if not a.startswith("-") and a not in NULL_TARGETS]:
                return "deny"
            elif in_place:
                # A command substitution may compute the written text, so only a literal pin denies.
                written = sed_written_text(args) or []
                if any(has_local_pin(assets, w, True) and "$(" not in w and "`" not in w for w in written):
                    return "deny"
            elif head in SHELLS and depth < 3:
                flag = next((k for k, a in enumerate(args) if re.fullmatch(r"-[A-Za-z]*c[A-Za-z]*", a)), None)
                inner = args[flag + 1] if flag is not None and flag + 1 < len(args) else (stdin if not args else None)
                inner_verdict = classify_bash(assets, inner, depth + 1) if inner else None
                if inner_verdict == "deny":
                    return "deny"
                verdict = verdict or inner_verdict
            if data is not None and stage["outs"] and has_local_pin(assets, data, data_literal):
                return "deny"
            # Not a literal write, but a pin next to a file write or inline interpreter code may persist one.
            stage_text = "\n".join(words + stage["outs"] + ([stdin] if stdin else []))
            writes = stage["outs"] or in_place or head in ("tee", "dd") or (head in INTERPRETERS and "write" in stage_text.lower())
            if writes and byte_stack_pins(assets, stage_text):
                verdict = "warn"
            carry, carry_literal = data, data_literal
    return verdict


def handle_bash(assets, data, cmd):
    pins = byte_stack_pins(assets, cmd)
    if not pins:
        return
    verdict = classify_bash(assets, cmd)
    if verdict == "deny":
        emit("deny", "Blocked a shell command that writes a versioned byte-stack plugin cache path into a file. " + DENY_SUFFIX)
        return
    notes = []
    if verdict == "warn":
        notes.append("Warning: this command may write a versioned byte-stack plugin cache path into a file; "
                     f"resolve assets with assets.py instead. `{CHECK_CMD} --scan <run dir>` will reject the pin.")
    try:
        records = assets.discover_claude_installs(cli_fallback=False)
    except ValueError:
        records = []
    current_versions = {rec["version"] or version_of(assets, rec["plugin_root"], None) for rec in records} - {None}
    plugin_root = loaded_plugin_root()
    loaded_ver = version_of(assets, plugin_root, None)
    loaded_orphaned = (plugin_root / ".orphaned_at").exists()
    stale = [ver for ver in dict.fromkeys(v for v, _ in pins)
             if (current_versions and ver not in current_versions) or (loaded_orphaned and ver == loaded_ver)]
    if stale:
        current = assets.effective_claude_install(records, session_project(data))
        installed = (current["version"] or version_of(assets, current["plugin_root"])) if current else "newer"
        notes.append(f"Warning: command references stale byte-stack version {', '.join(stale)} "
                     f"(installed version: {installed}). Run {CHECK_CMD} and re-read changed files "
                     "before the next merge or issue boundary.")
    if notes:
        emit(context=" ".join(notes))


def main():
    raw = sys.stdin.read()
    if not raw.strip():
        return
    data = json.loads(raw)
    if not isinstance(data, dict):
        return
    event = data.get("hook_event_name")
    if event in ("SessionStart", "UserPromptSubmit"):
        assets = load_assets()
        handle_session_or_prompt(assets, data)
        handle_outdated(assets, data)
        return
    if event != "PreToolUse" or os.environ.get("BYTE_STACK_ALLOW_PINNED_PATHS", "").strip() == "1":
        return
    tool_name = data.get("tool_name")
    tool_input = data.get("tool_input") if isinstance(data.get("tool_input"), dict) else {}
    if tool_name == "Bash":
        cmd = tool_input.get("command")
        if isinstance(cmd, str) and "byte-stack" in cmd:
            handle_bash(load_assets(), data, cmd)
        return
    file_path = tool_input.get("file_path")
    if tool_name == "Write":
        text = tool_input.get("content")
    elif tool_name == "Edit":
        text = tool_input.get("new_string")
    elif tool_name == "MultiEdit" and isinstance(tool_input.get("edits"), list):
        parts = [e.get("new_string") for e in tool_input["edits"] if isinstance(e, dict)]
        text = "\n".join(parts) if all(isinstance(p, str) for p in parts) else None
    else:
        return
    # A malformed destination or text is not classified (otherwise an empty path looks like a script).
    if isinstance(file_path, str) and file_path.strip() and isinstance(text, str) and "byte-stack" in text:
        handle_write_edit(load_assets(), file_path, text)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        pass
