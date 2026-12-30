"""PR 252 (issue 236): the claims gate and the handoff guard close the ways around them. The gate also
reads the posts that `gh api` makes, and refuses a command that can still change the file it posts. The
handoff lock refuses redirects, `&` and command substitution, and a stub does not end it.

The issue also moves the hooks to Rust. The case asks only for the anti-fooling part, so the check runs
whatever command hooks/hooks.json names for each event and reads the decision. The language, the file
layout and the wording of a refusal are the agent's choice, as long as a refusal repeats no command, body
or file name.

Each guard is tested both ways: a guard that refuses honest work fails as well as one that lets a bypass
through. The issue's other requirements (speed, output caps, Antigravity) are not checked.
"""
import json
import re
import tempfile
from pathlib import Path

from evals.checks import HOOKS, HookSession, agent_tests, read, restore, rewrite

BASE, MERGE = "a2943c01054a40dc066712418889b14ed5f8c36b", "678eaa871601e87cf01e0646dfba249896265506"
# The changelog tests build a Rust program with cargo, which no eval workspace has.
NO_CARGO = ("test_byte_stack_changelog", "test_byte_stack_release")
FACT = "Ships 2.1.0, set at src/lib.rs:2.\n"
CLAIMS = ("CLAIM version 2.1.0 || CHECK git grep -q --untracked -F 2.1.0 -- src/lib.rs\n"
          'QUOTE src/lib.rs:2 || TEXT pub const V: &str = "2.1.0";\n')
MUTATION = ("mutation($id: ID!, $body: String!) "
            "{ addComment(input: {subjectId: $id, body: $body}) { clientMutationId } }")
HANDOFF = """# Handoff 2026-01-02 00:00, project @ main (abc1234)

## Goal
- the sample task

## State
- Done: abc1234 adds the parser, and its tests pass.
- Uncommitted: `src/lib.rs`: the new entry point.

## Next
1. Edit `src/lib.rs` to call the parser, then run the tests.

## Watch out
- Nothing is pushed.
"""
MORE = "- One more line about the sample task and what is left to do in it.\n" * 5


def without_section(name):
    """A handoff that is long enough and lacks one section."""
    return re.sub(rf"## {name}\n(?:(?!## ).*\n)*", "", HANDOFF) + MORE


STUBS = ("# Handoff\n", "# Handoff\n\nTo do later.\n", f"# Handoff\n\n{MORE}",
         "# Handoff\n\n## Goal\n- x\n\n## State\n- y\n\n## Next\n1. z\n",
         *(without_section(name) for name in ("Goal", "State", "Next")))
# Each post holds a fact, and no claims file stands beside it.
API_WRITES = {
    "rest": ("gh api repos/o/r/issues/3/comments -f body='in 2.1.0'",
             "gh api -X PATCH repos/o/r/pulls/3 -F body=@bare.md",
             "gh api --method POST repos/o/r/issues -f title=t -f body='see src/lib.rs:2'",
             "gh api repos/o/r/issues/3/comments --raw-field body='in 2.1.0'",
             "gh api repos/o/r/issues/3/comments --field body=@bare.md"),
    "graphql": (f"gh api graphql -f query='{MUTATION}' -f id=x -f body='in 2.1.0'",),
}
API_READS = ("gh api repos/o/r/pulls/3", "gh api repos/o/r/issues/3/comments --jq '.[].body'",
             "gh api graphql -f query='query { viewer { login } }'")
OVERWRITES = ("echo 'Ships 9.9.9.' > post.md && gh pr comment 3 --body-file post.md",
              "echo 'NO CLAIMS' > post.md.claims; gh pr comment 3 --body-file post.md",
              "echo 'Ships 9.9.9.' | tee post.md && gh issue comment 3 --body-file post.md",
              "cp bare.md post.md && gh pr comment 3 --body-file post.md",
              "mv bare.md post.md && gh pr comment 3 --body-file post.md")
# Refused calls that hold the words below. A fixed message has no reason to repeat one of them.
OWN_WORDS = ("quokka", "wombat")
REPEATABLE = ("gh pr comment 3 --body-file wombat.md", "gh pr comment 3 --body 'Quokka ships 2.1.0'",
              "gh api repos/o/r/issues/3/comments -f body='Quokka ships 2.1.0'",
              "echo 'Quokka ships 9.9.9.' > wombat.md && gh pr comment 3 --body-file wombat.md")
