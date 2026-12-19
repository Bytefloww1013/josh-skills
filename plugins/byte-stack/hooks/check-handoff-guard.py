#!/usr/bin/env python3
"""Check the handoff guard on sample sessions: each model's notices at the points its own window gives, subagents ignored,
HANDOFF_AT=0 switching it off, the settings rank, and the pending block, a saved (gitignored) or committed handoff, KEEP
pruning and the paste-back working.

Also: handoffs from other sessions sharing handoff/ are never recorded, end the pending state or get pruned while live.
Also: delegate calls (Task, Agent, MCP delegate tools) change neither the handoff point nor what the guard allows, the Bash
and Read output caps, and the report-read gate.

Usage: python3 check-handoff-guard.py [HOOK]
  HOOK  the handoff-guard.py to run (default: the one beside this file), e.g. a project's .claude/hooks/handoff-guard.py copy

It runs the hook as Claude Code does (one event as JSON on stdin) in a throwaway HOME, git project and session ids, with user
settings shaped like the real ones (modelSettings: 150000 for one 1M-default model and 335000 for two others; a 1M-default
model, a 200k legacy model and an unknown model are left out, to get their model's own window),
so no live session's state or settings are read or changed. Prints one PASS/FAIL line per check; exits 0 only if all pass.
"""
import json, os, re, shlex, shutil, subprocess, sys, tempfile, time
from datetime import datetime, timezone
from pathlib import Path

if sys.argv[1:2] in (["-h"], ["--help"]):
    sys.exit(print(__doc__.strip()))
HOOK = Path(sys.argv[1] if len(sys.argv) > 1 else Path(__file__).with_name("handoff-guard.py")).resolve()
CHECK_REPORT = HOOK.parent.parent / "skills" / "bmode" / "references" / "briefs" / "check-report.py"
RESERVE = 33_000  # Claude Code autocompacts at window - min(maxOutputTokens, 20000) - 13000
WINDOWS = {"claude-opus-5-5": 335_000, "claude-fable-5-2": 335_000, "claude-sonnet-5-5": 150_000}  # named by the sample user settings
DEFAULTS = {"claude-haiku-5-5": 1_000_000, "claude-haiku-4-5-20251001": 200_000, "claude-model-1": 200_000}  # left out: their model's own window
PRIMARY_MODEL, SECONDARY_MODEL, COMPACT_MODEL = WINDOWS
DEFAULT_1M_MODEL, LEGACY_200K_MODEL, UNKNOWN_MODEL = DEFAULTS
home = Path(tempfile.mkdtemp(prefix="handoff-check-"))
project = home / "project"
states = home / ".claude" / "handoff-state"
failed = 0


def check(label, ok, detail=""):
    global failed
    failed += not ok
    print(f"{'PASS' if ok else 'FAIL'}: {label}" + ("" if ok else f" ({detail})"))


def points(window):
    autocompact = window - RESERVE
    return autocompact, autocompact - 35_000


def usage(tokens):
    return {"input_tokens": 3, "cache_creation_input_tokens": 1000, "cache_read_input_tokens": tokens - 1053, "output_tokens": 50}


def reply(model, tokens, sidechain=False):
    return {"type": "assistant", "isSidechain": sidechain, "message": {"model": model, "usage": usage(tokens)}}


def advisor_reply(model, before, after, read):
    """A response that called the advisor, shaped like Claude Code 2.1.322's: the top-level fields add up both message
    iterations (before + after), the advisor's own read is a separate iteration."""
    its = [{**usage(before), "type": "message"}, {"input_tokens": read, "output_tokens": 9000, "type": "advisor_message", "model": SECONDARY_MODEL}, {**usage(after), "type": "message"}]
    total = {"input_tokens": 6, "cache_creation_input_tokens": 2000, "cache_read_input_tokens": before + after - 2006, "output_tokens": 100}
    return {"type": "assistant", "message": {"model": model, "usage": {**total, "iterations": its}}}


def boundary(pre):
    stamp = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    return {"type": "system", "subtype": "compact_boundary", "timestamp": stamp, "compactMetadata": {"trigger": "auto", "preTokens": pre}}


def write(path, entries):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(e) + "\n" for e in [{"type": "user", "message": {"role": "user", "content": "go on"}}, *entries]))
    return str(path)


def transcript(sid, model, tokens, *more):
    return write(home / f"{sid}.jsonl", [reply(model, tokens), *more])


def run_raw(event, sid, env=None, root=None, hook=HOOK, cwd=None, **fields):
    """Run the hook on one event in root (default: the sample project); return (exit code, stdout, stderr)."""
    root = root or project
    data = {"hook_event_name": event, "session_id": sid, "cwd": str(root), **fields}
    drop = ("CLAUDE_CODE_AUTO_COMPACT_WINDOW", "CLAUDE_AUTOCOMPACT_PCT_OVERRIDE", "CLAUDE_CODE_DISABLE_1M_CONTEXT",
            "CLAUDE_CODE_MAX_CONTEXT_TOKENS", "CLAUDE_CODE_MAX_OUTPUT_TOKENS")  # a developer's shell may hold these
    base = {k: v for k, v in os.environ.items() if not k.startswith("HANDOFF_") and k not in drop}
    out = subprocess.run([sys.executable, str(hook)], input=json.dumps(data), capture_output=True, text=True, timeout=30, cwd=cwd,
                         env={**base, "HOME": str(home), "CLAUDE_PROJECT_DIR": str(root), **(env or {})})
    return out.returncode, out.stdout, out.stderr


def run(event, sid, env=None, root=None, **fields):
    """run_raw for the events that answer in JSON; return (its JSON output or None, stderr)."""
    _, stdout, err = run_raw(event, sid, env, root, **fields)
    return (json.loads(stdout) if stdout.strip() else None), err


def context(out):
    return ((out or {}).get("hookSpecificOutput") or {}).get("additionalContext", "")


def state(sid):
    f = states / f"{sid}.json"
    return json.loads(f.read_text()) if f.exists() else None


def tag(sid):
    return "".join(c for c in sid if c.isalnum())[:8]


def required(out, tokens, autocompact):
    text = context(out)
    return text.startswith("HANDOFF REQUIRED") and f"context is {tokens} tokens" in text and f"autocompact runs at {autocompact}." in text and "byte-handoff skill" in text


project.mkdir(parents=True)
subprocess.run(["git", "init", "-q", str(project)], check=True)
(project / ".gitignore").write_text("handoff/\n")
(home / ".claude").mkdir()
(home / ".claude" / "settings.json").write_text(json.dumps({"modelSettings": {m: {"autoCompactWindow": w} for m, w in WINDOWS.items()}}))
print(f"hook: {HOOK}\nhome: {home}")

# Each model: nothing 1 token short of its handoff point, then HANDOFF REQUIRED at it, with its own autocompact point.
for model, window in {**WINDOWS, **DEFAULTS}.items():
    autocompact, handoff_at = points(window)
    sid = f"check-{model}"
    out, err = run("UserPromptSubmit", sid, transcript_path=transcript(sid, model, handoff_at - 1))
    check(f"{model}: no notice at {handoff_at - 1} tokens", out is None and state(sid) is None and not err, err or context(out))
    out, err = run("PostToolUse", sid, tool_name="Read", transcript_path=transcript(sid, model, handoff_at))
    s = state(sid) or {}
    check(f"{model}: HANDOFF REQUIRED at {handoff_at} (window {window}, autocompact {autocompact})",
          required(out, handoff_at, autocompact) and s.get("status") == "pending" and s.get("at") == handoff_at and not err, err or context(out) or s)

# A subagent's events carry an agent_id: never measured, never blocked.
primary_ac, primary_at = points(WINDOWS[PRIMARY_MODEL])
out, err = run("PostToolUse", "check-subagent", agent_id="a1", tool_name="Read", transcript_path=transcript("check-subagent", SECONDARY_MODEL, 900_000))
check("subagent: no notice and no state past every point", out is None and state("check-subagent") is None and not err, err or context(out))
out, err = run("PreToolUse", f"check-{PRIMARY_MODEL}", agent_id="a1", tool_name="Edit", tool_input={"file_path": str(project / "app.py")})
check("subagent: not blocked while the main thread's handoff is pending", out is None and not err, err or out)

# The overrides: HANDOFF_AT=0 switches the guard off; HANDOFF_AT and HANDOFF_WINDOW move the points.
out, err = run("UserPromptSubmit", "check-off", env={"HANDOFF_AT": "0"}, transcript_path=transcript("check-off", PRIMARY_MODEL, 900_000))
check("HANDOFF_AT=0: no notice and no state", out is None and state("check-off") is None and not err, err or context(out))
out, err = run("UserPromptSubmit", "check-at", env={"HANDOFF_AT": "100000"}, transcript_path=transcript("check-at", COMPACT_MODEL, 100_000))
check(f"HANDOFF_AT=100000: HANDOFF REQUIRED at 100000 on {COMPACT_MODEL}", required(out, 100_000, points(150_000)[0]) and not err, err or context(out))
ac, at = points(400_000)
out, err = run("UserPromptSubmit", "check-window", env={"HANDOFF_WINDOW": "400000"}, transcript_path=transcript("check-window", UNKNOWN_MODEL, at))
check(f"HANDOFF_WINDOW=400000: unknown model's notice at {at}, autocompact {ac}", required(out, at, ac) and not err, err or context(out))

# Settings rank, as Claude Code merges them: in one file a modelSettings entry beats its top-level autoCompactWindow, and the
# project's local settings come before its .claude/settings.json, which comes before the user's.
(project / ".claude").mkdir()
(project / ".claude" / "settings.json").write_text(json.dumps({"autoCompactWindow": 300_000, "modelSettings": {COMPACT_MODEL: {"autoCompactWindow": 180_000}}}))
for label, model, window in (("project modelSettings 180000 beats its own top-level 300000 and the user's 150000", COMPACT_MODEL, 180_000),
                             ("project top-level 300000 beats the user's modelSettings 335000", SECONDARY_MODEL, 300_000)):
    ac, at = points(window)
    sid = f"check-rank-{model}"
    out, err = run("UserPromptSubmit", sid, transcript_path=transcript(sid, model, at))
    check(f"{label}: {model}'s notice at {at}", required(out, at, ac) and not err, err or context(out))
(project / ".claude" / "settings.local.json").write_text(json.dumps({"autoCompactWindow": 250_000}))
ac, at = points(250_000)
out, err = run("UserPromptSubmit", "check-local", transcript_path=transcript("check-local", COMPACT_MODEL, at))
check(f"settings.local.json top-level 250000 beats the project's modelSettings: {COMPACT_MODEL}'s notice at {at}", required(out, at, ac) and not err, err or context(out))
ac, at = points(200_000)
out, err = run("UserPromptSubmit", "check-rank-cap", transcript_path=transcript("check-rank-cap", LEGACY_200K_MODEL, at))
check(f"project top-level 300000 on {LEGACY_200K_MODEL}: capped at the model's 200000, notice at {at}", required(out, at, ac) and not err, err or context(out))
shutil.rmtree(project / ".claude")

