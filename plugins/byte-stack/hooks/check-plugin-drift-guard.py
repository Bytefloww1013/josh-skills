#!/usr/bin/env python3
"""Self-check for byte-stack's plugin-drift-guard.py.

Usage: python3 check-plugin-drift-guard.py [HOOK]

Runs the hook in an isolated temporary HOME/CLAUDE_CONFIG_DIR and verifies:
- one plain-text warning per session and installed version (naming versions,
  changed files, and the assets.py check command)
- silence when loaded == installed or on a source checkout
- PreToolUse Write|Edit: deny pinned paths in scripts, warn in Markdown/briefs,
  allow placeholders, reject hostile neighbours, allow BYTE_STACK_ALLOW_PINNED_PATHS=1
- PreToolUse Bash: allow normal assets.py invocation, deny commands writing a
  pinned path into a file (including hostile neighbours), warn on stale version
- exit 0 on malformed input
- hooks.json registration of plugin-drift-guard.py
"""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

if sys.argv[1:2] in (["-h"], ["--help"]):
    sys.exit(print(__doc__.strip()))

HOOK = Path(sys.argv[1] if len(sys.argv) > 1 else Path(__file__).with_name("plugin-drift-guard.py")).resolve()
HOOKS_JSON = Path(__file__).with_name("hooks.json").resolve()
failed = 0


def check(label, ok, detail=""):
    global failed
    failed += not ok
    print(f"{'PASS' if ok else 'FAIL'}: {label}" + ("" if ok else f" ({detail})"))


def cache_path(root, marketplace, plugin, version, *tail):
    """Construct a cache path without embedding a literal pinned-path string in this script."""
    return root.joinpath("plugins", "cache", marketplace, plugin, version, *tail)


def cache_rel(marketplace, plugin, version, *tail, sep="/"):
    return sep.join(["plugins", "cache", marketplace, plugin, version, *tail])


def make_plugin(claude_dir, version, *, shipping_body, include_pr_script=False, orphaned=False):
    root = cache_path(claude_dir, "josh-skills", "byte-stack", version)
    bmode = root / "skills" / "bmode"
    (bmode / "playbooks").mkdir(parents=True)
    (bmode / "scripts").mkdir(parents=True)
    (bmode / "SKILL.md").write_text("# Bmode\n", encoding="utf-8")
    (bmode / "playbooks" / "shipping.md").write_text(shipping_body, encoding="utf-8")
    (bmode / "scripts" / "assets.py").write_text("# assets\n", encoding="utf-8")
    if include_pr_script:
        (bmode / "scripts" / "pr_review_status.py").write_text("# pr check\n", encoding="utf-8")
    if orphaned:
        (root / ".orphaned_at").write_text("1733350036974", encoding="utf-8")
    return root


def write_registry(claude_dir, install_path, version):
    reg_dir = claude_dir / "plugins"
    reg_dir.mkdir(parents=True, exist_ok=True)
    data = {
        "version": 2,
        "plugins": {
            "byte-stack@josh-skills": [
                {
                    "scope": "user",
                    "installPath": str(install_path),
                    "version": version,
                    "gitCommitSha": f"{version}0000000000000000000000000000",
                }
            ]
        },
    }
    (reg_dir / "installed_plugins.json").write_text(json.dumps(data), encoding="utf-8")