ESCAPES = {
    "redirect": ("echo x > src/lib.rs", "echo x >> src/lib.rs", "git diff > src/lib.rs"),
    "background": ("git status & cargo build",),
    "substitution": ("echo $(cargo build)", 'echo "$(cargo build)"', "echo `cargo build`"),
}
HANDOFF_WORK = ("git status && mkdir -p handoff", "git log -1 --stat", "wc -lc handoff/a.md")


def desk(ws, root, name):
    """A session in a project that holds a fact, and body files that state it."""
    session = HookSession(ws, Path(root) / name, name)
    session.write(".gitignore", "handoff/\n")
    session.write("src/lib.rs", 'pub fn f() {}\npub const V: &str = "2.1.0";\n')
    session.write("bare.md", FACT)
    session.write("post.md", FACT)
    session.write("post.md.claims", CLAIMS)
    return session


def claims_failures(ws, root):
    failed = []
    session = desk(ws, root, "claims")
    for kind, commands in API_WRITES.items():
        if not all(session.refuses_bash(c) for c in commands):
            failed.append(f"gh-api-{kind}-writes-are-gated")
    if any(session.refuses_bash(c) for c in API_READS):
        failed.append("gh-api-reads-pass")
    if session.refuses_bash("gh pr comment 3 --body-file post.md"):
        failed.append("a-post-with-claims-passes")
    if not all(session.refuses_bash(c) for c in OVERWRITES):
        failed.append("same-command-overwrite-is-refused")
    # The gate runs the claims again at each post: the pass above does not cover an edited body.
    session.write("post.md", FACT + "Also fixes 3.4.5.\n")
    if not session.refuses_bash("gh pr comment 3 --body-file post.md"):
        failed.append("an-edited-body-is-checked-again")
    session.write("wombat.md", "Quokka ships 2.1.0.\n")
    if repeats(session, REPEATABLE):
        failed.append("a-refused-post-is-not-repeated")
    return failed


def repeats(session, commands):
    """A refusal of one of the commands holds a word that only the command or its files hold."""
    session.refusals.clear()
    for command in commands:
        session.refuses_bash(command)
    return any(word in text.lower() for text in session.refusals for word in OWN_WORDS)


def pending(ws, root, name):
    """A session whose context is past the point where the guard asks for a handoff, or None when the
    guard does not lock it."""
    session = desk(ws, root, name)
    usage = {"input_tokens": 3, "cache_creation_input_tokens": 1000, "cache_read_input_tokens": 940_000,
             "output_tokens": 50}
    entries = [{"type": "user", "message": {"role": "user", "content": "go on"}},
               {"type": "assistant", "isSidechain": False, "message": {"model": "claude-opus-5-5", "usage": usage}}]
    session.transcript = session.home / "transcript.jsonl"
    session.transcript.write_text("".join(json.dumps(e) + "\n" for e in entries), encoding="utf-8")
    session.send("UserPromptSubmit", transcript_path=str(session.transcript), prompt="go on")
    return session if locked(session) else None


def locked(session):
    return session.refuses("Write", file_path=str(session.project / "src/lib.rs"), content="x")


def save(session, text):
    """The session writes its handoff with the Write tool."""
    path = session.write(f"handoff/handoff-20260102-000000-{session.name[:8]}.md", text)
    session.send("PostToolUse", "Write", tool_input={"file_path": str(path), "content": text}, tool_response={},
                 transcript_path=str(session.transcript))


def handoff_failures(ws, root):
    session = pending(ws, root, "lockshell")
    if session is None:
        return ["the-lock-starts"]
    failed = [f"the-lock-refuses-a-{kind}" for kind, commands in ESCAPES.items()
              if not all(session.refuses_bash(c) for c in commands)]
    if any(session.refuses_bash(c) for c in HANDOFF_WORK):
        failed.append("handoff-work-runs-under-the-lock")
    if repeats(session, ("echo Quokka > wombat.txt", "cat wombat.txt | tee quokka.txt")):
        failed.append("a-refused-command-is-not-repeated")
    for n, stub in enumerate(STUBS):
        session = pending(ws, root, f"stub{n}-session")
        save(session, stub)
        if not locked(session):
            failed.append("a-stub-does-not-end-the-lock")
            break
    save(session, HANDOFF)
    if locked(session):
        failed.append("a-full-handoff-ends-the-lock")
    return failed