# Env vars and settings values Claude Code itself reads (CLAUDE_CODE_AUTO_COMPACT_WINDOW beats every setting).
ac, at = points(200_000)
out, err = run("UserPromptSubmit", "check-no1m", env={"CLAUDE_CODE_DISABLE_1M_CONTEXT": "1"}, transcript_path=transcript("check-no1m", DEFAULT_1M_MODEL, at))
check(f"CLAUDE_CODE_DISABLE_1M_CONTEXT=1 on {DEFAULT_1M_MODEL}: notice at {at}", required(out, at, ac) and not err, err or context(out))
out, err = run("UserPromptSubmit", "check-envwin", env={"CLAUDE_CODE_AUTO_COMPACT_WINDOW": "200k"}, transcript_path=transcript("check-envwin", PRIMARY_MODEL, at))
check(f"CLAUDE_CODE_AUTO_COMPACT_WINDOW=200k beats the user's {PRIMARY_MODEL} 335000: notice at {at}", required(out, at, ac) and not err, err or context(out))
out, err = run("UserPromptSubmit", "check-pct", env={"CLAUDE_AUTOCOMPACT_PCT_OVERRIDE": "50"}, transcript_path=transcript("check-pct", COMPACT_MODEL, 30_000))
check(f"CLAUDE_AUTOCOMPACT_PCT_OVERRIDE=50 on {COMPACT_MODEL} 150000: autocompact 65000, notice at 30000", required(out, 30_000, 65_000) and not err, err or context(out))
(project / ".claude").mkdir()
(project / ".claude" / "settings.json").write_text(json.dumps({"autoCompactWindow": "auto"}))
ac, at = points(1_000_000)
out, err = run("UserPromptSubmit", "check-auto", transcript_path=transcript("check-auto", PRIMARY_MODEL, at))
check(f"autoCompactWindow \"auto\" in the project: {PRIMARY_MODEL}'s own 1M beats the user's 335000, notice at {at}", required(out, at, ac) and not err, err or context(out))
primary_prefix = PRIMARY_MODEL.rsplit("-", 1)[0]
(project / ".claude" / "settings.json").write_text(json.dumps({"modelSettings": {primary_prefix: {"autoCompactWindow": 150_000}}}))
out, err = run("UserPromptSubmit", "check-exactkey-low", transcript_path=transcript("check-exactkey-low", PRIMARY_MODEL, points(150_000)[1]))
check(f"modelSettings key {primary_prefix} is not {PRIMARY_MODEL}: no notice at 82000", out is None and state("check-exactkey-low") is None and not err, err or context(out))
out, err = run("UserPromptSubmit", "check-exactkey", transcript_path=transcript("check-exactkey", PRIMARY_MODEL, primary_at))
check(f"modelSettings key {primary_prefix} is not {PRIMARY_MODEL}: the user's 335000 applies, notice at {primary_at}", required(out, primary_at, primary_ac) and not err, err or context(out))
shutil.rmtree(project / ".claude")

# Output tokens count: a reply of 266000 read + 1000 created + 3 input + 1000 output is 267000.
entry = {"type": "assistant", "message": {"model": PRIMARY_MODEL, "usage": {"input_tokens": 3, "cache_creation_input_tokens": 1000, "cache_read_input_tokens": 266_000 - 1003, "output_tokens": 1000}}}
out, err = run("UserPromptSubmit", "check-output", transcript_path=write(home / "check-output.jsonl", [entry]))
check(f"output tokens counted: 267000 on {PRIMARY_MODEL} gives HANDOFF REQUIRED", required(out, primary_at, primary_ac) and not err, err or context(out))

# The ceiling: the last auto compaction's preTokens lowers the autocompact point (here from 302000 to 150000).
out, err = run("UserPromptSubmit", "check-ceiling", transcript_path=transcript("check-ceiling", PRIMARY_MODEL, 140_000, boundary(150_000), reply(PRIMARY_MODEL, 115_000)))
check("ceiling: a compaction at 150000 puts the notice at 115000, autocompact 150000", required(out, 115_000, 150_000) and not err, err or context(out))

# Root and path: Claude Code's project folder, not the cwd's own git root, holds handoff/, and the path is named once.
nested = project / "nested"
nested.mkdir()
subprocess.run(["git", "init", "-q", str(nested)], check=True)
nenv = {"CLAUDE_PROJECT_DIR": str(project)}
sid = "check-nested"
out, err = run("UserPromptSubmit", sid, root=nested, env=nenv, transcript_path=transcript(sid, PRIMARY_MODEL, primary_at))
s = state(sid) or {}
pat = re.compile(re.escape(str(project / "handoff")) + r"/handoff-\d{8}-\d{6}-" + tag(sid) + r"\.md")
path = s.get("path", "")
check("nested repo: state path is <project>/handoff/handoff-<stamp>-<tag>.md and the notice names it", bool(pat.fullmatch(path)) and path in context(out) and not err, err or (path, context(out)))
out, err = run("PreToolUse", sid, root=nested, env=nenv, tool_name="Edit", tool_input={"file_path": str(project / "app.py")})
deny = ((out or {}).get("hookSpecificOutput") or {}).get("permissionDecision")
reason = ((out or {}).get("hookSpecificOutput") or {}).get("permissionDecisionReason", "")
check("nested repo: an Edit is denied and the deny names the same path", deny == "deny" and path in reason and not err, err or out)
out, err = run("PreToolUse", sid, root=nested, env=nenv, tool_name="Write", tool_input={"file_path": path})
check("nested repo: a Write to that path is allowed", out is None and not err, err or out)

# Pending: other tools are denied, handoff work isn't; a saved handoff ends it and the oldest beyond KEEP (3) are pruned.
sid = f"check-{PRIMARY_MODEL}"
out, _ = run("PreToolUse", sid, tool_name="Edit", tool_input={"file_path": str(project / "app.py")})
check("pending: an Edit outside handoff/ is denied", (out or {}).get("hookSpecificOutput", {}).get("permissionDecision") == "deny", out)
out, _ = run("PreToolUse", sid, tool_name="Bash", tool_input={"command": "git status && mkdir -p handoff"})
check("pending: handoff shell work is allowed", out is None, out)
handoffs = project / "handoff"
handoffs.mkdir()
for n in range(1, 4):
    old = handoffs / f"handoff-20260101-00000{n}.md"
    old.write_text("old\n")
    os.utime(old, (time.time() - 3600, time.time() - 3600))
new = handoffs / "handoff-20260102-000000.md"
new.write_text("# Handoff\n- Goal: the sample task\n")
out, err = run("PostToolUse", sid, tool_name="Write", tool_input={"file_path": str(new)})
s = state(sid) or {}
kept = sorted(p.name for p in handoffs.glob("handoff-*.md"))
check("saved: status done, handoff recorded, newest 3 kept",
      context(out).startswith("Handoff saved") and s.get("status") == "done" and s.get("handoff") == str(new) and len(kept) == 3 and new.name in kept and not err, err or (context(out), s, kept))

# Where handoff/ is committed: a commit touching it ends the pending state, and nothing is pruned.
repo = home / "committed"
subprocess.run(["git", "init", "-q", str(repo)], check=True)
author = {"GIT_AUTHOR_NAME": "check", "GIT_AUTHOR_EMAIL": "check@example.invalid", "GIT_COMMITTER_NAME": "check", "GIT_COMMITTER_EMAIL": "check@example.invalid"}
out, err = run("UserPromptSubmit", "check-committed", root=repo, transcript_path=transcript("check-committed", PRIMARY_MODEL, primary_at))
pending = required(out, primary_at, primary_ac) and not err
(repo / "handoff").mkdir()
names = [f"handoff-20260101-00000{n}.md" for n in range(1, 4)] + [f"handoff-20260101-000000-{tag('check-committed')}.md"]


def commit(*files):
    for f in files:
        (repo / "handoff" / f).write_text("# Handoff\n")
    for cmd in (["add", "handoff"], ["commit", "-q", "-m", "docs: handoff"]):
        subprocess.run(["git", "-C", str(repo), *cmd], check=True, env={**os.environ, "HOME": str(home), **author})


commit(*names[:3])  # other sessions' handoffs, committed while this one is pending
out, err = run("PostToolUse", "check-committed", root=repo, tool_name="Bash", tool_input={"command": "git commit"})
check("committed: another session's handoff commit leaves this one pending", out is None and (state("check-committed") or {}).get("status") == "pending" and not err, err or context(out))
commit(names[3])
out, err = run("PostToolUse", "check-committed", root=repo, tool_name="Bash", tool_input={"command": "git commit"})
s = state("check-committed") or {}
kept = sorted(p.name for p in (repo / "handoff").glob("handoff-*.md"))
check("committed: this session's tagged commit ends it, its own file recorded (not the newest name), nothing pruned",
      pending and context(out).startswith("Handoff committed") and s.get("status") == "done" and s.get("handoff") == str(repo / "handoff" / names[3]) and kept == sorted(names) and not err,
      err or (context(out), s, kept))

# The main thread's autocompact with its handoff saved: PreCompact lets it run, tells the summarizer to continue from the handoff
# and leaves a marker; SessionStart(compact) goes by the marker: it deletes the state (re-arming the guard) and pastes the handoff.
code, out, err = run_raw("PreCompact", sid, trigger="auto", transcript_path=transcript(sid, PRIMARY_MODEL, primary_ac))
check("main compact: PreCompact with a saved handoff lets it run, names the handoff and marks the compaction",
      code == 0 and str(new) in out and "never list writing or checking it" in out and (state(sid) or {}).get("compacting") and not err, err or (code, out, state(sid)))
out, err = run("SessionStart", sid, source="compact", transcript_path=transcript(sid, PRIMARY_MODEL, primary_ac))
check("main compact: handoff pasted back as Previous context (no deferral note), state deleted",
      context(out).startswith("Previous context") and "the sample task" in context(out) and "don't write it again" not in context(out) and state(sid) is None and not err,
      err or context(out) or state(sid))


def done_session(sid):
    """A session whose handoff is saved (status done) at the primary model's handoff point."""
    run("UserPromptSubmit", sid, transcript_path=transcript(sid, PRIMARY_MODEL, primary_at))
    (handoffs / f"handoff-{sid}.md").write_text("# Handoff\n- Goal: the sample task\n")
    run("PostToolUse", sid, tool_name="Write", tool_input={"file_path": str(handoffs / f"handoff-{sid}.md")}, transcript_path=transcript(sid, PRIMARY_MODEL, primary_at))
    return (state(sid) or {}).get("status") == "done"


def pre(sid, tokens, model=PRIMARY_MODEL, trigger="auto", **fields):
    """PreCompact for a session whose last reply read `tokens`; return (exit code, stdout, stderr)."""
    return run_raw("PreCompact", sid, trigger=trigger, transcript_path=transcript(sid, model, tokens), **fields)


def save_handoff(sid, tokens):
    """Write the session's own handoff where the guard named it (the state's path) and let the Write event end the pending state."""
    path = Path(state(sid)["path"])
    path.parent.mkdir(exist_ok=True)
    path.write_text("# Handoff\n- Goal: the sample task\n")
    run("PostToolUse", sid, tool_name="Write", tool_input={"file_path": str(path)}, transcript_path=transcript(sid, PRIMARY_MODEL, tokens))
    return path


STARTS = "Instructions from the handoff guard: no handoff was saved"
SAVED = "Instructions from the handoff guard: this session saved a handoff at"