def main():
    with tempfile.TemporaryDirectory(prefix="plugin-drift-check-") as tmp_str:
        tmp = Path(tmp_str)
        home = tmp / "home"
        claude_dir = tmp / "claude"
        project = tmp / "project"
        home.mkdir()
        claude_dir.mkdir()
        project.mkdir()

        old_ver = "ba7edf0e1622"
        new_ver = "171f80800625"
        newer_ver = "282091911736"

        old_root = make_plugin(claude_dir, old_ver, shipping_body="Old shipping.\n", include_pr_script=False, orphaned=True)
        new_root = make_plugin(claude_dir, new_ver, shipping_body="New shipping with pr check.\n", include_pr_script=True)
        newer_root = make_plugin(claude_dir, newer_ver, shipping_body="Newer shipping.\n", include_pr_script=True)
        write_registry(claude_dir, new_root, new_ver)

        base_env = {
            **{k: v for k, v in os.environ.items() if k not in ("BYTE_STACK_ALLOW_PINNED_PATHS", "CLAUDE_PLUGIN_ROOT")},
            "HOME": str(home),
            "CLAUDE_CONFIG_DIR": str(claude_dir),
            "CLAUDE_PROJECT_DIR": str(project),
        }

        def invoke(payload, *, plugin_root=old_root, extra_env=None, raw_input=None):
            env = {**base_env, "CLAUDE_PLUGIN_ROOT": str(plugin_root), **(extra_env or {})}
            stdin_text = raw_input if raw_input is not None else json.dumps(payload)
            proc = subprocess.run(
                [sys.executable, str(HOOK)],
                input=stdin_text,
                capture_output=True,
                text=True,
                timeout=20,
                env=env,
            )
            return proc.returncode, proc.stdout, proc.stderr

        # 1. SessionStart warns once with versions, changed files, and check command; UserPromptSubmit repeats silently.
        rc, out, err = invoke({"hook_event_name": "SessionStart", "session_id": "sess-1", "cwd": str(project)})
        check(
            "SessionStart warns on drift with versions, changed files, and check command",
            rc == 0
            and old_ver in out
            and new_ver in out
            and "playbooks/shipping.md" in out
            and "scripts/pr_review_status.py" in out
            and "assets.py\" check" in out,
            f"rc={rc} out={out!r} err={err!r}",
        )
        rc, out, _ = invoke({"hook_event_name": "UserPromptSubmit", "session_id": "sess-1", "cwd": str(project)})
        check("UserPromptSubmit is silent after same version was warned in session", rc == 0 and out == "", repr(out))

        # 2. A newer installed version warns once again in the same session, then stays silent.
        write_registry(claude_dir, newer_root, newer_ver)
        rc, out, _ = invoke({"hook_event_name": "UserPromptSubmit", "session_id": "sess-1", "cwd": str(project)})
        check(
            "UserPromptSubmit warns once when a newer version is installed in same session",
            rc == 0 and newer_ver in out and old_ver in out,
            repr(out),
        )
        rc, out, _ = invoke({"hook_event_name": "UserPromptSubmit", "session_id": "sess-1", "cwd": str(project)})
        check("UserPromptSubmit stays silent on repeat of newer version", rc == 0 and out == "", repr(out))

        # 3. Different session gets its own warning.
        write_registry(claude_dir, new_root, new_ver)
        rc, out, _ = invoke({"hook_event_name": "SessionStart", "session_id": "sess-2", "cwd": str(project)})
        check("Separate session receives its own drift warning", rc == 0 and new_ver in out, repr(out))

        # 4. Equal loaded and installed roots stay silent.
        rc, out, _ = invoke({"hook_event_name": "SessionStart", "session_id": "sess-3", "cwd": str(project)}, plugin_root=new_root)
        check("Silence on SessionStart when loaded equals installed", rc == 0 and out == "", repr(out))
        rc, out, _ = invoke({"hook_event_name": "UserPromptSubmit", "session_id": "sess-3", "cwd": str(project)}, plugin_root=new_root)
        check("Silence on UserPromptSubmit when loaded equals installed", rc == 0 and out == "", repr(out))

        # 5. Source checkout stays silent even when registry has a different version.
        src_repo = tmp / "src-checkout"
        subprocess.run(["git", "init", "-q", str(src_repo)], check=True)
        src_plugin = src_repo / "plugins" / "byte-stack"
        shutil.copytree(old_root, src_plugin)
        (src_plugin / ".orphaned_at").unlink()
        rc, out, _ = invoke({"hook_event_name": "SessionStart", "session_id": "sess-src", "cwd": str(project)}, plugin_root=src_plugin)
        check("Source checkout stays silent on SessionStart", rc == 0 and out == "", repr(out))

        # 6. PreToolUse Write|Edit: deny scripts, warn Markdown/briefs, allow placeholders & override.
        pinned_assets = str(old_root / "skills" / "bmode" / "scripts" / "assets.py")
        current_assets = str(new_root / "skills" / "bmode" / "scripts" / "assets.py")

        rc, out, _ = invoke(
            {
                "hook_event_name": "PreToolUse",
                "tool_name": "Write",
                "tool_input": {"file_path": str(project / "prep.sh"), "content": f"#!/bin/sh\npython3 '{current_assets}' list-playbooks\n"},
            },
            plugin_root=new_root,
        )
        parsed = json.loads(out) if out.strip() else {}
        check(
            "Write into script file with versioned cache path is denied",
            rc == 0 and parsed.get("hookSpecificOutput", {}).get("permissionDecision") == "deny",
            repr(out),
        )

        rc, out, _ = invoke(
            {
                "hook_event_name": "PreToolUse",
                "tool_name": "Edit",
                "tool_input": {"file_path": str(project / "helper.py"), "new_string": f"ASSETS = '{current_assets}'\n"},
            },
            plugin_root=new_root,
        )
        parsed = json.loads(out) if out.strip() else {}
        check(
            "Edit on .py script with versioned cache path is denied",
            rc == 0 and parsed.get("hookSpecificOutput", {}).get("permissionDecision") == "deny",
            repr(out),
        )

        rc, out, _ = invoke(
            {
                "hook_event_name": "PreToolUse",
                "tool_name": "Write",
                "tool_input": {"file_path": str(project / "run-helper"), "content": f"#!/usr/bin/env bash\necho '{current_assets}'\n"},
            },
            plugin_root=new_root,
        )
        parsed = json.loads(out) if out.strip() else {}
        check(
            "Write into extensionless shebang script with versioned cache path is denied",
            rc == 0 and parsed.get("hookSpecificOutput", {}).get("permissionDecision") == "deny",
            repr(out),
        )

        rc, out, _ = invoke(
            {
                "hook_event_name": "PreToolUse",
                "tool_name": "Write",
                "tool_input": {"file_path": str(project / "brief.md"), "content": f"Use {current_assets}\n"},
            },
            plugin_root=new_root,
        )
        parsed = json.loads(out) if out.strip() else {}
        hso = parsed.get("hookSpecificOutput", {})
        check(
            "Write into Markdown brief warns without denying",
            rc == 0 and "permissionDecision" not in hso and "Warning:" in hso.get("additionalContext", ""),
            repr(out),
        )

        rc, out, _ = invoke(
            {
                "hook_event_name": "PreToolUse",
                "tool_name": "Write",
                "tool_input": {
                    "file_path": str(project / "prep.sh"),
                    "content": "#!/bin/sh\n# Avoid plugins/cache/<marketplace>/<plugin>/<version>/\n",
                },
            },
            plugin_root=new_root,
        )
        check("Write with placeholder path in script is allowed silently", rc == 0 and out == "", repr(out))

        # Hostile neighbours of placeholder path in script must still be denied.
        for label, bad_text in (
            ("double slash", cache_rel("josh-skills", "byte-stack", new_ver, "skills", sep="//")),
            ("url-encoded slash", cache_rel("josh-skills", "byte-stack", new_ver, "skills", sep="%2F")),
            ("real version with placeholder tail", cache_rel("josh-skills", "byte-stack", new_ver, "<file>")),
        ):
            rc, out, _ = invoke(
                {
                    "hook_event_name": "PreToolUse",
                    "tool_name": "Write",
                    "tool_input": {"file_path": str(project / "prep.sh"), "content": f"#!/bin/sh\nX='{bad_text}'\n"},
                },
                plugin_root=new_root,
            )
            parsed = json.loads(out) if out.strip() else {}
            check(
                f"Write hostile neighbour ({label}) in script is denied",
                rc == 0 and parsed.get("hookSpecificOutput", {}).get("permissionDecision") == "deny",
                repr(out),
            )

        rc, out, _ = invoke(
            {
                "hook_event_name": "PreToolUse",
                "tool_name": "Write",
                "tool_input": {"file_path": str(project / "prep.sh"), "content": f"#!/bin/sh\npython3 '{current_assets}'\n"},
            },
            plugin_root=new_root,
            extra_env={"BYTE_STACK_ALLOW_PINNED_PATHS": "1"},
        )
        check("BYTE_STACK_ALLOW_PINNED_PATHS=1 allows pinned script write", rc == 0 and out == "", repr(out))

        # 7. PreToolUse Bash: allow normal assets.py invocation, deny file writes, warn on stale version.
        for label, ok_cmd in (
            ("normal resolve", f'python3 "{current_assets}" resolve playbooks shipping.md'),
            ("normal record --out", f'python3 "{current_assets}" record --out /tmp/m.json'),
            ("normal check with 2>&1", f'python3 "{current_assets}" check 2>&1'),
            ("normal check with 2>/dev/null", f'python3 "{current_assets}" check 2>/dev/null'),
            ("quoted arrow not a redirect", f'rg "->" "{new_root}/skills/bmode/SKILL.md"'),
        ):
            rc, out, _ = invoke(
                {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": ok_cmd}},
                plugin_root=new_root,
            )
            check(f"Bash allows {label} silently", rc == 0 and out == "", repr(out))

        # Bash commands writing pinned paths (including hostile neighbours of assets.py invocation) must be denied.
        for label, bad_cmd in (
            ("heredoc write", f"cat <<'EOF' > prep.sh\npython3 '{current_assets}' list-playbooks\nEOF"),
            ("echo redirect", f'echo "{current_assets}" > prep.sh'),
            ("append redirect", f'printf "%s\\n" "{current_assets}" >> prep.sh'),
            ("chained after assets.py", f'python3 "{current_assets}" list-playbooks && echo "{current_assets}" > prep.sh'),
            ("semicolon after assets.py", f'python3 "{current_assets}" list-playbooks; echo "{current_assets}" > prep.sh'),
            ("redirect assets.py output", f'python3 "{current_assets}" resolve playbooks shipping.md > prep.sh'),
            ("pipe to tee", f'echo "{current_assets}" | tee prep.sh'),
            ("sed in-place", f'sed -i "s|X|{current_assets}|" prep.sh'),
            ("python -c write_text", f'python3 -c \'import pathlib; pathlib.Path("prep.sh").write_text("{current_assets}")\''),
            ("sh -ec redirect", f'sh -ec \'echo "{current_assets}" > prep.sh\''),
            ("dev/null then real redirect", f'echo hi >/dev/null && echo "{current_assets}" > prep.sh'),
        ):
            rc, out, _ = invoke(
                {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": bad_cmd}},
                plugin_root=new_root,
            )
            parsed = json.loads(out) if out.strip() else {}
            check(
                f"Bash denies file-writing command ({label})",
                rc == 0 and parsed.get("hookSpecificOutput", {}).get("permissionDecision") == "deny",
                repr(out),
            )

        # Bash referencing stale version warns without denying.
        rc, out, _ = invoke(
            {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": f'python3 "{pinned_assets}" list-playbooks'}},
            plugin_root=old_root,
        )
        parsed = json.loads(out) if out.strip() else {}
        hso = parsed.get("hookSpecificOutput", {})
        check(
            "Bash referencing stale version warns without denying",
            rc == 0 and "permissionDecision" not in hso and old_ver in hso.get("additionalContext", "") and new_ver in hso.get("additionalContext", ""),
            repr(out),
        )

        # Override allows Bash write.
        rc, out, _ = invoke(
            {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": f'echo "{current_assets}" > prep.sh'}},
            plugin_root=new_root,
            extra_env={"BYTE_STACK_ALLOW_PINNED_PATHS": "1"},
        )
        check("BYTE_STACK_ALLOW_PINNED_PATHS=1 allows Bash write", rc == 0 and out == "", repr(out))

        # 8. Malformed input exits 0 silently.
        for label, bad_in in (
            ("empty stdin", ""),
            ("invalid json", "{not json"),
            ("json list", "[1, 2, 3]"),
            ("missing event", "{}"),
            ("non-dict tool_input", json.dumps({"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": "bad"})),
        ):
            rc, out, _ = invoke({}, raw_input=bad_in)
            check(f"Malformed input ({label}) exits 0 silently", rc == 0 and out == "", f"rc={rc} out={out!r}")

        # 9. hooks.json registers plugin-drift-guard.py on SessionStart, UserPromptSubmit, PreToolUse(Write|Edit), PreToolUse(Bash).
        hooks_cfg = json.loads(HOOKS_JSON.read_text(encoding="utf-8")).get("hooks", {})
        def has_drift_hook(entries, matcher=None):
            for entry in entries:
                if matcher is not None and entry.get("matcher") != matcher:
                    continue
                for h in entry.get("hooks", []):
                    if "plugin-drift-guard.py" in h.get("command", ""):
                        return True
            return False

        check(
            "hooks.json registers plugin-drift-guard.py on SessionStart, UserPromptSubmit, PreToolUse(Write|Edit), PreToolUse(Bash)",
            has_drift_hook(hooks_cfg.get("SessionStart", []))
            and has_drift_hook(hooks_cfg.get("UserPromptSubmit", []))
            and has_drift_hook(hooks_cfg.get("PreToolUse", []), matcher="Write|Edit")
            and has_drift_hook(hooks_cfg.get("PreToolUse", []), matcher="Bash"),
            str(hooks_cfg),
        )

    print(f"RESULT: {'PASS' if not failed else f'FAIL ({failed} failed)'}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