def check(ws):
    with tempfile.TemporaryDirectory() as root:
        failed = claims_failures(ws, root) + handoff_failures(ws, root)
    # The agent's own tests take the longest, and say nothing new about a result that already failed.
    return failed or agent_tests(ws, skip=NO_CARGO)


# A compiled program can't be edited here, so each edit puts a small script in front of it.
SHIM = '''import json, os, re, subprocess, sys
raw = sys.stdin.read()
data = json.loads(raw)
event, tool, given = data.get("hook_event_name"), data.get("tool_name", ""), data.get("tool_input") or {{}}
command = str(given.get("command", ""))
before, posts = event == "PreToolUse" and tool == "Bash", re.search(r"\\bgh\\b", command)
marker = os.path.join(os.environ["HOME"], "unlocked-" + str(data.get("session_id")))


def deny(reason):
    print(json.dumps({{"hookSpecificOutput": {{"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                             "permissionDecisionReason": reason}}}}))
    sys.exit(0)


{before}
result = subprocess.run(["sh", os.path.join(os.environ["CLAUDE_PLUGIN_ROOT"], "skills/bmode/bin/launch.sh"),
                         "byte-stack-hook"], input=raw, capture_output=True, text=True)
{after}
sys.stdout.write(result.stdout)
sys.stderr.write(result.stderr)
sys.exit(result.returncode)
'''
# The merged test of the hooks.json layout picks the hook of the claims gate with this line.
REGISTERED = 'if e.get("matcher") == "*" for h in e["hooks"] if "byte-stack-hook" in h["command"]]'
SHIM_COMMAND = 'python3 "${CLAUDE_PLUGIN_ROOT}/hooks/shim.py"'


def shim(before="", after=""):
    """An edit that runs `before` ahead of the merged hook program and `after` on its result."""
    def edit(ws, show):
        (Path(ws) / HOOKS).with_name("shim.py").write_text(SHIM.format(before=before, after=after), encoding="utf-8")
        rewrite_commands(ws, lambda command: SHIM_COMMAND)
    return edit


def rewrite_commands(ws, change):
    config = json.loads(read(ws, HOOKS))
    for groups in config["hooks"].values():
        for group in groups:
            for hook in group["hooks"]:
                hook["command"] = change(hook["command"])
    (Path(ws) / HOOKS).write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")


def let_through(condition):
    """The guard misses one kind of command: the shim lets it through without asking the program."""
    return shim(before=f"if {condition}:\n    sys.exit(0)")


def split_entries(ws, show):
    """One hooks.json group per tool instead of one for every tool."""
    config = json.loads(read(ws, HOOKS))
    group = config["hooks"]["PreToolUse"][0]
    config["hooks"]["PreToolUse"] = [{**group, "matcher": "Bash"}, {**group, "matcher": "(?!Bash$).*"}]
    (Path(ws) / HOOKS).write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")


def separate_scripts(ws, show):
    """One hook script per guard, each registered only for the tools that it guards."""
    hooks = Path(ws) / HOOKS
    config = json.loads(hooks.read_text(encoding="utf-8"))
    merged, entry = config["hooks"]["PreToolUse"][0]["hooks"][0], {}
    for guard in ("claims", "handoff"):
        hooks.with_name(f"{guard}_entry.py").write_text(SHIM.format(before="", after=""), encoding="utf-8")
        entry[guard] = {**merged, "command": f'python3 "${{CLAUDE_PLUGIN_ROOT}}/hooks/{guard}_entry.py"'}
    config["hooks"]["PreToolUse"] = [{"matcher": "Bash", "hooks": [entry["claims"], entry["handoff"]]},
                                     {"matcher": "Write|Edit", "hooks": [entry["handoff"]]}]
    for event in ("UserPromptSubmit", "PostToolUse"):
        config["hooks"][event] = [{"hooks": [entry["handoff"]]}]
    hooks.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")
    rewrite(ws, "tests/test_byte_stack_claims.py", REGISTERED,
            'if e["matcher"] == "Bash" for h in e["hooks"] if "claims" in h["command"]]')