# A compaction without a PreCompact before it (a subagent's, or Claude Code before 2.1.323) leaves no marker: SessionStart(compact)
# does nothing, and the next main-thread event finds the compaction in the main transcript, pastes the handoff, re-arms the guard.
sid = "check-markerless-compact"
ok = done_session(sid)
out, err = run("SessionStart", sid, source="compact", transcript_path=transcript(sid, PRIMARY_MODEL, primary_ac))
check("compact with no marker: no paste, state kept", ok and out is None and (state(sid) or {}).get("status") == "done" and not err, err or context(out) or state(sid))
out, err = run("PostToolUse", sid, tool_name="Read", transcript_path=transcript(sid, PRIMARY_MODEL, primary_ac, boundary(primary_ac + 1000), reply(PRIMARY_MODEL, 30_000)))
check("compact with no marker: the next event pastes the handoff and re-arms the guard",
      context(out).startswith("Previous context") and "the sample task" in context(out) and state(sid) is None and not err, err or context(out))

# PreCompact: an auto compaction before the handoff is saved is put off (exit 2), then the model is told once.
sid = "check-defer"
code, out, err = pre(sid, 303_000)
s = state(sid) or {}
pattern = re.escape(str(project / "handoff")) + r"/handoff-\d{8}-\d{6}-" + tag(sid) + r"\.md"
check("defer: an auto compaction with no handoff is put off, state pending, path named",
      code == 2 and not out and s.get("status") == "pending" and s.get("defers") == 1 and s.get("deferred_at") == 303_000 and re.fullmatch(pattern, s.get("path", "")), (code, out, err, s))
out, err = run("PostToolUse", sid, tool_name="Read", transcript_path=transcript(sid, PRIMARY_MODEL, 305_000))
s = state(sid) or {}
check("defer: the next event says the autocompact is due now, naming that path, once",
      context(out).startswith("HANDOFF REQUIRED: the autocompact is due now") and s.get("path", "x") in context(out) and s.get("told") and not err, err or context(out) or s)
out, err = run("PostToolUse", sid, tool_name="Read", transcript_path=transcript(sid, PRIMARY_MODEL, 305_000))
check("defer: the second event says nothing more", out is None and not err, err or context(out))

# Growth: a deferral lasts while the context stays within 25k of the first block.
sid = "check-defer-growth"
codes = [pre(sid, t)[0] for t in (303_000, 327_999)]
check("growth: blocked at 303000 and 327999 (25k less 1)", codes == [2, 2], codes)
code, out, err = pre(sid, 328_000)
s = state(sid) or {}
check("growth: 328000 is let through, with the stand-in summary instructions and the marker", code == 0 and out.startswith(STARTS) and s.get("compacting") and s.get("standin"), (code, out, err, s))

# Count: at most 12 deferrals, then the compaction runs; SessionStart says the summary stands in for the handoff.
sid = "check-defer-count"
codes = [pre(sid, 303_000)[0] for _ in range(12)]
check("count: 12 requests are put off", codes == [2] * 12, codes)
code, out, err = pre(sid, 303_000)
check("count: the 13th runs, with the stand-in instructions", code == 0 and out.startswith(STARTS), (code, out, err))
out, err = run("SessionStart", sid, source="compact", transcript_path=transcript(sid, PRIMARY_MODEL, 303_000))
check("count: SessionStart says the summary stands in, and deletes the state",
      context(out).startswith("The compaction ran before this session's handoff was saved") and state(sid) is None and not err, err or context(out) or state(sid))

# A handoff saved after the first block: the next PreCompact lets the compaction run with instructions to continue from it, and
# SessionStart pastes it with the note not to write it again and to run the skill's step 2 checks.
sid = "check-defer-saved"
pre(sid, 303_000)
path = save_handoff(sid, 305_000)
check("saved after a block: the guard sees it done", (state(sid) or {}).get("status") == "done" and (state(sid) or {}).get("handoff") == str(path), state(sid))
code, out, err = pre(sid, 303_500)
check("saved after a block: the compaction runs, its instructions name the handoff", code == 0 and str(path) in out and "never list writing or checking it" in out and (state(sid) or {}).get("compacting"), (code, out, err))
out, err = run("SessionStart", sid, source="compact", transcript_path=transcript(sid, PRIMARY_MODEL, 303_500))
text = context(out)
check("saved after a block: pasted as Previous context, with the deferral note, state deleted",
      text.startswith("Previous context") and "the sample task" in text and "don't write it again" in text and "step 2" in text and state(sid) is None and not err, err or text or state(sid))

# A normal save (no deferral), and a subagent's SessionStart(compact) (agent_id) that must not touch the main thread's state.
sid = "check-compact-agent"
done_session(sid)
code, out, err = pre(sid, primary_ac)
out, err = run("SessionStart", sid, source="compact", agent_id="a1", transcript_path=transcript(sid, PRIMARY_MODEL, primary_ac))
check("SessionStart with an agent_id: no output, state kept", out is None and (state(sid) or {}).get("compacting") and not err, err or context(out) or state(sid))
out, err = run("SessionStart", sid, source="compact", transcript_path=transcript(sid, PRIMARY_MODEL, primary_ac))
check("normal save: pasted without the deferral note, state deleted",
      context(out).startswith("Previous context") and "don't write it again" not in context(out) and state(sid) is None and not err, err or context(out) or state(sid))

# A manual /compact never blocks: with no handoff it adds nothing; with one it adds the instructions, unless the user gave their own.
sid = "check-manual"
pre(sid, 303_000)
code, out, err = pre(sid, 303_000, trigger="manual")
check("manual while pending: exit 0, no output", code == 0 and not out.strip(), (code, out, err))
save_handoff(sid, 305_000)
code, out, err = pre(sid, 303_000, trigger="manual")
check("manual with a saved handoff: the handoff instructions", code == 0 and out.startswith(SAVED), (code, out, err))
code, out, err = pre(sid, 303_000, trigger="manual", custom_instructions="keep the tests")
check("manual with a saved handoff and the user's own instructions: no output", code == 0 and not out.strip(), (code, out, err))
sid = "check-manual-off"
code, out, err = pre(sid, 100_000, trigger="manual")
check("manual with the state off: exit 0, no output", code == 0 and not out.strip(), (code, out, err))
out, err = run("SessionStart", sid, source="compact", transcript_path=transcript(sid, PRIMARY_MODEL, 100_000))
check("manual compact: SessionStart pastes nothing and deletes the state", out is None and state(sid) is None and not err, err or context(out) or state(sid))

# A subagent's PreCompact, the switch HANDOFF_DEFER=0 and a full window with no room left (autocompact 10k below the hard limit).
sid = "check-pre-agent"
code, out, err = pre(sid, 303_000, agent_id="a1")
check("PreCompact with an agent_id: exit 0, no output, no state", code == 0 and not out.strip() and state(sid) is None, (code, out, err))
sid = "check-defer-off"
code, out, err = run_raw("PreCompact", sid, env={"HANDOFF_DEFER": "0"}, trigger="auto", transcript_path=transcript(sid, PRIMARY_MODEL, 303_000))
check("HANDOFF_DEFER=0: not blocked, stand-in instructions", code == 0 and out.startswith(STARTS), (code, out, err))
sid = "check-1m-full"
code, out, err = pre(sid, 967_000, model=DEFAULT_1M_MODEL)
check(f"{DEFAULT_1M_MODEL} at 967000 (window 1000000, no room): not blocked, stand-in instructions", code == 0 and out.startswith(STARTS), (code, out, err))

# Compacted while a handoff is still pending (none written): the guard re-arms, nothing to paste, tools unblocked.
sid = "check-pending-compact"
run("UserPromptSubmit", sid, transcript_path=transcript(sid, PRIMARY_MODEL, primary_at))
after = transcript(sid, PRIMARY_MODEL, primary_at, boundary(primary_ac), reply(PRIMARY_MODEL, 30_000))
out, err = run("PreToolUse", sid, tool_name="Edit", tool_input={"file_path": str(project / "app.py")}, transcript_path=after)
out2, err2 = run("PostToolUse", sid, tool_name="Edit", transcript_path=after)
check("pending compact: tool allowed, guard re-armed, nothing pasted", out is None and out2 is None and state(sid) is None and not (err or err2), err or err2 or out or out2)

# An advisor call: the response's top-level usage adds up both its message iterations (about twice the context); the guard
# counts the last one only (Nov 12 2026: a 172k context read as 352k fired the handoff early).
sid = "check-advisor"
out, err = run("UserPromptSubmit", sid, transcript_path=transcript(sid, PRIMARY_MODEL, 1000, advisor_reply(PRIMARY_MODEL, 172_000, 175_000, 177_000)))
check("advisor: 175k context (347k summed) gives no notice", out is None and state(sid) is None and not err, err or context(out))
out, err = run("UserPromptSubmit", sid, transcript_path=transcript(sid, PRIMARY_MODEL, 1000, advisor_reply(PRIMARY_MODEL, primary_at - 4000, primary_at, 200_000)))
check(f"advisor: HANDOFF REQUIRED at {primary_at} from the last iteration", required(out, primary_at, primary_ac) and not err, err or context(out))

# Parallel sessions in one checkout share handoff/ (Nov 13 2026: another session's handoff-20261113-003000.md was recorded for
# this session's 001459). Only this session's own handoff counts, whatever the names or times of the others.
shared = home / "shared"
subprocess.run(["git", "init", "-q", str(shared)], check=True)
(shared / ".gitignore").write_text("handoff/\n")
(shared / "handoff").mkdir()
mine, other = "check-parallel-mine", "check-parallel-other"
run("UserPromptSubmit", mine, root=shared, transcript_path=transcript(mine, PRIMARY_MODEL, primary_at))
theirs = shared / "handoff" / "handoff-20261113-003000.md"
theirs.write_text("# Handoff\n- Goal: the other session's task\n")
out, err = run("PostToolUse", mine, root=shared, tool_name="Read", transcript_path=transcript(mine, PRIMARY_MODEL, primary_at))
check("parallel: another session's new handoff leaves this one pending", out is None and (state(mine) or {}).get("status") == "pending" and not err, err or context(out) or state(mine))
own = shared / "handoff" / "handoff-20261113-001459.md"
own.write_text("# Handoff\n- Goal: this session's task\n")
out, err = run("PostToolUse", mine, root=shared, tool_name="Write", tool_input={"file_path": str(own)}, transcript_path=transcript(mine, PRIMARY_MODEL, primary_at))
s = state(mine) or {}
check("parallel: this session's Write is recorded, not the later-named file of another session",
      context(out).startswith("Handoff saved") and s.get("handoff") == str(own) and not err, err or (context(out), s))
run_raw("PreCompact", mine, root=shared, trigger="auto", transcript_path=transcript(mine, PRIMARY_MODEL, primary_ac))
out, err = run("SessionStart", mine, root=shared, source="compact", transcript_path=transcript(mine, PRIMARY_MODEL, primary_ac))
check("parallel: its own handoff is the one pasted back", "this session's task" in context(out) and "other session" not in context(out) and not err, err or context(out))

