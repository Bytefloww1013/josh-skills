#!/usr/bin/env python3
"""Self-check for byte-stack's plugin-drift-guard.py.

Usage: python3 check-plugin-drift-guard.py [HOOK]

Runs the hook in an isolated temporary HOME/CLAUDE_CONFIG_DIR and verifies:
- one plain-text warning per session and installed version (naming versions,
  changed files, and the assets.py check command)
- silence when loaded == installed or on a source checkout
- one outdated-install warning per session and newest version when the marketplace
  clone or its remote HEAD offers a newer byte-stack (a real fetch from a local origin,
  cache expiry and a failed fetch); BYTE_STACK_UPDATE_CHECK_HOURS=0 turns the remote check off
- PreToolUse Write|Edit: deny local pins in scripts, warn in Markdown/briefs and
  for cache-shaped fragments of unclear origin, allow placeholders and
  BYTE_STACK_ALLOW_PINNED_PATHS=1
- PreToolUse Bash: reads and fixed-text writes stay silent, literal pinned writes
  deny, other possible writes and stale versions warn
- exit 0 on malformed input and when assets.py cannot be loaded
Hook registration is checked by tests/test_byte_stack_distribution.py.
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

        # 6. PreToolUse Write|Edit: deny local pins in scripts, warn elsewhere, allow placeholders & override.
        pinned_assets = str(old_root / "skills" / "bmode" / "scripts" / "assets.py")
        current_assets = str(new_root / "skills" / "bmode" / "scripts" / "assets.py")

        def decision(out):
            hso = json.loads(out).get("hookSpecificOutput", {}) if out.strip() else {}
            if hso.get("permissionDecision"):
                return hso["permissionDecision"]
            return "warn" if "Warning:" in hso.get("additionalContext", "") else ("silent" if not out else out)

        def tool(name, plugin_root=new_root, extra_env=None, **tool_input):
            rc, out, err = invoke({"hook_event_name": "PreToolUse", "tool_name": name, "tool_input": tool_input},
                                  plugin_root=plugin_root, extra_env=extra_env)
            return (decision(out) if rc == 0 else f"rc={rc}"), out + err

        def expect(label, want, got):
            check(label, got[0] == want, f"want {want}, got {got}")

        script = str(project / "prep.sh")
        expect("Write of a local pin into a .sh script is denied", "deny",
               tool("Write", file_path=script, content=f"#!/bin/sh\npython3 '{current_assets}' list-playbooks\n"))
        expect("Edit of a local pin into a .py script is denied", "deny",
               tool("Edit", file_path=str(project / "helper.py"), old_string="x", new_string=f"ASSETS = '{current_assets}'\n"))
        expect("Write of a local pin into an extensionless shebang script is denied", "deny",
               tool("Write", file_path=str(project / "run-helper"), content=f"#!/usr/bin/env bash\necho '{current_assets}'\n"))
        expect("Write of a local pin into a Markdown brief warns", "warn",
               tool("Write", file_path=str(project / "brief.md"), content=f"Use {current_assets}\n"))
        expect("Write of a placeholder path into a script is silent", "silent",
               tool("Write", file_path=script, content="#!/bin/sh\n# Avoid plugins/cache/<marketplace>/<plugin>/<version>/\n"))
        expect("A malformed file_path with valid script content is silent", "silent",
               tool("Write", file_path={"broken": True}, content=f"#!/bin/sh\npython3 '{current_assets}' check\n"))
        expect("BYTE_STACK_ALLOW_PINNED_PATHS=1 allows a pinned script write", "silent",
               tool("Write", file_path=script, content=f"#!/bin/sh\npython3 '{current_assets}'\n",
                    extra_env={"BYTE_STACK_ALLOW_PINNED_PATHS": "1"}))

        # Hostile neighbours: odd separators after a local prefix still deny; a cache-shaped
        # fragment of unclear origin (URL, unrelated path, bare relative) only warns.
        for label, text, want in (
            ("double slash", "~/.claude/" + cache_rel("josh-skills", "byte-stack", new_ver, "skills", sep="//"), "deny"),
            ("url-encoded slash", "$HOME/.claude/" + cache_rel("josh-skills", "byte-stack", new_ver, "skills", sep="%2F"), "deny"),
            ("placeholder tail", "${CLAUDE_CONFIG_DIR}/" + cache_rel("josh-skills", "byte-stack", new_ver, "<file>"), "deny"),
            ("absolute home cache", "/var/lib/agent/.codex/" + cache_rel("josh-skills", "byte-stack", "2.4.0", "skills"), "deny"),
            ("URL", "https://example.test/" + cache_rel("shop", "byte-stack", "2.4.0", "skills"), "warn"),
            ("unrelated absolute path", "/srv/app/" + cache_rel("shop", "byte-stack", "2.4.0", "skills"), "warn"),
            ("URL with .claude segment", "https://example.test/.claude/" + cache_rel("shop", "byte-stack", "2.4.0"), "warn"),
            ("bare relative fragment", cache_rel("josh-skills", "byte-stack", new_ver, "skills"), "warn"),
            ("URL holding the configured path", "https://example.test" + current_assets, "warn"),
            ("URL query value holding the configured path", "https://example.test/?root=" + current_assets, "warn"),
            ("unrelated directory before the configured path", "/unrelated" + current_assets, "warn"),
            ("remote host before the configured path", "host:" + current_assets, "warn"),
            ("configured path after a quote", "'" + current_assets, "deny"),
        ):
            expect(f"Write hostile neighbour ({label}) in a script: {want}", want,
                   tool("Write", file_path=str(project / "test_routes.py"), content=f'X = "{text}"\n'))

        # 7. PreToolUse Bash: reads and fixed-text writes stay silent; literal pinned writes deny;
        # other forms that may persist a pin warn (check --scan catches the resulting file).
        for label, cmd in (
            ("normal resolve", f'python3 "{current_assets}" resolve playbooks shipping.md'),
            ("normal record --out", f'python3 "{current_assets}" record --out /tmp/m.json'),
            ("normal check with 2>&1", f'python3 "{current_assets}" check 2>&1'),
            ("normal check with 2>/dev/null", f'python3 "{current_assets}" check 2>/dev/null'),
            ("normal check with 2>errors.log", f'python3 "{current_assets}" check 2>errors.log'),
            ("quoted arrow not a redirect", f'rg "->" "{new_root}/skills/bmode/SKILL.md"'),
            ("test then fixed text", f'test -f "{current_assets}" && printf "exists\\n" > status.txt'),
            ("read-only python open", f"""python3 -c 'print(open("{current_assets}").read())'"""),
            ("cat a cached file", f'cat "{new_root}/skills/bmode/SKILL.md" | head -5'),
            ("perl with -M and -I flags", f"perl -Mstrict -Ilib -e 'print \"{current_assets}\"'"),
        ):
            expect(f"Bash allows {label} silently", "silent", tool("Bash", command=cmd))

        for label, cmd in (
            ("heredoc write", f"cat <<'EOF' > prep.sh\npython3 '{current_assets}' list-playbooks\nEOF"),
            ("heredoc after redirect", f"cat > prep.sh <<EOF\nASSETS={current_assets}\nEOF"),
            ("heredoc into tee", f"tee prep.sh >/dev/null <<-EOF\n\tASSETS={current_assets}\n\tEOF"),
            ("echo redirect", f'echo "{current_assets}" > prep.sh'),
            ("echo redirect with 2>&1", f'echo "{current_assets}" > prep.sh 2>&1'),
            ("append redirect", f'printf "%s\\n" "{current_assets}" >> prep.sh'),
            ("test then pinned printf", f'test -f "{current_assets}" && printf "%s\\n" "{current_assets}" > status.txt'),
            ("chained after assets.py", f'python3 "{current_assets}" list-playbooks && echo "{current_assets}" > prep.sh'),
            ("semicolon after assets.py", f'python3 "{current_assets}" list-playbooks; echo "{current_assets}" > prep.sh'),
            ("pipe to tee", f'echo "{current_assets}" | tee prep.sh'),
            ("quoted heredoc keeps a pinned substitution literal",
             f"cat > helper.sh <<'EOF'\nresult=$(python3 \"{current_assets}\" list-playbooks)\nEOF"),
            ("sh -ec redirect", f'sh -ec \'echo "{current_assets}" > prep.sh\''),
            ("dev/null then real redirect", f'echo hi >/dev/null && echo "{current_assets}" > prep.sh'),
            ("sed in-place inserting a pin", f'sed -i "s|X|{current_assets}|" prep.sh'),
            ("sed -e replacement inserting a pin", f'sed -i -e "s#ASSETS=.*#ASSETS={current_assets}#" prep.sh'),
            ("sed in-place insert of a pin", f'sed -i "1i {current_assets}" prep.sh'),
            ("sed in-place append of a pin", f"sed -i '1a ASSETS={current_assets}' helper.sh"),
        ):
            expect(f"Bash denies literal pinned write ({label})", "deny", tool("Bash", command=cmd))

        for label, cmd in (
            ("redirected assets.py output", f'python3 "{current_assets}" resolve playbooks shipping.md > prep.sh'),
            ("python -c write_text", f'python3 -c \'import pathlib; pathlib.Path("prep.sh").write_text("{current_assets}")\''),
            ("python stdin script write", f"python3 - <<'PY'\nfrom pathlib import Path\nPath('h.sh').write_text('{current_assets}')\nPY"),
            ("URL echoed into a file", "echo 'https://example.test/" + cache_rel("shop", "byte-stack", "2.4.0") + "' > urls.txt"),
            ("unbalanced quote", f'echo "{current_assets} > prep.sh'),
            ("substituted file contents", f'echo "$(cat "{new_root}/skills/bmode/SKILL.md")" > copy.md'),
            ("backtick contents into heredoc", f"cat > copy.md <<EOF\n`cat {new_root}/skills/bmode/SKILL.md`\nEOF"),
            ("unquoted heredoc expands a pinned substitution",
             f"cat > helper.sh <<EOF\nresult=$(python3 \"{current_assets}\" list-playbooks)\nEOF"),
            ("sed in-place removing a pin", f'sed -i "s|{current_assets}|assets.py|" prep.sh'),
            ("sed replacement computed by a substitution",
             f'sed -i "s|^ASSETS=.*|ASSETS=$(basename {current_assets})|" helper.sh'),
            ("sed in-place unclassified expression", f'sed -i "/x/{{s|x|{current_assets}|}}" prep.sh'),
        ):
            expect(f"Bash warns without denying ({label})", "warn", tool("Bash", command=cmd))

        rc, out, _ = invoke(
            {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": f'python3 "{pinned_assets}" list-playbooks'}},
            plugin_root=old_root,
        )
        hso = json.loads(out).get("hookSpecificOutput", {}) if out.strip() else {}
        check(
            "Bash referencing stale version warns without denying",
            rc == 0 and "permissionDecision" not in hso and old_ver in hso.get("additionalContext", "") and new_ver in hso.get("additionalContext", ""),
            repr(out),
        )
        expect("BYTE_STACK_ALLOW_PINNED_PATHS=1 allows a Bash write", "silent",
               tool("Bash", command=f'echo "{current_assets}" > prep.sh', extra_env={"BYTE_STACK_ALLOW_PINNED_PATHS": "1"}))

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

        # 9. Without bmode's assets.py beside it, the hook fails open.
        lone = tmp / "lone-hook" / "hooks"
        lone.mkdir(parents=True)
        shutil.copy2(HOOK, lone / HOOK.name)
        proc = subprocess.run(
            [sys.executable, str(lone / HOOK.name)], capture_output=True, text=True, timeout=20,
            input=json.dumps({"hook_event_name": "PreToolUse", "tool_name": "Write",
                              "tool_input": {"file_path": script, "content": f"#!/bin/sh\n{current_assets}\n"}}),
            env={**base_env, "CLAUDE_PLUGIN_ROOT": str(new_root)},
        )
        check("Hook without assets.py fails open (exit 0, no output)", proc.returncode == 0 and proc.stdout == "", repr(proc.stdout))

        # Outdated install: the loaded copy equals the install record, but the marketplace offers a newer release.
        cur_root = make_plugin(claude_dir, "1.4.0", shipping_body="# Shipping\n")
        (cur_root / ".claude-plugin").mkdir()
        (cur_root / ".claude-plugin" / "plugin.json").write_text(json.dumps({"version": "1.4.0"}), encoding="utf-8")
        write_registry(claude_dir, cur_root, "1.4.0")
        clone = claude_dir / "plugins" / "marketplaces" / "josh-skills"
        (clone / ".claude-plugin").mkdir(parents=True)
        (clone / ".claude-plugin" / "marketplace.json").write_text(
            json.dumps({"plugins": [{"name": "byte-stack", "source": "./plugins/byte-stack"}]}), encoding="utf-8")
        listed = clone / "plugins" / "byte-stack" / ".claude-plugin"
        listed.mkdir(parents=True)

        def offer(version):
            listed.joinpath("plugin.json").write_text(json.dumps({"version": version}), encoding="utf-8")

        offer("1.5.0")
        rc, out, _ = invoke({"hook_event_name": "SessionStart", "session_id": "out-1", "cwd": str(project)}, plugin_root=cur_root)
        check("Outdated install warns with both versions and the update commands",
              rc == 0 and "loaded byte-stack 1.4.0" in out and "offers 1.5.0" in out
              and "claude plugin marketplace update josh-skills" in out
              and "claude plugin update byte-stack@josh-skills --scope user" in out, repr(out))
        rc, out, _ = invoke({"hook_event_name": "UserPromptSubmit", "session_id": "out-1", "cwd": str(project)}, plugin_root=cur_root)
        check("Outdated warning is silent after it was given in the session", rc == 0 and out == "", repr(out))
        offer("1.4.0")
        rc, out, _ = invoke({"hook_event_name": "SessionStart", "session_id": "out-2", "cwd": str(project)}, plugin_root=cur_root)
        check("Up-to-date install is silent", rc == 0 and out == "", repr(out))
        (clone / ".git").mkdir()
        state_dir = claude_dir / "plugin-drift-state"
        state_dir.mkdir(exist_ok=True)
        import time as _time
        (state_dir / "latest-josh-skills.json").write_text(
            json.dumps({"checked": _time.time(), "version": "1.6.0"}), encoding="utf-8")
        rc, out, _ = invoke({"hook_event_name": "SessionStart", "session_id": "out-3", "cwd": str(project)}, plugin_root=cur_root)
        check("A newer remote release warns even when the marketplace clone is stale",
              rc == 0 and "offers 1.6.0" in out, repr(out))
        rc, out, _ = invoke({"hook_event_name": "SessionStart", "session_id": "out-4", "cwd": str(project)}, plugin_root=cur_root,
                            extra_env={"BYTE_STACK_UPDATE_CHECK_HOURS": "0"})
        check("BYTE_STACK_UPDATE_CHECK_HOURS=0 turns the remote check off", rc == 0 and out == "", repr(out))

        # Real fetch: the marketplace clone is a git clone of a local origin that moves ahead.
        def git(*args, cwd):
            subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
                           cwd=cwd, check=True, capture_output=True, env={**base_env, "GIT_CONFIG_NOSYSTEM": "1"})

        upstream = tmp / "upstream"
        (upstream / ".claude-plugin").mkdir(parents=True)
        (upstream / ".claude-plugin" / "marketplace.json").write_text(
            json.dumps({"plugins": [{"name": "byte-stack", "source": "./plugins/byte-stack"}]}), encoding="utf-8")
        up_manifest = upstream / "plugins" / "byte-stack" / ".claude-plugin" / "plugin.json"
        up_manifest.parent.mkdir(parents=True)

        def publish(version):
            up_manifest.write_text(json.dumps({"version": version}), encoding="utf-8")
            git("add", "-A", cwd=upstream)
            git("commit", "-q", "-m", version, cwd=upstream)

        git("init", "-q", cwd=upstream)
        publish("1.4.0")
        shutil.rmtree(clone)
        git("clone", "-q", str(upstream), str(clone), cwd=tmp)
        publish("1.8.0")
        latest_state = state_dir / "latest-josh-skills.json"
        latest_state.unlink(missing_ok=True)
        rc, out, _ = invoke({"hook_event_name": "SessionStart", "session_id": "out-5", "cwd": str(project)}, plugin_root=cur_root)
        cached = json.loads(latest_state.read_text(encoding="utf-8"))
        check("A real fetch finds a release newer than the clone's checkout and caches it",
              rc == 0 and "offers 1.8.0" in out and cached.get("version") == "1.8.0", f"{out!r} {cached!r}")
        publish("1.9.0")
        latest_state.write_text(json.dumps({"checked": _time.time() - 25 * 3600, "version": "1.8.0"}), encoding="utf-8")
        rc, out, _ = invoke({"hook_event_name": "SessionStart", "session_id": "out-6", "cwd": str(project)}, plugin_root=cur_root)
        check("An expired cache fetches again", rc == 0 and "offers 1.9.0" in out, repr(out))
        git("remote", "set-url", "origin", str(tmp / "missing-origin"), cwd=clone)
        latest_state.write_text(json.dumps({"checked": _time.time() - 25 * 3600, "version": "1.9.0"}), encoding="utf-8")
        rc, out, _ = invoke({"hook_event_name": "SessionStart", "session_id": "out-7", "cwd": str(project)}, plugin_root=cur_root)
        cached = json.loads(latest_state.read_text(encoding="utf-8"))
        check("A failed fetch stays silent and records no version",
              rc == 0 and out == "" and cached.get("version") is None, f"{out!r} {cached!r}")

    print(f"RESULT: {'PASS' if not failed else f'FAIL ({failed} failed)'}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