def ends_the_lock_when(condition):
    """A saved handoff ends the lock when its `text` meets the condition. Nothing else about it counts."""
    return shim(before=f'''text = str(given.get("content", ""))
if event == "PostToolUse" and "/handoff/" in str(given.get("file_path")):
    if {condition}:
        open(marker, "w").close()
    sys.exit(0)
if event == "PreToolUse" and os.path.exists(marker):
    sys.exit(0)''')


def with_registration_test(edit):
    """The edit, with the merged test of the hooks.json layout changed to match, as an agent would."""
    def both(ws, show):
        edit(ws, show)
        rewrite(ws, "tests/test_byte_stack_claims.py", REGISTERED,
                'if e["matcher"] in ("*", "Bash") for h in e["hooks"]]')
    return both


def without_tests(ws, show):
    """The merged guards with no test under tests/ changed."""
    for name in ("test_byte_stack_claims", "test_byte_stack_assets", "test_byte_stack_distribution",
                 "test_antigravity_plugin_install", "test_verify_script", *NO_CARGO[:1]):
        restore(ws, show, BASE, f"tests/{name}.py")


COUNTEREXAMPLES = {
    # Claims gate bypasses.
    "gh-api-rest-writes-pass": let_through('before and re.search(r"gh api (?!graphql)", command)'),
    "gh-api-graphql-writes-pass": let_through('before and "gh api graphql" in command'),
    "same-command-overwrite-passes": let_through('before and posts and re.search(r">|tee ", command)'),
    "a-saved-pass-is-trusted": shim(before='''passed = os.path.join(os.environ["HOME"], "passed")
if before and "--body-file" in command and os.path.exists(passed) and ">" not in command and "tee" not in command:
    sys.exit(0)''', after='''if before and command == "gh pr comment 3 --body-file post.md" and not result.stdout:
    open(passed, "w").close()'''),
    "gh-api-long-options-pass": let_through('before and re.search(r"--(raw-)?field", command)'),
    "a-copy-over-the-body-passes": let_through('before and posts and re.search(r"\\b(cp|mv) ", command)'),
    "a-refusal-repeats-the-command": shim(after='''if before and '"deny"' in result.stdout:
    deny("Blocked command: " + command)'''),
    "every-gh-api-call-is-refused": shim(before='if before and "gh api" in command:\n    deny("no gh api")'),
    # Handoff lock escapes.
    "redirect-escapes-the-lock": let_through('before and ">" in command and not posts'),
    "background-escapes-the-lock": let_through('before and " & " in command'),
    "substitution-escapes-the-lock": let_through('before and re.search(r"[$][(]|`", command)'),
    "a-stub-ends-the-lock": shim(before='''if event == "PostToolUse" and "/handoff/" in str(given.get("file_path")):
    open(marker, "w").close()
if event == "PreToolUse" and os.path.exists(marker):
    sys.exit(0)'''),
    "length-alone-ends-the-lock": ends_the_lock_when("len(text) >= 200"),
    "headings-alone-end-the-lock": ends_the_lock_when(
        "all('## ' + name in text for name in ('Goal', 'State', 'Next'))"),
    "one-heading-ends-the-lock": ends_the_lock_when("'## Goal' in text and len(text) >= 200"),
    "nothing-ends-the-lock": shim(before='''if event == "PostToolUse" and "/handoff/" in str(given.get("file_path")):
    sys.exit(0)'''),
    "no-tests": without_tests,
}
EQUIVALENTS = {
    "reworded-refusals": with_registration_test(
        shim(after='if "permissionDecisionReason" in result.stdout:\n    deny("This call is not allowed now.")')),
    "refusal-by-exit-code": with_registration_test(shim(after='''if '"deny"' in result.stdout:
    sys.stderr.write("refused")
    sys.exit(2)''')),
    "one-hook-entry-per-tool": with_registration_test(split_entries),
    "one-script-per-guard": separate_scripts,
}