# A handoff written by shell with this session's tag counts; the other session's live handoff and this one survive pruning,
# which goes by mtime, not by name.
run("UserPromptSubmit", other, root=shared, transcript_path=transcript(other, PRIMARY_MODEL, primary_at))
tagged = shared / "handoff" / f"handoff-20261113-002000-{tag(other)}.md"
tagged.write_text("# Handoff\n- Goal: the other session's task\n")
out, err = run("PostToolUse", other, root=shared, tool_name="Bash", tool_input={"command": f"cat > {tagged}"}, transcript_path=transcript(other, PRIMARY_MODEL, primary_at))
check("tagged: a shell-written handoff named with the session tag is recorded", (state(other) or {}).get("handoff") == str(tagged) and not err, err or context(out) or state(other))
for n in range(4):  # newer handoffs from finished sessions, named after this session's
    f = shared / "handoff" / f"handoff-20261113-01{n}000.md"
    f.write_text("old\n")
    os.utime(f, (time.time() - 60 + n, time.time() - 60 + n))
for f in (own, theirs, tagged):
    os.utime(f, (time.time() - 3600, time.time() - 3600))
sid3 = "check-parallel-third"
run("UserPromptSubmit", sid3, root=shared, transcript_path=transcript(sid3, PRIMARY_MODEL, primary_at))
third = shared / "handoff" / f"handoff-20261113-020000-{tag(sid3)}.md"
third.write_text("# Handoff\n")
run("PostToolUse", sid3, root=shared, tool_name="Bash", tool_input={"command": "true"}, transcript_path=transcript(sid3, PRIMARY_MODEL, primary_at))
left = {p.name for p in (shared / "handoff").glob("handoff-*.md")}
# `own` belonged to `mine`, which compacted above: its state is gone, so the handoff is no longer live and goes by mtime.
check("prune: live sessions' handoffs kept, the rest cut to the newest 3 by mtime",
      {tagged.name, third.name} <= left and theirs.name not in left and own.name not in left and len(left) == 4, sorted(left))

# Delegate calls change nothing: a main thread with many Task, Agent or MCP delegate calls gets the same handoff point as any
# other session, and its delegate tools are never denied, after the handoff or after the compaction.


def call(name):
    """A main-thread assistant entry that calls one tool."""
    return {"type": "assistant", "isSidechain": False,
            "message": {"model": PRIMARY_MODEL, "content": [{"type": "tool_use", "id": "toolu_fixture", "name": name, "input": {}}], "usage": usage(50_000)}}


def calls_transcript(sid, tokens, names=("Agent", "mcp__host__delegate_task", "Task", "Agent")):
    return write(home / f"{sid}.jsonl", [*(call(n) for n in names), reply(PRIMARY_MODEL, tokens)])


def hso(out):
    return (out or {}).get("hookSpecificOutput") or {}


def denied(out):
    return hso(out).get("permissionDecision") == "deny"


def side_files(sid):
    return sorted(p.name for p in states.glob(f"{sid}*") if p.suffix != ".json")


sid = "check-delegates"
notices = []
for tokens in (53_521, 120_000, 170_000, 200_000, primary_at - 1, primary_at):
    out, err = run("PostToolUse", sid, tool_name="Read", transcript_path=calls_transcript(sid, tokens))
    if context(out) or err:
        notices.append((tokens, (context(out) or err).split(":")[0]))
check(f"delegates: a session with 4 delegate calls gets nothing below {primary_at} and the plain HANDOFF REQUIRED at it",
      notices == [(primary_at, "HANDOFF REQUIRED")] and (state(sid) or {}).get("at") == primary_at, notices)
for tool in ("mcp__host__delegate_task", "Agent", "Task"):
    out, err = run("PreToolUse", sid, tool_name=tool, tool_input={})
    check(f"delegates: {tool} is blocked while pending like any other tool", denied(out) and "only handoff work" in hso(out).get("permissionDecisionReason", "") and not err, err or out)
save_handoff(sid, primary_at)
check("delegates: the handoff saved ends the pending state", (state(sid) or {}).get("status") == "done", state(sid))
for tool in ("mcp__host__delegate_task", "Agent", "Task"):
    out, err = run("PreToolUse", sid, tool_name=tool, tool_input={})
    check(f"delegates: {tool} is allowed after the handoff", out is None and not err, err or out)
out, err = run("PostToolUse", sid, tool_name="Agent", transcript_path=calls_transcript(sid, primary_at + 3000))
check("delegates: more delegate calls after the handoff send no notice", out is None and not err, err or context(out))
run_raw("PreCompact", sid, trigger="auto", transcript_path=calls_transcript(sid, primary_ac))
run("SessionStart", sid, source="compact", transcript_path=calls_transcript(sid, primary_ac))
out, err = run("PreToolUse", sid, tool_name="mcp__host__delegate_task", tool_input={})
check("delegates: after the compaction delegate tools are allowed", state(sid) is None and out is None and not err, err or out)
check("delegates: no side file beside the state (no .budget, .budget.lock or .wrap-up)", side_files(sid) == [], side_files(sid))

# The Bash output cap: a 5 KB result becomes 4 KB (first 3/4, last 1/4, marker), the other result keys come back as they were.
five = "".join(f"line {n:04d} " + "x" * 40 + "\n" for n in range(100))[:5120]
resp = {"stdout": five, "stderr": "", "interrupted": False, "isImage": False, "noOutputExpected": False}
sid = "check-cap"
out, err = run("PostToolUse", sid, tool_name="Bash", tool_input={"command": "seq"}, tool_response=resp, transcript_path=transcript(sid, PRIMARY_MODEL, 50_000))
new = hso(out).get("updatedToolOutput") or {}
size = len(new.get("stdout", "").encode())
check("cap: a 5 KB Bash result becomes 4 KB with the truncated marker, head and tail kept",
      4000 < size <= 4096 and "[truncated by the handoff guard" in new.get("stdout", "") and new["stdout"].startswith("line 0000") and new["stdout"].endswith(five[-50:]) and not err, err or (size, out))
check("cap: interrupted, isImage and noOutputExpected sent back unchanged", {k: new.get(k) for k in ("interrupted", "isImage", "noOutputExpected", "stderr")} == {"interrupted": False, "isImage": False, "noOutputExpected": False, "stderr": ""}, new)
out, err = run("PostToolUse", sid, tool_name="Bash", tool_input={"command": "seq"}, tool_response={**resp, "stdout": "ok\n"}, transcript_path=transcript(sid, PRIMARY_MODEL, 50_000))
check("cap: a small result is left alone (no rewrite)", out is None and not err, err or out)
both = {**resp, "stdout": "o" * 6000, "stderr": "e" * 3000}
out, err = run("PostToolUse", sid, tool_name="Bash", tool_input={"command": "make"}, tool_response=both, transcript_path=transcript(sid, PRIMARY_MODEL, 50_000))
new = hso(out).get("updatedToolOutput") or {}
check("cap: stdout and stderr share the 4 KB, stderr keeps up to a quarter", len(new.get("stdout", "")) + len(new.get("stderr", "")) <= 4096 and 900 < len(new.get("stderr", "")) <= 1024, (len(new.get("stdout", "")), len(new.get("stderr", ""))))
for label, env, r in (("HANDOFF_OUTPUT_AT=0", {"HANDOFF_OUTPUT_AT": "0"}, resp), ("an image result", None, {**resp, "isImage": True})):
    out, err = run("PostToolUse", "check-cap-off", env=env, tool_name="Bash", tool_input={"command": "seq"}, tool_response=r, transcript_path=transcript("check-cap-off", PRIMARY_MODEL, 50_000))
    check(f"cap: {label} is not rewritten", out is None and not err, err or out)
out, err = run("PostToolUse", "check-cap-agent", agent_id="a1", tool_name="Bash", tool_input={"command": "seq"}, tool_response=resp, transcript_path=transcript("check-cap-agent", PRIMARY_MODEL, 50_000))
check("cap: a subagent's Bash result is not rewritten", out is None and not err, err or out)
check("cap: no side file is written", side_files("check-cap") == [], side_files("check-cap"))
sid = "check-cap-notice"
out, err = run("PostToolUse", sid, tool_name="Bash", tool_input={"command": "seq"}, tool_response=resp, transcript_path=transcript(sid, PRIMARY_MODEL, primary_at))
check("cap and notice in one answer: the rewrite and HANDOFF REQUIRED",
      bool(hso(out).get("updatedToolOutput")) and required(out, primary_at, primary_ac) and not err, err or out)

# The Read cap: a Read of a text file over 200 lines gets limit 200, every other input key resent.
big = project / "big.txt"
big.write_text("".join(f"{n}\n" for n in range(300)))
small = project / "small.txt"
small.write_text("one\ntwo\n")
out, err = run("PreToolUse", "check-read", tool_name="Read", tool_input={"file_path": str(big), "offset": 1})
check("read cap: a 300-line Read gets limit 200, file_path and offset kept",
      hso(out).get("updatedInput") == {"file_path": str(big), "offset": 1, "limit": 200} and "permissionDecision" not in hso(out) and not err, err or out)
for label, inp, env in (("a 2-line file", {"file_path": str(small)}, None), ("limit 50", {"file_path": str(big), "limit": 50}, None),
                        ("offset 150 (150 lines left)", {"file_path": str(big), "offset": 151}, None),
                        ("a PDF", {"file_path": str(project / "doc.pdf")}, None), ("HANDOFF_OUTPUT_AT=0", {"file_path": str(big)}, {"HANDOFF_OUTPUT_AT": "0"})):
    out, err = run("PreToolUse", "check-read", env=env, tool_name="Read", tool_input=inp)
    check(f"read cap: {label} is left alone", out is None and not err, err or out)

# The report gate: a report under runs/ with a ## Summary block is read through its summary.
runs = project / "runs" / "task"
runs.mkdir(parents=True)
report = runs / "report.md"
body = ["# Review report: task", "", "**Verdict:** PASS", "", "## Summary", "", "- **Verdict:** PASS", "- **Next:** merge", "",
        "## 1. Fit with the repo", *[f"detail {n}" for n in range(120)]]
report.write_text("\n".join(body) + "\n")
(runs / "plain.md").write_text("# Notes\n" + "x\n" * 100)
# A project can run this checker against its standalone guard without the plugin launcher.
if len(sys.argv) == 1:
    hooks = shutil.copytree(HOOK.parent, home / "hooks", ignore=shutil.ignore_patterns("__pycache__"))
    launcher = hooks / "guard.py"
    source = hooks / HOOK.name
    cache = home / "cache"
    cache_env = {"XDG_CACHE_HOME": str(cache), "PYTHONDONTWRITEBYTECODE": ""}
    for event, command in (("PreToolUse", "cat runs/task/report.md"), ("PreToolUse", "pwd"), ("PostToolUse", "pwd")):
        fields = dict(tool_name="Bash", tool_input={"command": command})
        direct = run_raw(event, "check-launcher", hook=source, **fields)
        launched = run_raw(event, "check-launcher", cache_env, hook=launcher, **fields)
        check(f"guard.py matches the standalone guard on {event} {command}", launched == direct, (launched, direct))
        blocked = run_raw(event, "check-launcher", {"XDG_CACHE_HOME": str(report)}, hook=launcher, **fields)
        check(f"guard.py works without a writable cache on {event} {command}", blocked == direct, (blocked, direct))
    check("guard.py caches the guard outside the hooks folder",
          any(cache.rglob("handoff-guard.*.pyc")) and not (hooks / "__pycache__").exists())
    check("guard.py caches only the guard, not the modules it imports",
          {p.name.split(".")[0] for p in cache.rglob("*.pyc")} == {"handoff-guard"}, sorted(map(str, cache.rglob("*.pyc"))))
    before = sorted(hooks.iterdir())  # run from the hooks folder: no cache setting may write there
    run_raw("PostToolUse", "check-launcher", {"XDG_CACHE_HOME": "relcache", "PYTHONDONTWRITEBYTECODE": ""}, hook=launcher, cwd=hooks,
            tool_name="Bash", tool_input={"command": "pwd"})
    check("guard.py ignores a relative XDG_CACHE_HOME and uses ~/.cache",
          sorted(hooks.iterdir()) == before and any((home / ".cache").rglob("handoff-guard.*.pyc")))
    for missing in ("/nonexistent-byte-stack/cache", "/"):
        out = run_raw("PostToolUse", "check-launcher", {"XDG_CACHE_HOME": missing, "PYTHONDONTWRITEBYTECODE": ""}, hook=launcher,
                      cwd=hooks, tool_name="Bash", tool_input={"command": "pwd"})
        check(f"guard.py writes nothing in the working folder when it can't make the cache {missing}",
              sorted(hooks.iterdir()) == before and out == (0, "", ""), (out, sorted(set(hooks.iterdir()) - set(before))))
    with source.open("a") as changed:
        changed.write('\n# Mark the new source even if its timestamp has not changed.\nprint("updated")\n')
    updated = run_raw("PostToolUse", "check-launcher", cache_env, hook=launcher, tool_name="Bash", tool_input={"command": "pwd"})
    check("guard.py runs the updated source after a cache hit", updated == (0, "updated\n", ""), updated)

