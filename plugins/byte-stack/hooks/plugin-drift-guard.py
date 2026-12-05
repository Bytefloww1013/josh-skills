#!/usr/bin/env python3
"""Claude Code plugin-drift guard for byte-stack.

- SessionStart / UserPromptSubmit: when the loaded plugin root is an installed copy
  and differs from the current install record (or has .orphaned_at), print a
  plain-text warning once per session and installed version naming the versions,
  changed bmode files, and the assets.py check command.
- PreToolUse (Write|Edit): deny writing a versioned byte-stack cache path into a
  script file, and warn in Markdown or briefs.
- PreToolUse (Bash): deny a command that writes a versioned byte-stack cache path
  into a file, warn when a command references a stale version, and allow the
  normal `python3 "<loaded root>/scripts/assets.py"` invocation.

Set BYTE_STACK_ALLOW_PINNED_PATHS=1 to permit deliberate pins. Always exits 0 on
malformed input and never blocks when clean.
"""
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time

KINDS = ("playbooks", "workflows", "references", "scripts")
STATE_TTL_SECONDS = 3 * 86400
SCRIPT_EXTENSIONS = frozenset({
    ".sh", ".bash", ".zsh", ".ksh", ".fish",
    ".py", ".js", ".mjs", ".cjs", ".ts", ".mts", ".cts",
    ".rb", ".pl", ".ps1", ".bat", ".cmd", ".awk", ".sed", ".mk",
})
SCRIPT_NAMES = frozenset({"Makefile", "makefile", "Justfile", "justfile"})
INLINE_INTERPRETERS = frozenset({"python", "python3", "node", "ruby", "perl", "sh", "bash", "zsh", "dash"})

# Build pattern dynamically so this file never contains a literal versioned cache path.
_SEP = r"(?:(?:\\?/)+|\\+|(?:%2[fF])+)(?:\.(?:(?:\\?/)+|\\+|(?:%2[fF])+))*"
_SEG = r"[A-Za-z0-9._-]+"
_VER = r"(?:[0-9a-fA-F]{7,40}|v?[0-9]+\.[0-9]+(?:\.[0-9]+)?(?:[-+][A-Za-z0-9._-]+)?)"
BYTE_STACK_CACHE_RE = re.compile(
    r"(?:(?<![A-Za-z0-9_-])|(?<=%2f)|(?<=%2F))"
    r"plugins" + _SEP + r"cache" + _SEP
    + r"(?P<marketplace>" + _SEG + r")" + _SEP
    + r"byte-stack" + _SEP
    + r"(?P<version>" + _VER + r")"
    + r"(?=$|[/\\ \"'`\t\r\n;|&)>:,\]}]|%2[fF])"
)
INLINE_WRITE_RE = re.compile(
    r"(?:open\s*\(|write_text|write_bytes|writeFile|appendFile|File\.write|IO\.write|\btee\b|\bsed\s+-i|>)"
)


def claude_config_dir():
    raw = os.environ.get("CLAUDE_CONFIG_DIR", "").strip()
    return Path(raw).expanduser() if raw else Path.home() / ".claude"


def cache_version_from_path(path):
    parts = path.parts
    for idx in range(len(parts) - 4):
        if parts[idx] == "plugins" and parts[idx + 1] == "cache":
            marketplace, plugin, version = parts[idx + 2], parts[idx + 3], parts[idx + 4]
            if plugin == "byte-stack" and marketplace not in ("", ".", "..") and version not in ("", ".", ".."):
                return version
    return None