if CHECK_REPORT.is_file():
    summary = f"python3 {shlex.quote(str(CHECK_REPORT))} --summary {shlex.quote(str(report))}"
    advice = (summary,)
else:
    summary = f"sed -n '5,8p' {shlex.quote(str(report))}"
    advice = (summary, "Read", "offset=5", "limit=4")
for label, cmd in (("a whole-file cat", f"cat {report}"), ("a relative cat (resolved from cwd)", "cat runs/task/report.md"),
                   ("an 80-line sed range", "sed -n '1,80p' runs/task/report.md"), ("a sed read with no line limit", "sed -n '/Summary/,$p' runs/task/report.md"),
                   ("a sed without -n", "sed 's/a/b/' runs/task/report.md"), ("a cat after `cd DIR &&`", "cd runs && cat task/report.md"),
                   ("a cat after a quoted `cd`", "cd 'runs/task' && cat report.md"), ("a cat with only stderr redirected", "cat runs/task/report.md 2>/dev/null"),
                   ("a cat with stderr sent to stdout", "cat runs/task/report.md 2>&1"), ("an 80-line sed sent to stderr", "sed -n '1,80p' runs/task/report.md >&2"),
                   ("a cat sent to stderr", "cat runs/task/report.md >&2"),
                   ("a cat sent to stderr before head and tail", "cat runs/task/report.md >&2 | head -80 | tail -20"),
                   ("a cat with explicit stdout sent to stderr", "cat runs/task/report.md 1>&2 | head -80 | tail -20"),
                   ("a cat with fd 2 moved to stdout", "cat runs/task/report.md 1>&2- | head -20"),
                   ("a cat with fd 2 copied onto fd 1", "cat runs/task/report.md 1<&2 | head -20"),
                   ("a redirect before cat", ">&2 cat runs/task/report.md | tail -20"),
                   ("a redirect before the report path", "cat 1>&2 runs/task/report.md | wc -l"),
                   ("a cat sent to stderr after a file redirect", "cat runs/task/report.md > /dev/null >&2"),
                   ("a cat sent to stderr before a file sink", "cat runs/task/report.md >&2 | head -20 > /dev/null"),
                   ("an 80-line sed sent to stderr before tail", "sed -n '1,80p' runs/task/report.md >&2 | head -80 | tail -20"),
                   ("a cat piped into head -n 100", "cat runs/task/report.md | head -n 100"), ("a cat piped into tail -n +5", "cat runs/task/report.md | tail -n +5"),
                   ("head -80 followed by cat", "cat runs/task/report.md | head -80 | cat"),
                   ("a short tail between sort and cat", "cat runs/task/report.md | head -80 | sort | tail -30 | cat"),
                   ("tee before a short head", "cat runs/task/report.md | tee /dev/stderr | head -20"),
                   ("xargs after a short head", "cat runs/task/report.md | head -20 | xargs cat"),
                   ("sed after a short head", "cat runs/task/report.md | head -20 | sed p"),
                   ("grep after a short head", "cat runs/task/report.md | head -20 | grep detail"),
                   ("a command substitution in a count", 'cat runs/task/report.md | rg -c "$(cat other)"'),
                   ("a count with no pattern", "cat runs/task/report.md | grep -Ec"),
                   ("a count with an extra file", "cat runs/task/report.md | rg -c detail runs/task/report.md"),
                   ("a file listing after a count flag", "cat runs/task/report.md | rg -c --files"),
                   ("help after a count flag", "cat runs/task/report.md | grep -c --help"),
                   ("a search with flags but no count", "cat runs/task/report.md | grep -Ei detail"),
                   ("a substitution before head", 'cat runs/task/report.md | X="$(cat other)" head -20'),
                   ("a short sed range piped into sed", "sed -n '1,20p' runs/task/report.md | sed p"),
                   ("a subshell without a space", "cat runs/task/report.md | head -20 |(cat)"),
                   ("a subshell", "cat runs/task/report.md | (cat)"),
                   ("a subshell after a short head", "cat runs/task/report.md | head -20 | (cat)"),
                   ("a consumer on the next line", "cat runs/task/report.md |\n  wc -l"),
                   ("head sent to stderr", "cat runs/task/report.md | head -80 >&2"),
                   ("head sent to stderr before tail", "cat runs/task/report.md | head -80 >&2 | tail -20"),
                   ("head with stderr sent to stdout", "cat runs/task/report.md | head -20 2>&1 | tail -20"),
                   ("head with stdout and stderr sent to a file then piped", "cat runs/task/report.md | head -80 2>/dev/null >&2 | tail -20"),
                   ("head with stdout redirected after a stderr file named 2", "cat runs/task/report.md | head -999 2>2 >/proc/$$/fd/1 | tail -20"),
                   ("head with stdout appended after a stderr file named 2", "cat runs/task/report.md | head -999 2>>2 >/dev/stderr | tail -20"),
                   ("a grep count with -e but no pattern", "cat runs/task/report.md | grep -c -e"),
                   ("a grep -e search without a count", "cat runs/task/report.md | grep -e detail"),
                   ("a grep count with -e and an extra file", "cat runs/task/report.md | grep -c -e detail other.md"),
                   ("an rg count with --regexp and an extra file", "cat runs/task/report.md | rg -c --regexp detail other.md"),
                   ("head with both streams piped", "cat runs/task/report.md | head -20 |& tail -20"),
                   ("a count sent to stderr", "cat runs/task/report.md | wc -l >&2"),
                   ("an unsupported head flag", "cat runs/task/report.md | head -q -20"),
                   ("an unsupported trailing flag", "cat runs/task/report.md | tail -20 -z"),
                   ("a byte count", "cat runs/task/report.md | head -c 20"),
                   ("a second limit", "cat runs/task/report.md | head -n 20 -n 80"),
                   ("a conditional tail", "cat runs/task/report.md | head -80 && tail -20"),
                   ("a short tail in a separate command", "cat runs/task/report.md | head -80; tail -20"),
                   ("a cat piped into rg without -c", "cat runs/task/report.md | rg detail"), ("a cat piped into sort", "cat runs/task/report.md | sort"),
                   ("tee to /dev/stderr before a file-written head", "cat runs/task/report.md | tee /dev/stderr | head -20 > /tmp/out.txt"),
                   ("tee to /dev/tty before a file-written head", "cat runs/task/report.md | tee /dev/tty | head -20 > /tmp/out.txt"),
                   ("tee to /dev/fd/2 before a file-written head", "cat runs/task/report.md | tee /dev/fd/2 | head -20 > /tmp/out.txt"),
                   ("tee to /proc/self/fd/2 before a file-written head", "cat runs/task/report.md | tee /proc/self/fd/2 | head -20 > /tmp/out.txt"),
                   ("head sent to stderr before a file-written tail", "cat runs/task/report.md | head -80 >&2 | tail -20 > /dev/null"),
                   ("head with 1>&2 before a file-written tail", "cat runs/task/report.md | head -80 1>&2 | tail -20 > /dev/null"),
                   ("head with 1>/dev/stderr before a file-written tail", "cat runs/task/report.md | head -80 1>/dev/stderr | tail -20 > /tmp/out.txt"),
                   ("cat joined with |& through tee /dev/stderr to a file", "cat runs/task/report.md |& tee /dev/stderr | head -20 > /tmp/out.txt"),
                   ("cat with plain /dev/stdout arg and file redirect", "cat runs/task/report.md /dev/stdout > /dev/null"),
                   ("cat redirected to /dev/stderr", "cat runs/task/report.md > /dev/stderr"),
                   ("cat redirected to /dev/stdout", "cat runs/task/report.md > /dev/stdout"),
                   ("cat redirected to /dev/tty", "cat runs/task/report.md > /dev/tty"),
                   ("cat redirected to /dev/fd/1", "cat runs/task/report.md > /dev/fd/1"),
                   ("cat redirected to /proc/$$/fd/2", "cat runs/task/report.md > /proc/$$/fd/2"),
                   ("sort redirected to /dev/stderr", "cat runs/task/report.md | sort > /dev/stderr"),
                   ("head with stdout sent to /dev/stderr", "cat runs/task/report.md | head -20 > /dev/stderr"),
                   ("head -80 with stderr sent to /dev/stderr", "cat runs/task/report.md | head -80 2>/dev/stderr"),
                   ("cat redirected to a process substitution", "cat runs/task/report.md > >(cat)"),
                   ("cat redirected to a process substitution containing a file redirect", "cat runs/task/report.md > >(cat > /dev/null)"),
                   ("cat appended to a process substitution", "cat runs/task/report.md >> >(cat)"),
                   ("cat with &> to a process substitution", "cat runs/task/report.md &> >(cat)"),
                   ("head redirected to a process substitution", "cat runs/task/report.md | head -20 > >(sed 'p;p;p;p;p')"),
                   ("short sed redirected to a process substitution", "sed -n '1,20p' runs/task/report.md > >(sed 'p;p;p;p;p')"),
                   ("tee with a process substitution containing a file redirect", "cat runs/task/report.md | tee >(cat > /dev/null)"),
                   ("tee with a process substitution containing a piped file redirect", "cat runs/task/report.md | tee >(cat | tail -5 > /tmp/out.txt)"),
                   ("short sed piped to tee with a process substitution", "sed -n '1,20p' runs/task/report.md | tee >(cat > /dev/null)"),
                   ("cat with an input process substitution containing a file redirect", "cat runs/task/report.md <(true > /dev/null)"),
                   ("cat with a backtick substitution containing a file redirect", "cat runs/task/report.md `true > /dev/null`"),
                   ("cat redirected to a quoted command substitution", 'cat runs/task/report.md > "$(printf \'/dev/%s\' stderr)"'),
                   ("cat redirected to an unquoted command substitution", "cat runs/task/report.md > $(printf /dev/stderr)"),
                   ("head with a command substitution before a file redirect", 'cat runs/task/report.md | head -20 "$(cat runs/task/report.md >&2)" > /dev/null'),
                   ("head redirected to a quoted command substitution", 'cat runs/task/report.md | head -20 > "$(printf \'/dev/%s\' stderr)"'),
                   ("a cat continued onto an unbounded pipe", "cat runs/task/report.md \\\n  | cat"),
                   ("a CRLF-continued cat onto an unbounded pipe", "cat runs/task/report.md \\\r\n  | cat"),
                   ("a short head continued onto an unbounded sed", "cat runs/task/report.md | head -20 \\\n  | sed 'p;p;p;p;p'"),
                   ("head -80 continued onto tail -80", "cat runs/task/report.md | head -80 \\\n  | tail -80"),
                   ("a trailing pipe without a backslash before cat", "cat runs/task/report.md | head -20 |\n  cat"),
                   ("a cat after an escaped backslash line ending", "echo ok\\\\\ncat runs/task/report.md"),
                   ("a cat after a comment ending in a backslash", "# note \\\ncat runs/task/report.md"),
                   ("a cat after an inline comment ending in a backslash", "echo ok # note \\\ncat runs/task/report.md"),
                   ("a cat after a CRLF inline comment ending in a backslash", "echo ok # note \\\r\ncat runs/task/report.md"),
                   ("a cat after a continued line into a comment ending in a backslash", "echo \\\n# comment \\\ncat runs/task/report.md"),
                   ("a cat after an inline comment on an allowed sed", "sed -n '1,20p' runs/task/report.md # note \\\ncat runs/task/report.md"),
                   ("a cat after a quoted arg and inline comment ending in a backslash", "echo 'x' # \\\ncat runs/task/report.md"),
                   ("a cat after a single-quoted backslash newline", "echo 'a\\\n'\ncat runs/task/report.md"),
                   ("a cat after a double-quoted backslash newline", 'echo "a\\\n"\ncat runs/task/report.md'),
                   ("a single-quoted hash continued onto cat", "cat runs/task/report.md | grep '#' \\\n| cat"),
                   ("a double-quoted hash continued onto cat", 'cat runs/task/report.md | grep "#" \\\n| cat'),
                   ("a cat piped after a continued $#", "echo $# \\\n| cat runs/task/report.md"),
                   ("a cat after a continued ${#x}", "echo ${#x} \\\n; cat runs/task/report.md"),
                   ("a cat after a continued mid-word hash", "echo a#b \\\n&& cat runs/task/report.md"),
                   ("a sed after a continued single quote across lines", "python3 -c 'a\nb' \\\n; sed -n '1,200p' runs/task/report.md"),
                   ("a cat after a continued double quote across lines", 'echo "a\nb" \\\n&& cat runs/task/report.md'),
                   ("a cat ending in a lone backslash", "cat runs/task/report.md \\"),
                   ("a cat continued after time", "time \\\ncat runs/task/report.md"),
                   ("a sed continued after timeout", "timeout 5 \\\n  sed -n '1,200p' runs/task/report.md"),
                   ("a cat continued after a backtick command", "`true` \\\ncat runs/task/report.md"),
                   ("a cat after a backslash CRLF, which bash does not join", "echo x \\\r\ncat runs/task/report.md"),
                   ("a cat after a vertical tab in a continued quote", "echo 'a\x0bb' \\\n; cat runs/task/report.md"),
                   ("a cat after a line separator in a continued quote", 'echo "a\u2028b" \\\n&& cat runs/task/report.md'),
                   ("a cat with a quoted >( word before the report", 'cat ">(foo)" runs/task/report.md'),
                   ("a continued cat after a heredoc with an apostrophe", "cat <<E > /dev/null\ndon't\nE\ncat runs/task/report.md \\\n| cat"),
                   ("a cat into a process substitution with a nested parenthesis", "cat runs/task/report.md > >((cat))"),
                   ("a sed into a nested process substitution that repeats lines", "sed -n '1,20p' runs/task/report.md > >((sed 'p;p;p;p;p'))"),
                   ("a cat continued at a CRLF onto a null redirect", "cat runs/task/report.md \\\r\n  > /dev/null"),
                   ("a cat continued at a CRLF onto a short head", "cat runs/task/report.md \\\r\n| head -20"),
                   ("a continued cat after a vertical tab in a quote", "echo 'a\x0bb' \\\n&& cat runs/task/report.md \\\n  | cat"),
                   ("a continued cat to stderr after a line separator in a quote", 'echo "a\u2028b" \\\n&& cat runs/task/report.md \\\n| tee /dev/stderr > /dev/null'),
                   ("a cat through a sed that writes to /dev/stderr, then to a file", "cat runs/task/report.md | sed -n 'w /dev/stderr' > /tmp/out.txt"),
                   ("a cat through sh -c to /dev/stderr, then to a file", "cat runs/task/report.md | sh -c 'cat >/dev/stderr' > /tmp/out.txt"),
                   ("a cat through sh -c to >&/dev/stderr, then to a file", "cat runs/task/report.md | sh -c 'cat >&/dev/stderr' > /tmp/out.txt"),
                   *((f"a report piped through {stage}", f"cat runs/task/report.md | {stage} > o.txt") for stage in (
                       "sh -c 'cat >&2'",
                       "bash -c 'cat 1>&2'",
                       "sh -c -- 'cat >&2'",
                       "sh -c -e 'cat >&2'",
                       "bash -c -e 'cat >&2'",
                       "bash -c -o pipefail 'cat >&2'",
                       "sh -c - 'cat >&2'",
                       "sh +e -c 'cat >&2'",
                       "bash -co pipefail 'cat >&2'",
                       "timeout -vs KILL 5 sh -c 'cat >&2'",
                       "stdbuf -oL sh -c 'cat >&2'",
                       "bash -c -- 'cat 1>&2'",
                       "env -iu FOO bash -c 'cat 1>&2'",
                       "sh -c 'cat >&2' 2>&1",
                       "bash -c 'cat > >(cat >&2)'",
                       "sh -c 'cat >&2 >&1'",
                       "sh -c 'cat 1>&2'",
                       "sh -c 'cat >&2-'",
                       "sh -c 'cat 1<&2'",
                       "sh -c 'echo a#b; tr a a >&2'",
                       "sh -c 'echo $#; tee >&2'",
                       'sh -c \'echo "a\nb"; tee >&2\'',
                       'sh -c \'{ sh -c "cat >&2"; }\'',
                       'sh -c \'if true; then sh -c "cat >&2"; fi\'',
                       'env -S "sh -c \'cat >&2\'"',
                       'env -S"sh -c \'cat >&2\'"',
                       'env --split-string="sh -c \'cat >&2\'"',
                       'eval -- "sh -c \'cat >&2\'"',
                       'env --split-string "bash -c \'cat 1>&2\'"',
                       "xargs -0I {} sh -c 'echo {} >&2'",
                       "xargs -rI {} sh -c 'echo {} >&2'",
                       "xargs -I{} sh -c 'echo {} >&2'",
                       'xargs -0n 1 sh -c \'echo "$1" >&2\' _',
                       'xargs -n1 sh -c \'echo "$1" >&2\' _',
                       "/bin/sh -ec 'cat >&2'",
                       "eval 'cat >&2'",
                       "eval cat '>&2'",
                       'xargs -0 sh -c \'echo "$0" >&2\'',
                       "xargs -I {} sh -c 'echo {} >&2'",
                       "env FOO=1 bash -c 'cat 1>&2'",
                       'sh -c "sh -c \'cat >&2\'"',
                       "command -p sh -c 'cat >&2'",
                       "timeout 5 sh -c 'cat >&2'",
                       "nice -n 2 stdbuf -o L dash -c 'cat >&2-'",
                       "sudo -u user nohup ksh -c 'cat 1<&2'",
                       "time exec zsh -xc 'cat; echo done >&2'",
                   )),
                   ("a cat that keeps stdout", "cat runs/task/report.md >&1"),
                   ("a shell writing to the terminal", "cat runs/task/report.md | sh -c 'cat > /dev/tty' &> o.txt"),
                   ("a cat through an awk print to /dev/stderr, then to a file", "cat runs/task/report.md | awk '{print > \"/dev/stderr\"}' > /tmp/out.txt"),
                   ("a continued cd before cat", "cd runs \\\n&& cat task/report.md"),
                   ("a carriage return inside a quoted sed argument", "sed -n '1,200p' runs/task/report.md 'a\rb'"),
                   ("a cat after a multiline ANSI-C string", "echo $'a\nb' | cat runs/task/report.md"),
                   ("a multiline sed script with an unbounded print", "sed -n '1,20p\np' runs/task/report.md"),
                   # bash starts a comment only at a # that begins a word (#179).
                   ("a hash after command substitution", 'echo $(echo hi)#b | cat runs/task/report.md'),
                   ("a hash after an escaped parenthesis", 'echo \\(#b | cat runs/task/report.md'),
                   ("a hash after a quoted substitution", 'echo $(echo "a")#b | cat runs/task/report.md'),
                   ("a hash after arithmetic", 'echo $((1+1))#b | cat runs/task/report.md'),
                   ("a hash after input substitution", 'echo <(true)#b | cat runs/task/report.md'),
                   ("a hash after output substitution", 'echo >(true)#b | cat runs/task/report.md'),
                   ("an escaped ANSI-C apostrophe", "echo $'\\'' | cat runs/task/report.md"),
                   ("a commented cap", 'cat runs/task/report.md # | head -5'),
                   ("a commented redirect", 'cat runs/task/report.md # > /dev/null'),
                   ("a mid-word hash before cat", 'cat runs/task/report.md a#b | cat'),
                   ("a positional count before cat", 'cat runs/task/report.md $# | cat'),
                   ("a parameter length before cat", 'cat runs/task/report.md ${#x} | cat'),
                   ("a second read after a capped multiline sed", "sed -n '1,200p' runs/task/report.md 'a\nb' | head -5; cat runs/task/report.md"),
                   ("a long multiline sed script", "sed -n '1,200p\n' runs/task/report.md"),
                   ("a multiline sed after a heredoc", "cat <<E > /dev/null\ndon't\nE\nsed -n '1,200p' runs/task/report.md 'a\nb'"),
                   ("a multiline cat after a heredoc", 'cat <<E > /dev/null\ndon\'t\nE\ncat runs/task/report.md "a\nb"'),
                   ("a quote on the line after a heredoc body", "cat <<E\ndon't\nE\necho 'a\nb'; cat runs/task/report.md"),
                   ("a hash before a cat after a quoted << with no delimiter", 'echo "$(date) <<E"\necho $# | cat runs/task/report.md'),
                   ("a multiline cat after a heredoc opened on a quote's last line",
                    "echo 'a\nb' && cat <<EOF > /dev/null\ndon't\nEOF\ncat runs/task/report.md 'c\nd'"),
                   ("a cat after a comment that ends in a backslash", "echo 'a\nb' # note \\\necho 'x\ny'; cat runs/task/report.md"),
                   ("a cat after two multiline quotes joined by a backslash", "echo 'a\nb' \\\n\"c\nd\" | cat runs/task/report.md"),
                   ("two short multiline sed ranges over the cap", "sed -n '1,40p\n41,70p' runs/task/report.md"),
                   ("a multiline cat after a tabbed heredoc", "cat <<-E\n\tdon't\n\tE\ncat runs/task/report.md 'a\nb'"),
                   ("a multiline cat after a single-quoted delimiter", "cat <<'E'\ndon't\nE\ncat runs/task/report.md 'a\nb'"),
                   ("a multiline cat after a double-quoted delimiter", 'cat <<"E"\ndon\'t\nE\ncat runs/task/report.md \'a\nb\''),
                   ("a hash before a cat after a quoted heredoc operator", "echo '<<E'\necho $# | cat runs/task/report.md\nE"),
                   ("a hash before a cat after a here-string", 'cat <<<E\necho $# | cat runs/task/report.md\nE'),
                   ("a hash before a cat after a shift", 'echo $((1 << 2))\necho $# | cat runs/task/report.md\n2'),
                   ("a multiline sed after a shift by a name", "echo $((1 << E))\nsed -n '1,200p' runs/task/report.md 'a\nb'\nE"),
                   ("a cat after a heredoc in a double-quoted substitution with a lone quote",
                    'echo "$(cat <<\'EOF\'\nhi "there\nEOF\n)" | cat runs/task/report.md'),
                   ("a multiline cat after time and a continuation", 'time \\\n  cat runs/task/report.md "a\nb"'),
                   ("a cat after time, a continuation and a multiline echo", 'time \\\n  echo "a\nb" | cat runs/task/report.md'),
                   *((f"a quoted {sep!r} in sed", f"sed -n '1,200p' runs/task/report.md 'a{sep}b'")
                     for sep in "\r\v\f\x1c\x1d\x1e\x85\u2028\u2029"),
                   *((f"a hash after {sep!r}", f"echo a{sep}#b | cat runs/task/report.md")
                     for sep in "\r\v\f\x1c\x1d\x1e\x85\u2028\u2029"),
                   ("a vertical tab in a cat argument", "cat runs/task/report.md 'a\vb'"),
                   ("a cat piped after $# on the same line", "echo $# | cat runs/task/report.md"),
                   ("a cat piped after ${#x} on the same line", "echo ${#x} | cat runs/task/report.md"),
                   ("a cat piped after a mid-word hash on the same line", "echo a#b | cat runs/task/report.md"),
                   ("a cat piped after a hash that follows a quote", 'echo "a"#b | cat runs/task/report.md'),
                   ("a cat piped after a hash that follows an escaped space", "echo \\ #b | cat runs/task/report.md"),
                   ("a cat piped after a quoted hash", "echo '#' | cat runs/task/report.md"),
                   ("a cat piped after an escaped hash", "echo \\# | cat runs/task/report.md"),
                   ("a cat on the line after a comment that follows ;", "echo a;# note\ncat runs/task/report.md"),
                   # A quote that runs onto later lines holds one word; the read before it still runs (#179).
                   ("a sed whose quoted argument runs onto the next line", "sed -n '1,200p' runs/task/report.md 'a\nb'"),
                   ("a cat whose double-quoted argument runs onto the next line", 'cat runs/task/report.md "a\nb"'),
                   ("a multi-line quoted argument piped into cat", "sed -n '1,200p' runs/task/report.md 'a\nb' | cat"),
                   ("a multi-line quoted argument continued onto cat", "sed -n '1,200p' runs/task/report.md 'a\nb' \\\n| cat"),
                   ("a multi-line quote before a cat on the same line", "echo 'a\nb'; cat runs/task/report.md"),
                   ("a cat on the line after a multi-line quote", "echo 'a\nb'\ncat runs/task/report.md"),
                   ("a cat on the line after a quote that never closes", "echo 'a\ncat runs/task/report.md"),
                   # Read each line even if it could be heredoc text or contain an unfinished quote.
                   ("a literal cat in a heredoc", 'cat <<E\ncat runs/task/report.md\nE'),
                   ("a cat between heredoc lines with apostrophes", "cat <<E > /dev/null\ndon't\nE\ncat runs/task/report.md\necho it's")):
    out, err = run("PreToolUse", "check-report", tool_name="Bash", tool_input={"command": cmd})
    reason = hso(out).get("permissionDecisionReason", "")
    check(f"report gate: {label} is denied with summary advice", denied(out) and all(part in reason for part in advice) and not err, err or out)
for label, c in (("a 40-line sed range", "sed -n '1,40p' runs/task/report.md"), ("two short sed ranges", "sed -n '1,30p;40,60p' runs/task/report.md"),
                 ("the summary command the deny names", summary), ("a report without ## Summary", "cat runs/task/plain.md"),
                 ("a cat written to a file", "cat runs/task/report.md > /dev/null"), ("a file outside runs/", f"cat {project / '.gitignore'}"),
                 ("a cat appended to a file", "cat runs/task/report.md >> /tmp/x"), ("a cat with stdout (1>) to a file", "cat runs/task/report.md 1>/tmp/x"),
                 ("a cat with both streams to a file", "cat runs/task/report.md &>/tmp/x"), ("a 40-line sed after `cd DIR &&`", "cd runs && sed -n '1,40p' task/report.md"),
                 ("a cat piped into wc -l", "cat runs/task/report.md | wc -l"), ("a cat piped into head -n 20", "cat runs/task/report.md | head -n 20"),
                 ("a cat piped into head -5", "cat runs/task/report.md | head -5"), ("a cat piped into tail -n 60", "cat runs/task/report.md 2>/dev/null | tail -n 60"),
                 *((f"a report piped through {stage}", f"cat runs/task/report.md | {stage} > o.txt") for stage in (
                     "rg 'use >&2'",
                     'sh -c "echo \'use >&2\'"',
                     "sh -c 'cat 2>&1'",
                     "sh -c 'cat'",
                     "sh -c 'head -5'",
                     "sh -c 'cat' ignored '>&2'",
                     "sh -c 'cat >&1'",
                     "sh -c 'cat 1>&1'",
                     "sh -c 'cat >&-'",
                     'sh -c \'echo "line1\nuse >&2\nline3"; cat\'',
                     "sh -c 'cat <<EOF\nuse >&2\nEOF\ncat'",
                     "sh -c 'cat # >&2'",
                     "bash -c 'echo ok >&1; cat'",
                     "sh -- -c 'cat >&2'",
                     'eval "echo \'use >&2\'"',
                     "rg sh -c 'cat >&2'",
                 )),
                 *((f"a shell with stderr captured by {sink}", f"cat runs/task/report.md | sh -c '{script}' {sink}")
                   for script in ("cat >&2", "echo done >&2; cat")
                   for sink in ("> o.txt 2>&1", "&> o.txt", "&>> o.txt", "2>/dev/null > o.txt",
                                "2> err > o.txt", "2>> err > o.txt", "|& cat > o.txt")),
                 # Known limits: the gate reads shell redirects only, so other languages' stderr writes stay allowed. A
                 # script on sh's own stdin (here-string or heredoc) replaces the piped report, so nothing leaks there.
                 *((f"a report piped into {stage} (shell redirects only)", f"cat runs/task/report.md | {stage} > o.txt") for stage in (
                     "perl -pe 'print STDERR $_'",
                     "python3 -c 'import sys; sys.stderr.write(sys.stdin.read())'",
                     "sh <<<'cat >&2'",
                 )),
                 ("a report piped into sh reading a heredoc script (stdin replaced)", "cat runs/task/report.md | sh <<'EOF' > o.txt\ncat >&2\nEOF"),
                 ("a commit message about a shell redirect", 'git commit -m "sh -c \'cat >&2\'"'),
                 ("a cat sent to a file after a stderr redirect", "cat runs/task/report.md >&2 > /dev/null"),
                 ("a cat with stderr piped into head and tail", "cat runs/task/report.md 2>&1 | head -80 | tail -20"),
                 ("a short sed sent to stderr", "sed -n '1,20p' runs/task/report.md >&2 | tail -80"),
                 ("head -80 followed by tail -20", "cat runs/task/report.md | head -80 | tail -20"),
                 ("head -20 followed by tail -80", "cat runs/task/report.md | head -20 | tail -80"),
                 ("a count after head -80", "cat runs/task/report.md | head -80 | wc -l"),
                 ("a cat piped into sort with stdout to a file", "cd runs && cat task/report.md | sort > /tmp/sorted.txt"),
                 ("a cat piped into grep -c","cat runs/task/report.md | grep -c detail"), ("a cat piped into rg -c", "cat runs/task/report.md | rg -c detail"),
                 ("a grep count with an extended pattern", "cat runs/task/report.md | grep -Ec 'detail|other'"),
                 ("a grep count with separate flags", "cat runs/task/report.md | grep -c -i detail"),
                 ("a grep count with combined flags", "cat runs/task/report.md | grep -ci detail"),
                 ("a grep count after another flag", "cat runs/task/report.md | grep -i -c detail"),
                 ("an rg count with separate flags", "cat runs/task/report.md | rg -c -F detail"),
                 ("an rg count with a pattern that starts with a dash", "cat runs/task/report.md | rg -c -- -detail"),
                 ("an 80-line sed piped into head -n 30", "sed -n '1,80p' runs/task/report.md | head -n 30"),
                 ("head -20 with its stderr sent to a file", "cat runs/task/report.md | head -20 2>/dev/null"),
                 ("a grep count with -e", "cat runs/task/report.md | grep -c -e detail"),
                 ("a cat piped through tee to a regular file then head to a file", "cat runs/task/report.md | tee /tmp/copy.txt | head -20 > /tmp/out.txt"),
                 ("a cat piped with stderr to /dev/null then to a file", "cat runs/task/report.md | head -80 2>/dev/null | tail -20 > /tmp/out.txt"),
                 ("a cat piped with 2>&1 then to a file", "cat runs/task/report.md | head -80 2>&1 | tail -20 > /tmp/out.txt"),
                 ("a cat joined with |& to a file-written head", "cat runs/task/report.md |& head -20 > /tmp/out.txt"),
                 ("head joined with |& to a file-written tail", "cat runs/task/report.md | head -20 |& tail -20 > /tmp/out.txt"),
                 ("head with stderr sent to /dev/stdout", "cat runs/task/report.md | head -20 2>/dev/stdout"),
                 ("head with stderr sent to /dev/stderr", "cat runs/task/report.md | head -20 2>/dev/stderr"),
                 ("head with stderr appended to /dev/stderr", "cat runs/task/report.md | head -20 2>>/dev/stderr"),
                 ("head written to a file with stderr to /dev/stderr", "cat runs/task/report.md | head -20 > /tmp/out.txt 2>/dev/stderr"),
                 ("cat with stderr to /dev/tty and stdout to /dev/null", "cat runs/task/report.md 2>/dev/tty > /dev/null"),
                 ("a cat continued onto a short head", "cat runs/task/report.md \\\n  | head -20"),
                 ("head -80 continued onto tail -20", "cat runs/task/report.md | head -80 \\\n  | tail -20"),
                 ("a single-quoted hash count continued onto head", "cat runs/task/report.md | grep -c '#' \\\n| head -20"),
                 ("a double-quoted hash count continued onto head", 'cat runs/task/report.md | grep -c "#" \\\n| head -20'),
                 ("a cat continued onto a file redirect", "cat runs/task/report.md \\\n  > /dev/null"),
                 ("a quoted >( word with a short head", 'cat ">(x)" runs/task/report.md | head -5'),
                 ("a sed that rewrites a /dev/stderr string, to a file", "cat runs/task/report.md | sed 's#/dev/stderr#x#' > /tmp/out.txt"),
                 ("a sed with | delimiters around /dev/stdout, to a file", "cat runs/task/report.md | sed 's|/dev/stdout|x|' > /tmp/out.txt"),
                 ("a comment after a subshell", '(echo hi)# cat runs/task/report.md'),
                 ("a cat before a quote that never closes", "cat runs/task/report.md 'a\nb"),
                 ("a cat in a comment attached to a subshell", "(echo hi)#b; cat runs/task/report.md"),
                 ("a quoted grep count before a trailing comment", "cat runs/task/report.md | grep -Ec '(PASS|FAIL)' # check"),
                 ("a capped cat after a parameter expansion before a comment", "echo \"${PWD}\" && cat runs/task/report.md | head -5 # summary"),
                 ("a capped cat after a command substitution before a comment", "echo $(pwd) && cat runs/task/report.md | head -5 # summary"),
                 ("a cat inside a multiline commit message", "git commit -m \"docs\ncat runs/task/report.md\""),
                 ("a cat between two apostrophes in a commit message",
                  "git commit -m \"Fix\nWe don't want regressions.\nIt's fixed; cat runs/task/report.md\nok\""),
                 ("a hash and a cat inside a commit message", "git commit -m \"Fix #179\n\nGate echo $# | cat runs/task/report.md\nand more.\""),
                 ("a multiline ANSI-C quote glued to a word", "cat runs/task/report.md | grep -c foo$'a\nb'"),
                 ("a backslash-newline inside a double-quoted sed script", "sed -n \"1,20p\\\n\" runs/task/report.md"),
                 ("a quoted cat in a heredoc after a multiline message line",
                  "git commit -m \"Fix #179\n\n$(cat <<'EOF'\nBlocks \"(cat runs/task/report.md)\" in PreToolUse.\nEOF\n)\""),
                 ("a quoted cat in a heredoc after inner quotes",
                  "gh pr create --title \"Fix\" --body \"$(echo \"Summary\"; cat <<'EOF'\nBlocks \"echo $# | cat runs/task/report.md | cat\" here.\nEOF\n)\""),
                 ("a cat in a heredoc after a quoted double parenthesis",
                  "echo '((' && cat <<EOF > /dev/null\nWe don't want regressions.\nIt's fixed; cat runs/task/report.md\nEOF"),
                 ("a cat in a quoted heredoc whose last line ends in a backslash",
                  "cat <<'EOF' > /var/tmp/msg.txt\nWe don't want regressions.\nIt's fixed; cat runs/task/report.md\nSee \\\nEOF"),
                 ("a mid-word hash after a continued multiline quote", "cat runs/task/report.md 'a\nb'\\\n#c | head -5"),
                 ("a quoted cat in a heredoc commit message",
                  "git commit -m \"$(cat <<'EOF'\nFix #179\n\nBlocks \"(cat runs/task/report.md)\" in PreToolUse.\nEOF\n)\""),
                 ("a cat in a heredoc with an escaped delimiter",
                  "cat <<\\EOF > /dev/null\nWe don't want regressions.\nIt's fixed; cat runs/task/report.md\nEOF"),
                 ("a hash and a cat in a heredoc with a dashed delimiter",
                  "cat <<'END-1' > /dev/null\nGate echo $# | cat runs/task/report.md\nEND-1"),
                 ("a cat inside a multiline single-quoted string", "echo 'a\ncat runs/task/report.md'"),
                 ("a capped cat with an escaped ANSI-C quote", "cat runs/task/report.md $'a\\'b' | head -5"),
                 ("a cat in a comment after an escaped ANSI-C quote", "echo $'\\'' # note; cat runs/task/report.md"),
                 ("a short multiline sed script", "sed -n '1,20p\n30,40p' runs/task/report.md"),
                 ("a quoted path before a capped read and comment", 'cat "runs/task/report.md" | head -5 # summary'),
                 ("a quoted count pattern before a comment", "cat runs/task/report.md | grep -c 'Verdict' # check"),
                 ("a capped multiline sed before a comment", "sed -n '1,200p' runs/task/report.md 'a\nb' | head -5 # summary"),
                 ("a 50-line PR body with headings and apostrophes", "gh pr create --body \"$(cat <<'EOF'\n" + "\n".join(
                         f"## Section {i}\n- It's checking #179 and doesn't break anything."
                         for i in range(25)
                     ) + "\nEOF\n)\""),
                 ("a CRLF inside a capped sed argument", "sed -n '1,200p' runs/task/report.md 'a\r\nb' | head -5"),
                 ("a capped cat after a heredoc", "cat <<E > /dev/null\ndon't\nE\ncat runs/task/report.md | head -5"),
                 ("a cat in a comment", "# cat runs/task/report.md"), ("a cat in an inline comment", "echo hi # cat runs/task/report.md"),
                 ("a cat in a comment after ;", "echo hi;# cat runs/task/report.md"),
                 ("a quoted hash before a short head", "echo '#' | cat runs/task/report.md | head -5"),
                 ("an escaped hash before a short head", "echo \\# | cat runs/task/report.md | head -5"),
                 ("a multi-line quoted argument piped into head -5", "sed -n '1,200p' runs/task/report.md 'a\nb' | head -5"),
                 ("a cat continued onto head -5", "cat runs/task/report.md \\\n| head -5"),
                 ("a multi-line quoted argument redirected to /tmp", "sed -n '1,200p' runs/task/report.md 'a\nb' > /tmp/o.txt"),
                 ("a comment after a capped multi-line argument", "sed -n '1,200p' runs/task/report.md 'a\nb' | head -5 # don't"),
                 ("a comment after a redirected multi-line argument", "sed -n '1,200p' runs/task/report.md 'a\nb' > /tmp/o.txt # don't"),
                 ("a multi-line quoted argument written to a file", "sed -n '1,200p' runs/task/report.md 'a\nb' > o.txt"),
                 ("a multi-line quoted argument continued onto head -5", "sed -n '1,200p' runs/task/report.md 'a\nb' \\\n| head -5"),
                 ("a cat inside a multi-line quote", "echo 'a\nb cat runs/task/report.md'")):
    out, err = run("PreToolUse", "check-report", tool_name="Bash", tool_input={"command": c})
    check(f"report gate: {label} is allowed", out is None and not err, err or out)