def is_git_checkout(path):
    if not path.exists():
        return False
    try:
        proc = subprocess.run(
            ["git", "-C", str(path), "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            timeout=5,
            env={**os.environ, "LC_ALL": "C"},
        )
        return proc.returncode == 0
    except Exception:
        return False


def is_installed_copy(plugin_root):
    if cache_version_from_path(plugin_root) is not None:
        return True
    try:
        plugin_root.resolve().relative_to((claude_config_dir() / "plugins").resolve())
        return True
    except (OSError, ValueError):
        pass
    return False


def loaded_plugin_root():
    env_root = os.environ.get("CLAUDE_PLUGIN_ROOT", "").strip()
    if env_root:
        return Path(env_root)
    return Path(__file__).resolve().parent.parent


def _claude_cli_installs():
    claude = shutil.which("claude")
    if not claude:
        return []
    try:
        proc = subprocess.run([claude, "plugin", "list", "--json"], capture_output=True, text=True, timeout=10)
    except Exception:
        return []
    if proc.returncode != 0:
        return []
    try:
        items = json.loads(proc.stdout)
    except ValueError:
        return []
    if not isinstance(items, list):
        return []
    records = []
    for item in items:
        if not isinstance(item, dict):
            continue
        pid = item.get("id")
        if not isinstance(pid, str) or (pid != "byte-stack" and not pid.startswith("byte-stack@")):
            continue
        install_path = item.get("installPath")
        if isinstance(install_path, str) and install_path.strip():
            records.append({
                "install_path": Path(install_path),
                "version": item.get("version") if isinstance(item.get("version"), str) and item["version"].strip() else None,
                "scope": item.get("scope") if isinstance(item.get("scope"), str) else None,
                "project_path": item.get("projectPath") if isinstance(item.get("projectPath"), str) else None,
            })
    return records


def read_claude_installs():
    reg_path = claude_config_dir() / "plugins" / "installed_plugins.json"
    if not os.path.lexists(reg_path):
        return []
    try:
        raw = reg_path.read_text(encoding="utf-8")
    except OSError:
        return _claude_cli_installs()
    try:
        data = json.loads(raw)
    except ValueError:
        return []
    plugins = data.get("plugins") if isinstance(data, dict) else None
    if not isinstance(plugins, dict):
        return []
    records = []
    for pid, entries in plugins.items():
        if pid != "byte-stack" and not pid.startswith("byte-stack@"):
            continue
        entry_list = [entries] if isinstance(entries, dict) else entries
        if not isinstance(entry_list, list):
            continue
        for rec in entry_list:
            if not isinstance(rec, dict):
                continue
            install_path = rec.get("installPath")
            if isinstance(install_path, str) and install_path.strip():
                records.append({
                    "install_path": Path(install_path),
                    "version": rec.get("version") if isinstance(rec.get("version"), str) and rec["version"].strip() else None,
                    "scope": rec.get("scope") if isinstance(rec.get("scope"), str) else None,
                    "project_path": rec.get("projectPath") if isinstance(rec.get("projectPath"), str) else None,
                })
    return records


def select_current_install(records, cwd_str):
    if not records:
        return None
    if cwd_str:
        try:
            cwd_resolved = Path(cwd_str).resolve()
            for rec in records:
                pp = rec.get("project_path")
                if pp:
                    try:
                        cwd_resolved.relative_to(Path(pp).resolve())
                        return rec
                    except (OSError, ValueError):
                        continue
        except OSError:
            pass
    for rec in records:
        if rec.get("scope") == "user":
            return rec
    return records[0]


def hash_bmode_tree(plugin_root):
    skill_root = plugin_root / "skills" / "bmode"
    if not skill_root.is_dir() or skill_root.is_symlink():
        return None
    skill_md = skill_root / "SKILL.md"
    if not skill_md.is_file() or skill_md.is_symlink():
        return None
    hashes = {"SKILL.md": hashlib.sha256(skill_md.read_bytes()).hexdigest()}
    for kind in KINDS:
        base = skill_root / kind
        if not base.is_dir() or base.is_symlink():
            continue
        for path in sorted(base.rglob("*")):
            rel_kind = path.relative_to(base)
            if any(part.startswith(".") or part == "__pycache__" for part in rel_kind.parts):
                continue
            if path.is_symlink() or not path.is_file():
                continue
            try:
                if not stat.S_ISREG(path.stat().st_mode):
                    continue
                hashes[path.relative_to(skill_root).as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
            except OSError:
                continue
    return hashes


def diff_trees(old_hashes, new_hashes):
    if old_hashes is None or new_hashes is None:
        return [], [], []
    added = sorted(k for k in new_hashes if k not in old_hashes)
    removed = sorted(k for k in old_hashes if k not in new_hashes)
    changed = sorted(k for k in old_hashes if k in new_hashes and old_hashes[k] != new_hashes[k])
    return added, changed, removed


def state_file_for(session_id):
    safe_sid = re.sub(r"[^0-9A-Za-z._-]", "_", str(session_id or "unknown"))[:64] or "unknown"
    state_dir = claude_config_dir() / "plugin-drift-state"
    state_dir.mkdir(parents=True, exist_ok=True)
    return state_dir / f"{safe_sid}.json"


def prune_old_state(state_dir):
    cutoff = time.time() - STATE_TTL_SECONDS
    try:
        for entry in state_dir.glob("*.json"):
            if entry.is_file() and entry.stat().st_mtime < cutoff:
                entry.unlink(missing_ok=True)
    except OSError:
        pass


def load_warned(sfile):
    try:
        data = json.loads(sfile.read_text(encoding="utf-8"))
        warned = data.get("warned") if isinstance(data, dict) else None
        return [str(x) for x in warned] if isinstance(warned, list) else []
    except (OSError, ValueError):
        return []


def save_warned(sfile, warned):
    payload = json.dumps({"warned": warned}) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".drift-state-", suffix=".tmp", dir=str(sfile.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
        os.replace(tmp_path, sfile)
    except Exception:
        tmp_path.unlink(missing_ok=True)


def handle_session_or_prompt(data):
    plugin_root = loaded_plugin_root()
    if not is_installed_copy(plugin_root) or is_git_checkout(plugin_root):
        return
    records = read_claude_installs()
    current = select_current_install(records, data.get("cwd") or os.environ.get("CLAUDE_PROJECT_DIR") or "")
    if current is None:
        return
    installed_root = current["install_path"]
    try:
        same_root = plugin_root.resolve() == installed_root.resolve()
    except OSError:
        same_root = str(plugin_root) == str(installed_root)
    orphaned = (plugin_root / ".orphaned_at").exists()
    if same_root and not orphaned:
        return

    loaded_hashes = hash_bmode_tree(plugin_root)
    installed_hashes = hash_bmode_tree(installed_root)
    added, changed, removed = diff_trees(loaded_hashes, installed_hashes)
    if not (added or changed or removed or orphaned):
        return

    loaded_ver = cache_version_from_path(plugin_root) or "unknown"
    installed_ver = current["version"] or cache_version_from_path(installed_root) or "unknown"
    dedupe_key = f"{installed_ver}:{installed_root}"

    sfile = state_file_for(data.get("session_id"))
    warned = load_warned(sfile)
    if dedupe_key in warned:
        return
    warned.append(dedupe_key)
    save_warned(sfile, warned)
    prune_old_state(sfile.parent)

    changed_summary = []
    for rel in changed:
        changed_summary.append(f"changed:{rel}")
    for rel in added:
        changed_summary.append(f"added:{rel}")
    for rel in removed:
        changed_summary.append(f"removed:{rel}")
    if len(changed_summary) > 12:
        shown = ", ".join(changed_summary[:12]) + f", and {len(changed_summary) - 12} more"
    elif changed_summary:
        shown = ", ".join(changed_summary)
    else:
        shown = "none (loaded root marked .orphaned_at)"

    print(
        f"byte-stack plugin drift detected: loaded version {loaded_ver}, installed version {installed_ver}. "
        f"Changed bmode files: {shown}. "
        "Before the next merge or issue boundary, run: "
        'python3 "${CLAUDE_PLUGIN_ROOT}/skills/bmode/scripts/assets.py" check '
        "(add --manifest <manifest> if recorded), re-read each changed file from the new install root "
        "(or run /reload-plugins), apply any new gate, and re-record the manifest."
    )


def find_byte_stack_versions(text):
    versions = []
    for match in BYTE_STACK_CACHE_RE.finditer(text):
        marketplace = match.group("marketplace")
        if marketplace in (".", ".."):
            continue
        versions.append(match.group("version"))
    return versions


def is_script_path(file_path, text):
    p = Path(file_path) if file_path else Path("")
    if p.name in SCRIPT_NAMES:
        return True
    suffix = p.suffix.lower()
    if suffix in SCRIPT_EXTENSIONS:
        return True
    if suffix in (".md", ".mdx", ".markdown", ".txt", ".rst"):
        return False
    if not suffix and text.lstrip().startswith("#!"):
        return True
    return False


def deny(reason):
    print(json.dumps({
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }))


def warn_pre_tool(text):
    print(json.dumps({
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "additionalContext": text,
        }
    }))


def handle_write_edit(tool_name, tool_input):
    file_path = tool_input.get("file_path") if isinstance(tool_input.get("file_path"), str) else ""
    if tool_name == "Write":
        text = tool_input.get("content") if isinstance(tool_input.get("content"), str) else ""
    elif tool_name == "Edit":
        text = tool_input.get("new_string") if isinstance(tool_input.get("new_string"), str) else ""
    elif tool_name == "MultiEdit":
        edits = tool_input.get("edits") if isinstance(tool_input.get("edits"), list) else []
        text = "\n".join(e.get("new_string", "") for e in edits if isinstance(e, dict) and isinstance(e.get("new_string"), str))
    else:
        return
    versions = find_byte_stack_versions(text)
    if not versions:
        return
    if is_script_path(file_path, text):
        deny(
            "Blocked writing a versioned byte-stack plugin cache path into a script file. "
            "Resolve bmode assets through assets.py instead of pinning a cache version directory, "
            "or set BYTE_STACK_ALLOW_PINNED_PATHS=1 for a deliberate pin."
        )
    else:
        warn_pre_tool(
            "Warning: this Markdown/text edit includes a versioned byte-stack plugin cache path. "
            "Pinned cache paths go stale across plugin updates; prefer assets.py or a <version> placeholder "
            "(set BYTE_STACK_ALLOW_PINNED_PATHS=1 to silence deliberate pins)."
        )


def _strip_quotes_for_redirections(cmd):
    """Replace quoted literals with spaces while preserving unquoted shell operators."""
    out = []
    idx = 0
    length = len(cmd)
    in_single = False
    in_double = False
    while idx < length:
        ch = cmd[idx]
        if in_single:
            if ch == "'":
                in_single = False
            out.append(" ")
            idx += 1
        elif in_double:
            if ch == "\\" and idx + 1 < length:
                out.append("  ")
                idx += 2
            elif ch == '"':
                in_double = False
                out.append(" ")
                idx += 1
            else:
                out.append(" ")
                idx += 1
        else:
            if ch == "\\" and idx + 1 < length:
                out.append("  ")
                idx += 2
            elif ch == "'":
                in_single = True
                out.append(" ")
                idx += 1
            elif ch == '"':
                in_double = True
                out.append(" ")
                idx += 1
            else:
                out.append(ch)
                idx += 1
    return "".join(out)


def _has_file_redirection(cmd):
    """Return True when cmd contains an unquoted output redirection to anything other than /dev/null or an fd."""
    unquoted = _strip_quotes_for_redirections(cmd)
    idx = 0
    length = len(unquoted)
    while idx < length:
        ch = unquoted[idx]
        # Skip input heredoc / herestring (<<, <<-, <<<) and process substitution <( / >(
        if ch == "<":
            if idx + 1 < length and unquoted[idx + 1] == ">":
                # Read-write redirection `<>` opens target for writing.
                rest = cmd[idx + 2 :].lstrip()
                target = re.split(r"[\s;|&)]", rest, maxsplit=1)[0].strip("'\"")
                if target != "/dev/null":
                    return True
                idx += 2
                continue
            idx += 1
            continue
        if ch == ">":
            if idx + 1 < length and unquoted[idx + 1] == "(":
                idx += 2
                continue
            if idx + 1 < length and unquoted[idx + 1] == ">":
                op_end = idx + 2
            elif idx + 1 < length and unquoted[idx + 1] == "|":
                op_end = idx + 2
            else:
                op_end = idx + 1
            # Check for fd duplication like `>&1` or `2>&1` (when immediately preceded by `>`).
            if op_end < length and unquoted[op_end] == "&":
                after_amp = unquoted[op_end + 1 :].lstrip()
                if after_amp[:1].isdigit() or after_amp[:1] == "-":
                    idx = op_end + 1
                    continue
                # Otherwise `>&file` redirects stdout+stderr to a file.
                rest = cmd[op_end + 1 :].lstrip()
                target = re.split(r"[\s;|&)]", rest, maxsplit=1)[0].strip("'\"")
                if target != "/dev/null":
                    return True
                idx = op_end + 1
                continue
            rest = cmd[op_end:].lstrip()
            target = re.split(r"[\s;|&)]", rest, maxsplit=1)[0].strip("'\"")
            if target != "/dev/null":
                return True
            idx = op_end
            continue
        idx += 1
    return False


def command_writes_file(cmd):
    """Return True if a Bash command writes output into a file."""
    if _has_file_redirection(cmd):
        return True
    unquoted = _strip_quotes_for_redirections(cmd)
    for seg in re.split(r"&&|\|\||;|\||\n|\$\(|[`()]", unquoted):
        words = seg.strip(" \t{}").split()
        while words and (re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", words[0]) or words[0] in ("env", "sudo", "command", "nohup")):
            if words[0] == "env":
                words = words[1:]
                while words and (words[0].startswith("-") or re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", words[0])):
                    words = words[1:]
            else:
                words = words[1:]
        if not words:
            continue
        head = Path(words[0]).name
        if head in ("tee", "sponge"):
            return True
        if head == "sed" and any(w == "--in-place" or w.startswith("--in-place=") or re.fullmatch(r"-[A-Za-z]*i[A-Za-z0-9._-]*", w) for w in words[1:]):
            return True
        if head == "perl" and any(re.fullmatch(r"-[A-Za-z]*i[A-Za-z0-9._-]*", w) for w in words[1:]):
            return True
        if head == "dd":
            # Check raw cmd for `of=<target>` where target != /dev/null.
            for match in re.finditer(r"\bof=([^\s;|&)]+)", cmd):
                if match.group(1).strip("'\"") != "/dev/null":
                    return True
        if head in INLINE_INTERPRETERS and any(re.fullmatch(r"-[A-Za-z]*[ce]", w) for w in words[1:]):
            if INLINE_WRITE_RE.search(cmd):
                return True
    return False


def handle_bash(data, tool_input):
    cmd = tool_input.get("command") if isinstance(tool_input.get("command"), str) else ""
    versions = find_byte_stack_versions(cmd)
    if not versions:
        return
    if command_writes_file(cmd):
        deny(
            "Blocked a shell command that writes a versioned byte-stack plugin cache path into a file. "
            "Resolve bmode assets dynamically with assets.py instead of writing a versioned cache path, "
            "or set BYTE_STACK_ALLOW_PINNED_PATHS=1 for a deliberate pin."
        )
        return

    # Non-writing command: warn if any referenced version is stale or orphaned.
    records = read_claude_installs()
    current = select_current_install(records, data.get("cwd") or os.environ.get("CLAUDE_PROJECT_DIR") or "")
    current_versions = set()
    for rec in records:
        ver = rec.get("version") or cache_version_from_path(rec["install_path"])
        if ver:
            current_versions.add(ver)
    plugin_root = loaded_plugin_root()
    loaded_ver = cache_version_from_path(plugin_root)
    loaded_orphaned = (plugin_root / ".orphaned_at").exists()

    stale = []
    for ver in dict.fromkeys(versions):
        if current_versions and ver not in current_versions:
            stale.append(ver)
        elif loaded_orphaned and loaded_ver and ver == loaded_ver:
            stale.append(ver)

    if stale:
        installed_label = (current["version"] or cache_version_from_path(current["install_path"])) if current else "newer"
        warn_pre_tool(
            f"Warning: command references stale byte-stack version {', '.join(stale)} "
            f"(installed version: {installed_label}). "
            'Run python3 "${CLAUDE_PLUGIN_ROOT}/skills/bmode/scripts/assets.py" check '
            "and re-read changed files before the next merge or issue boundary."
        )


def main():
    raw = sys.stdin.read()
    if not raw.strip():
        return
    data = json.loads(raw)
    if not isinstance(data, dict):
        return
    event = data.get("hook_event_name")
    if event in ("SessionStart", "UserPromptSubmit"):
        handle_session_or_prompt(data)
        return
    if event == "PreToolUse":
        if os.environ.get("BYTE_STACK_ALLOW_PINNED_PATHS", "").strip() == "1":
            return
        tool_name = data.get("tool_name")
        tool_input = data.get("tool_input") if isinstance(data.get("tool_input"), dict) else {}
        if tool_name in ("Write", "Edit", "MultiEdit"):
            handle_write_edit(tool_name, tool_input)
        elif tool_name == "Bash":
            handle_bash(data, tool_input)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        pass