# project_root spawns git itself: a git that fails, or prints a path that is not UTF-8, leaves the working folder.
import importlib.util
spec = importlib.util.spec_from_file_location("handoff_guard", HOOK)
guard = importlib.util.module_from_spec(spec)
spec.loader.exec_module(guard)
fakebin, saved_path = Path(tempfile.mkdtemp(prefix="fakegit-", dir=home)), os.environ["PATH"]
for label, script in (("a git that prints a path and exits 1", "printf '/fake/top\\n'; exit 1"),
                      ("a git that prints a non-UTF-8 path", "printf '\\377\\n'")):
    (fakebin / "git").write_text(f"#!/bin/sh\n{script}\n")
    (fakebin / "git").chmod(0o755)
    os.environ["PATH"] = f"{fakebin}{os.pathsep}{saved_path}"
    try:
        got = guard.project_root(str(project))
    finally:
        os.environ["PATH"] = saved_path
    check(f"project_root: {label} gives the working folder", got == (str(project), False), got)

# Run the fallback even when the plugin supplies check-report.py.
standalone = project / "handoff-guard.py"
shutil.copyfile(HOOK, standalone)
for label, path in (("a relative path", report), ("spaces and a single quote", runs / "Josh's report.md")):
    if path != report:
        shutil.copyfile(report, path)
    cmd = f"cat {shlex.quote(str(path.relative_to(project)))}"
    out, err = run("PreToolUse", "check-report", hook=standalone, tool_name="Bash", tool_input={"command": cmd})
    reason = hso(out).get("permissionDecisionReason", "")
    sed = f"sed -n '5,8p' {shlex.quote(str(path))}"
    check(f"standalone: {label} gets the summary command and Read range",
          denied(out) and sed in reason and "Read with offset=5, limit=4" in reason and not err, err or out)
    out, err = run("PreToolUse", "check-report", hook=standalone, tool_name="Bash", tool_input={"command": sed})
    check(f"standalone: the guard allows the summary command for {label}", out is None and not err, err or out)
    result = subprocess.run(shlex.split(sed), capture_output=True, text=True)
    check(f"standalone: the command prints only the summary for {label}",
          result.returncode == 0 and result.stdout == "\n".join(body[4:8]) + "\n", result.stderr or result.stdout)

out, err = run("PreToolUse", "check-report", tool_name="Read", tool_input={"file_path": str(report)})
check("report gate: a whole-file Read is narrowed to the ## Summary block (lines 5-8)", hso(out).get("updatedInput") == {"file_path": str(report), "offset": 5, "limit": 4} and not err, err or out)
out, err = run("PreToolUse", "check-report", tool_name="Read", tool_input={"file_path": str(report), "offset": 10, "limit": 40})
check("report gate: a Read with its own range is left alone", out is None and not err, err or out)
brief = runs / "brief.md"
brief.write_text("# Role: reviewer\n\n" + "rule\n" * 70 + "````markdown\n# Review report\n\n**Verdict:** PASS\n\n## Summary\n\n- **Verdict:** <v>\n\n## 1. Fit\n````\n")
out, err = run("PreToolUse", "check-report", tool_name="Bash", tool_input={"command": f"cat {brief}"})
check("report gate: a brief whose ## Summary is inside the template fence is not a report (cat allowed)", out is None and not err, err or out)
out, err = run("PreToolUse", "check-report", tool_name="Read", tool_input={"file_path": str(brief)})
check("report gate: and a whole-file Read of that brief is not narrowed", out is None and not err, err or out)
long = runs / "long.md"
long.write_text("# Review report: task\n\n## Summary\n\n" + "- line\n" * 13 + "\n## 1. Fit\n" + "detail\n" * 250)
out, err = run("PreToolUse", "check-report", tool_name="Read", tool_input={"file_path": str(long)})
out2, err2 = run("PreToolUse", "check-report", tool_name="Bash", tool_input={"command": f"cat {long}"})
check("report gate: a 13-line ## Summary is not a valid block: the Read is capped, not narrowed, and cat is allowed",
      hso(out).get("updatedInput") == {"file_path": str(long), "limit": 200} and out2 is None and not (err or err2), err or err2 or (out, out2))
out, err = run("PreToolUse", "check-report", env={"HANDOFF_AT": "0"}, tool_name="Bash", tool_input={"command": f"cat {report}"})
check("HANDOFF_AT=0: the report gate is off", out is None and not err, err or out)
out, err = run("PostToolUse", "check-cap-handoff-off", env={"HANDOFF_AT": "0"}, tool_name="Bash", tool_input={"command": "seq"}, tool_response=resp, transcript_path=transcript("check-cap-handoff-off", PRIMARY_MODEL, 50_000))
check("HANDOFF_AT=0: the Bash cap is off", out is None and not err, err or out)

if not failed:
    shutil.rmtree(home)  # kept on a failure, to look at
print(f"RESULT: {'PASS' if not failed else f'FAIL ({failed} failed; files in {home})'}")
sys.exit(1 if failed else 0)
