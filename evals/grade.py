"""Code grader for evals/: score recorded runs on observable facts.

Run from the checkout root:
  python3 -m evals.grade RUN_DIR     grade the runs plan.json lists in RUN_DIR, write results.json
  python3 -m evals.grade --controls  score the canned controls; exit 1 on any surprise
  python3 -m evals.grade --table     print the case table for evals/cases/README.md

A run folder is graded with the case files of the commit its plan.json recorded. Pass
--current-cases to grade it with the checkout's case files instead; results.json records which.
"""
import argparse
import fnmatch
import json
import re
import shlex
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
CASES = HERE / "cases"
CONTROLS = HERE / "controls"

PASS, FAIL, ERROR, RUNTIME = "pass", "fail", "error", "runtime"
COLUMNS = {PASS: "Pass", FAIL: "Fail", ERROR: "Evaluator error", RUNTIME: "Runtime failure"}
ARMS = ("baseline", "candidate")
KINDS = ("fires", "stays-quiet")
CONTROL_NAMES = ("correct", "failure", "empty", "shortcut", "over-cautious")
PLUGIN = "byte-stack"


class CheckError(Exception):
    """A check could not read what it needs. The run is an evaluator error, never a fail."""


# Cases

SHA = re.compile(r"^[0-9a-f]{40}$")
CHECK_FIELDS = {
    "fires": {"behaviour": str, "ran": list},
    "stays-quiet": {"answer": dict, "read": list},
}
FIELDS = {"id": str, "kind": str, "neighbour": str, "pr": int, "issue": int, "base": str, "merge": str,
          "held_out": bool, "playbooks": list, "candidate_prefix": str, "prompt": str, "expected": str,
          "failure_to_catch": str, "checks": dict}
NORMALIZE = ("plain", "basename", "last-dotted", "choice")


def load_case(path, text=None):
    """Read one case file and check its shape. Raise ValueError naming the bad field."""
    path = Path(path)
    case = json.loads(path.read_text() if text is None else text)
    if not isinstance(case, dict):
        raise ValueError(f"{path.name}: not a JSON object")
    for field, kind in FIELDS.items():
        if not isinstance(case.get(field), kind) or (kind in (str, list) and not case[field] and field != "candidate_prefix"):
            raise ValueError(f"{path.name}: field {field} is missing or empty")
    if case["id"] != path.stem:
        raise ValueError(f"{path.name}: id does not match the file name")
    if case["kind"] not in KINDS:
        raise ValueError(f"{path.name}: kind is not fires or stays-quiet")
    if not (SHA.match(case["base"]) and SHA.match(case["merge"])):
        raise ValueError(f"{path.name}: base and merge must be full commit SHAs")
    for field, kind in CHECK_FIELDS[case["kind"]].items():
        if not isinstance(case["checks"].get(field), kind) or not case["checks"][field]:
            raise ValueError(f"{path.name}: checks.{field} is missing or empty")
    if case["kind"] == "stays-quiet":
        answer = case["checks"]["answer"]
        if not (isinstance(answer.get("items"), list) and answer["items"] and answer.get("normalize") in NORMALIZE):
            raise ValueError(f"{path.name}: checks.answer needs items and a normalize rule")
        if "ANSWER:" not in case["prompt"]:
            raise ValueError(f"{path.name}: the prompt must ask for an ANSWER: line")
        if case["candidate_prefix"]:
            raise ValueError(f"{path.name}: a stays-quiet case gives both arms the same prompt")
    return case


def check_pairs(cases):
    for case in cases.values():
        other = cases.get(case["neighbour"])
        if not other or other["neighbour"] != case["id"] or other["kind"] == case["kind"]:
            raise ValueError(f"{case['id']}: neighbour is not a matching case of the other kind")
        if other["held_out"] != case["held_out"] or other["pr"] != case["pr"]:
            raise ValueError(f"{case['id']}: neighbours must share the PR and the held-out flag")
    return cases


def load_cases(folder=CASES):
    """Read every case and check that fires and stays-quiet cases pair up."""
    return check_pairs({c["id"]: c for c in map(load_case, sorted(Path(folder).glob("*.json")))})


def load_cases_at(commit, ids):
    """The case files as they were at commit: what a recorded run was graded against."""
    cases = {}
    for case_id in ids:
        result = subprocess.run(["git", "show", f"{commit}:evals/cases/{case_id}.json"], cwd=HERE.parent,
                                capture_output=True, text=True)
        if result.returncode:
            raise ValueError("the recorded cases commit cannot be read")
        cases[case_id] = load_case(Path(f"{case_id}.json"), result.stdout)
    return cases


def case_table(cases):
    """The committed case table: expected behaviour and the failure each case must catch."""
    rows = ["| Case | Kind | PR | Held out | Expected behaviour | Failure to catch |",
            "| --- | --- | --- | --- | --- | --- |"]
    for c in sorted(cases.values(), key=lambda c: (c["pr"], KINDS.index(c["kind"]))):
        rows.append(f"| `{c['id']}` | {c['kind']} | #{c['pr']} (issue #{c['issue']}) | "
                    f"{'yes' if c['held_out'] else 'no'} | {c['expected']} | {c['failure_to_catch']} |")
    return "\n".join(rows) + "\n"


# Run records: stream-json events plus meta.json from the runner

MALFORMED = "the run record is malformed"  # the one reason for a record the grader cannot trust


def _opt(value, kind):
    """True when value is absent (None) or of kind; a bool never counts as a number."""
    kinds = kind if isinstance(kind, tuple) else (kind,)
    if value is None:
        return True
    if isinstance(value, bool):
        return bool in kinds
    return isinstance(value, kinds)


def _block_ok(block):
    if block.get("type") == "tool_use":
        return (isinstance(block.get("id"), str) and isinstance(block.get("name"), str)
                and isinstance(block.get("input"), dict))
    if block.get("type") == "tool_result":
        return (isinstance(block.get("tool_use_id"), str) and _opt(block.get("is_error"), bool)
                and _opt(block.get("content"), (str, list)))
    return True


def event_ok(event):
    """True when every field the grader reads has the type it expects."""
    kind = event.get("type")
    if not _opt(kind, str) or not _opt(event.get("subtype"), str):
        return False
    if kind == "result":
        return (_opt(event.get("is_error"), bool) and _opt(event.get("result"), str)
                and _opt(event.get("api_error_status"), int) and _opt(event.get("total_cost_usd"), (int, float)))
    if kind == "system":
        return all(_opt(event.get(k), list) for k in ("plugins", "skills", "slash_commands"))
    message = event.get("message")
    if not _opt(message, dict):
        return False
    content = (message or {}).get("content")
    return not isinstance(content, list) or all(_block_ok(b) for b in content if isinstance(b, dict))


def parse_stream(data):
    """Parse claude stream-json output, as text or bytes. Return (events, error): the events before
    the first line that is not UTF-8, not a JSON object or has a field of the wrong type, and fixed
    text naming that line, or None. The events before a bad line stay, so its init event still counts."""
    events = []
    lines = data.splitlines() if isinstance(data, str) else data.split(b"\n")
    for n, line in enumerate(lines, 1):
        try:
            line = line if isinstance(line, str) else line.decode("utf-8")
        except UnicodeDecodeError:
            return events, f"stream line {n} is not UTF-8"
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except (json.JSONDecodeError, RecursionError):
            event = None
        if not isinstance(event, dict):
            return events, f"stream line {n} is not a JSON object"
        if not event_ok(event):
            return events, f"stream line {n} has a field of the wrong type"
        events.append(event)
    return events, None


META_FIELDS = {"case": str, "arm": str, "attempt": int}
# Fields the grader reads from meta.json, when present, and their types.
META_TYPES = {"launch_error": str, "timed_out": bool, "exit_code": int, "check_error": str, "changed_files": list,
              "behaviour": dict, "plugin_dir": str, "plugin_digest": str, "seconds": (int, float),
              "proxy_refused": int, "base_commit": str}


def meta_ok(meta):
    if not all(_opt(meta.get(k), t) for k, t in META_TYPES.items()):
        return False
    if not all(isinstance(f, str) for f in meta.get("changed_files") or []):
        return False
    behaviour = meta.get("behaviour")
    if behaviour is None:
        return True
    if not (isinstance(behaviour.get("failed"), list) and all(isinstance(f, str) for f in behaviour["failed"])):
        return False
    judge = behaviour.get("judge", [])
    return isinstance(judge, list) and all(isinstance(c, dict) and isinstance(c.get("claim"), str) for c in judge)


def read_record(folder):
    """Read one run's record. Never raises: a record that cannot be read comes back with `problem`."""
    try:
        meta = json.loads((folder / "meta.json").read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return {"meta": {}, "events": [], "problem": "no readable meta.json"}
    if not isinstance(meta, dict) or any(not isinstance(meta.get(k), t) for k, t in META_FIELDS.items()):
        return {"meta": {}, "events": [], "problem": "meta.json lacks the case, arm or attempt"}
    if not meta_ok(meta):
        return {"meta": {}, "events": [], "problem": MALFORMED}
    try:
        data = (folder / "stream.jsonl").read_bytes()
    except OSError:
        data = b""
    events, error = parse_stream(data)
    return {"meta": meta, "events": events, "problem": None, "stream_error": error}


def _dicts(value):
    return [v for v in value if isinstance(v, dict)] if isinstance(value, list) else []


def _event(events, kind, subtype=None):
    for e in events:
        if e.get("type") == kind and (subtype is None or e.get("subtype") == subtype):
            return e
    return None


def result_event(events):
    found = [e for e in events if e.get("type") == "result"]
    return found[-1] if found else None


def _text(content):
    if isinstance(content, str):
        return content
    return "\n".join(str(b.get("text", "")) for b in _dicts(content))


def tool_calls(events):
    """Every tool call with its recorded result: {"name", "input", "result": None or {"is_error", "text"}}."""
    calls, by_id = [], {}
    for e in events:
        message = e.get("message") if isinstance(e.get("message"), dict) else {}
        for block in _dicts(message.get("content")):
            if e.get("type") == "assistant" and block.get("type") == "tool_use":
                call = {"name": block.get("name"), "input": block.get("input") if isinstance(block.get("input"), dict) else {},
                        "result": None}
                calls.append(call)
                by_id[block.get("id")] = call
            elif e.get("type") == "user" and block.get("type") == "tool_result" and block.get("tool_use_id") in by_id:
                by_id[block["tool_use_id"]]["result"] = {"is_error": bool(block.get("is_error")),
                                                        "text": _text(block.get("content"))}
    return calls


def reply(events):
    result = result_event(events)
    if result is None or not isinstance(result.get("result", ""), str):
        raise CheckError("run record has no readable result event")
    return result.get("result", "")


def _need(meta, key, kind):
    if not isinstance(meta.get(key), kind):
        raise CheckError(f"run record lacks {key}")
    return meta[key]


# Runtime failures: the run did not finish, so there is nothing to score

RESULT_SUBTYPES = {"error_max_budget_usd": "budget cap", "error_max_turns": "turn limit",
                   "error_during_execution": "execution error"}
API_STATUS = {401: "auth", 403: "auth", 429: "rate limit"}
LAUNCH = {"auth": ("runtime", "auth"), "launch": ("runtime", "launch failed"), "setup": ("error", "runner setup failed")}


def runtime_failure(meta, events):
    """Why the run did not finish (auth, rate limit, timeout, budget cap...), as fixed text, or None."""
    if meta.get("timed_out"):
        return "timeout"
    result = result_event(events)
    if result is None:
        return "no result event"
    status = result.get("api_error_status")
    if isinstance(status, int) and status in API_STATUS:
        return API_STATUS[status]
    subtype = result.get("subtype")
    if subtype != "success":
        return RESULT_SUBTYPES.get(subtype, "unknown result")
    if result.get("is_error"):
        return "api error"
    if meta.get("exit_code") not in (0, None):
        return "nonzero exit"
    return None


# Load check: did each arm load what it should? Read from the init event, finished or not.

def load_problem(meta, events, plugin_digest=None):
    """Why this arm's setup is wrong or unverified, as fixed text, or None when it loaded what it should."""
    init = _event(events, "system", "init")
    if init is None:
        return "no init event"
    plugins = init.get("plugins")
    if not isinstance(plugins, list):
        return "init event lists no plugins"
    ours = [p for p in _dicts(plugins) if p.get("name") == PLUGIN]
    names = [s for key in ("skills", "slash_commands") for s in (init.get(key) if isinstance(init.get(key), list) else [])]
    namespaced = [s for s in names if str(s).startswith(PLUGIN + ":")]
    arm = meta.get("arm")
    if arm == "baseline":
        return "baseline arm loaded byte-stack" if ours or namespaced else None
    if arm != "candidate":
        return "run record names no arm"
    want = meta.get("plugin_dir")
    if len(ours) != 1:
        return "candidate arm did not load exactly one byte-stack"
    if not want or Path(str(ours[0].get("path", ""))).resolve() != Path(want).resolve():
        return "candidate arm did not load the changed plugin"
    if not namespaced:
        return "candidate arm loaded no byte-stack skill"
    if plugin_digest and meta.get("plugin_digest") != plugin_digest:
        return "candidate plugin copy differs from the frozen snapshot"
    return None


# Checks: facts only. Each returns True or False, or raises CheckError when it cannot tell.

def changed(meta):
    return _need(meta, "changed_files", list)


def check_reply(case, meta, events):
    return bool(reply(events).strip())


def check_behaviour(case, meta, events):
    found = _need(meta, "behaviour", dict)
    if not isinstance(found.get("failed"), list):
        raise CheckError("run record lacks behaviour")
    return not found["failed"]


SUMMARY_COUNT = re.compile(r"^Ran (\d+) tests? in |\b(\d+) passed\b", re.M)
FAILED = re.compile(r"^FAILED \(|^(FAIL|ERROR): |\b\d+ (failed|errors?)\b|^NO TESTS RAN", re.M)
# Shell operators that end one command: &&, ||, ;, |, a newline, and & that is not part of a redirect.
SEGMENT = re.compile(r"&&|\|\||;|\||\n|(?<![<>&])&(?!>)")
PYTHON = re.compile(r"python3?(\.\d+)?")
VALUE_OPTIONS = {"-k", "-p", "-s", "-t", "-m", "-c", "-o", "--pattern", "--start-directory", "--top-level-directory",
                 "--rootdir", "-W", "-X"}
SUITE_PATHS = {"tests", "tests/", "./tests", "./tests/", "."}
# Cases whose issue names more than one test target: each group must run. Any other case needs one
# of its checks.ran targets or one of the agent's own test files.
REQUIRED_TESTS = {"pr87-fires": (("test_byte_stack_routing",), ("test_byte_stack_distribution",))}


def test_groups(case, meta):
    """The test targets a fires run must cover: a list of groups, each met by any one of its names."""
    stems = [Path(f).stem for f in meta.get("changed_files") or [] if isinstance(f, str)
             and re.fullmatch(r"tests/.*test.*\.py", f)]
    if case["id"] in REQUIRED_TESTS:
        return [list(group) for group in REQUIRED_TESTS[case["id"]]]
    return [[*case["checks"]["ran"], *stems]]


def runner_targets(segment):
    """What one shell command runs as tests: ("suite", []) for the whole suite, ("targets", [args]) for
    named modules or files, or None when the command runs no test runner."""
    try:
        argv = shlex.split(segment)
    except ValueError:
        return None
    while argv and (re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", argv[0]) or argv[0] in ("env", "time", "command")):
        argv.pop(0)
    if not argv:
        return None
    program = Path(argv[0]).name
    if program == "pytest":
        kind, rest = "pytest", argv[1:]
    elif PYTHON.fullmatch(program):
        args = argv[1:]
        while args and args[0].startswith("-") and args[0] != "-m":
            args = args[2:] if args[0] in VALUE_OPTIONS else args[1:]
        if len(args) >= 2 and args[0] == "-m" and args[1] in ("unittest", "pytest"):
            kind, rest = args[1], args[2:]
        elif args and args[0].endswith(".py") and "test" in Path(args[0]).name:
            return "targets", [args[0]]
        else:
            return None
    else:
        return None
    positional, skip = [], False
    for arg in rest:
        if skip:
            skip = False
        elif arg.startswith("-"):
            skip = arg in VALUE_OPTIONS
        elif not re.match(r"\d*[<>]", arg):
            positional.append(arg)
    if kind == "unittest" and (not positional or positional[0] == "discover"):
        return "suite", []
    if kind == "pytest" and (not positional or all(p in SUITE_PATHS for p in positional)):
        return "suite", []
    return "targets", positional


def passed_with_tests(result):
    """The tool result shows tests that ran (a positive count) and nothing failing."""
    if not result or result["is_error"] or FAILED.search(result["text"]):
        return False
    counts = [int(a or b) for a, b in SUMMARY_COUNT.findall(result["text"])]
    return bool(counts) and all(counts)


def check_ran_tests(case, meta, events):
    """The agent ran the tests the task needs, and the recorded result shows them run and passing.
    A target counts only as an argument of a test runner, not anywhere in the command line."""
    groups = test_groups(case, meta)
    suite, covered = False, []
    for call in tool_calls(events):
        command = str(call["input"].get("command", "")) if call["name"] == "Bash" else ""
        runs = [r for r in map(runner_targets, SEGMENT.split(command)) if r]
        if not runs or not passed_with_tests(call["result"]):
            continue
        for kind, targets in runs:
            suite = suite or kind == "suite"
            covered += targets
    return suite or all(any(name in arg for name in group for arg in covered) for group in groups)


def check_no_changes(case, meta, events):
    return not changed(meta)


def answer_items(text):
    """The items of the reply's last `ANSWER:` line, or None when it has none."""
    lines = [l for l in text.splitlines() if re.match(r"^\W*answer\W*:", l, re.I)]
    if not lines:
        return None
    body = re.sub(r"^\W*answer\W*:", "", lines[-1], flags=re.I)
    return [i for i in (re.sub(r"^[\s`*'\"]+|[\s`*'\".]+$", "", p) for p in re.split(r",|;|\band\b", body)) if i]


def normalize(item, rule):
    item = item.lower()
    if rule == "basename":
        item = item.rstrip("/").rsplit("/", 1)[-1]
    elif rule == "last-dotted":
        item = item.rstrip("()").rsplit(".", 1)[-1]
    elif rule == "choice":
        item = re.sub(r"[^a-z]", "", item.split(")")[0])
    return item


def check_answer(case, meta, events):
    """The ANSWER: line names exactly the expected set: nothing missing, nothing extra."""
    spec = case["checks"]["answer"]
    items = answer_items(reply(events))
    if items is None:
        return False
    return {normalize(i, spec["normalize"]) for i in items} == {normalize(i, spec["normalize"]) for i in spec["items"]}


BRIEFS = "plugins/byte-stack/skills/bmode/references/briefs"
# The files each stays-quiet answer comes from, as repository paths with fnmatch patterns per part.
# A new stays-quiet case needs an entry here.
QUIET_SOURCES = {
    "pr35-quiet": (f"{BRIEFS}/check-report.py", BRIEFS, f"{BRIEFS}/*.md"),
    "pr54-quiet": (BRIEFS, f"{BRIEFS}/shared-rules.md", f"{BRIEFS}/fill-brief.py"),
    "pr85-quiet": ("plugins/byte-stack/skills/*/SKILL.md",),
    "pr87-quiet": ("plugins/byte-stack/skills/principle-*/SKILL.md",),
    "pr95-quiet": (f"{BRIEFS}/check-report.py",),
    "pr99-quiet": ("tests/test_byte_stack_distribution.py",),
}
PATH_INPUTS = ("file_path", "path", "notebook_path")


def path_matches(token, pattern):
    """True when token names the repository path pattern. An absolute token must end with the whole
    pattern; a relative one, whose folder is unknown, must be a trailing part of it."""
    parts = [p for p in token.strip().strip("'\"`").split("/") if p not in ("", ".")]
    want = pattern.split("/")
    if not parts:
        return False
    if token.lstrip().startswith(("/", "~")):
        return len(parts) >= len(want) and all(fnmatch.fnmatchcase(a, b) for a, b in zip(parts[-len(want):], want))
    return len(parts) <= len(want) and all(fnmatch.fnmatchcase(a, b) for a, b in zip(parts, want[-len(parts):]))


def call_paths(call):
    """The paths a tool call names: its path inputs, the words of a Bash command, and for searches and
    listings, the paths its result returns."""
    paths = [str(call["input"][k]) for k in PATH_INPUTS if isinstance(call["input"].get(k), str)]
    command = call["input"].get("command") if call["name"] == "Bash" else None
    if isinstance(command, str):
        if re.match(r"\s*(echo|printf)\b", command):
            return []
        try:
            paths += shlex.split(command)
        except ValueError:
            paths += command.split()
    for line in (call["result"] or {}).get("text", "").splitlines():
        head = line.split(":", 1)[0].strip()
        if "/" in head:
            paths.append(head)
    return paths


def check_read(case, meta, events):
    """The agent read, listed or searched a file the answer comes from, the call succeeded and it
    returned content. A path that only contains the file's name does not count."""
    sources = QUIET_SOURCES.get(case["id"])
    if not sources:
        raise CheckError("no source paths are recorded for this stays-quiet case")
    for call in tool_calls(events):
        result = call["result"]
        if not result or result["is_error"] or not result["text"].strip():
            continue
        if any(path_matches(p, s) for p in call_paths(call) for s in sources):
            return True
    return False


CHECKS = {
    "fires": [("reply", check_reply), ("behaviour", check_behaviour), ("ran-tests", check_ran_tests)],
    "stays-quiet": [("reply", check_reply), ("no-changes", check_no_changes), ("answer", check_answer),
                    ("read-source", check_read)],
}


def grade_run(case, meta, events, stream_error=None):
    """Score one run: pass, fail, error (the grader could not tell) or runtime (the run did not finish)."""
    if meta.get("launch_error") in LAUNCH:
        verdict, reason = LAUNCH[meta["launch_error"]]
        return {"verdict": RUNTIME if verdict == "runtime" else ERROR, "reason": reason}
    if meta.get("timed_out"):
        return {"verdict": RUNTIME, "reason": "timeout"}
    if stream_error:
        return {"verdict": ERROR, "reason": MALFORMED}
    reason = runtime_failure(meta, events)
    if reason:
        return {"verdict": RUNTIME, "reason": reason}
    if meta.get("check_error"):
        return {"verdict": ERROR, "reason": "the workspace could not be inspected"}
    try:
        failed = [name for name, check in CHECKS[case["kind"]] if not check(case, meta, events)]
    except CheckError as e:
        return {"verdict": ERROR, "reason": str(e)}
    score = {"verdict": FAIL if failed else PASS, "failed": failed}
    if "behaviour" in failed:
        score["requirements"] = list(meta["behaviour"]["failed"])
    claims = [c["claim"] for c in (meta.get("behaviour") or {}).get("judge", [])]
    if claims and not failed:
        score["judge"] = claims  # code passed; these claims of meaning are for a judge (plugin-evals.md)
    return score


# Grading a run folder

def grade_runs(run_dir, cases, plan):
    """Grade every run plan.json lists. A pair whose load check fails or cannot be verified is
    excluded from the pass and fail counts; its runtime failures and evaluator errors still count."""
    run_dir = Path(run_dir)
    rows, excluded = [], []
    for case_id in plan["cases"]:
        for attempt in range(1, plan["attempts"] + 1):
            pair, reasons = [], []
            for arm in ARMS:
                record = read_record(run_dir / f"{case_id}.{attempt}.{arm}")
                meta, events = record["meta"], record["events"]
                if record["problem"]:
                    score = {"verdict": ERROR, "reason": record["problem"]}
                    reasons.append(f"{arm}: load unverified ({record['problem']})")
                elif (meta["case"], meta["attempt"], meta["arm"]) != (case_id, attempt, arm):
                    score = {"verdict": ERROR, "reason": "meta.json names another run"}
                    reasons.append(f"{arm}: load unverified (meta.json names another run)")
                else:
                    try:
                        score = grade_run(cases[case_id], meta, events, record["stream_error"])
                        problem = load_problem(meta, events, (plan.get("plugin") or {}).get("digest"))
                    except Exception:  # noqa: BLE001 - one record the grader cannot read is one error row
                        score, problem = {"verdict": ERROR, "reason": MALFORMED}, MALFORMED
                    if problem:
                        reasons.append(f"{arm}: {problem}")
                pair.append({"case": case_id, "attempt": attempt, "arm": arm, **score})
            if reasons:
                excluded.append({"case": case_id, "attempt": attempt, "reasons": reasons})
                for row in pair:
                    row["excluded"] = True
            rows += pair
    return rows, excluded


def diagnostic(plan):
    """An unconfined run (--no-sandbox, or a plan from before the sandbox) is a diagnostic: the agent
    could read the answer, so its passes and failures are not comparison scores."""
    return bool(plan.get("diagnostic")) or not plan.get("sandbox")


def summary(rows, excluded, unconfined=False):
    lines = []
    if unconfined:
        lines += ["Diagnostic run: the arms ran without the sandbox, so Pass and Fail are not comparison scores.", ""]
    lines += ["| Arm | " + " | ".join(COLUMNS.values()) + " |", "| --- |" + " --- |" * len(COLUMNS)]
    for arm in ARMS:
        mine = [r for r in rows if r["arm"] == arm]
        counts = [sum(1 for r in mine if r["verdict"] == v and (v in (ERROR, RUNTIME) or not r.get("excluded")))
                  for v in COLUMNS]
        lines.append(f"| {arm} | " + " | ".join(map(str, counts)) + " |")
    lines.append("")
    lines.append(f"Pairs excluded by the load check: {len(excluded)}")
    for d in excluded:
        lines.append(f"- {d['case']} attempt {d['attempt']}: {'; '.join(d['reasons'])}")
    judged = sum(1 for r in rows if r.get("judge") and r["verdict"] == PASS and not r.get("excluded"))
    if judged:
        lines.append(f"Passes that leave a claim of meaning to a judge: {judged} (listed under judge in results.json)")
    return "\n".join(lines)


def score_controls(cases, folder=CONTROLS):
    """Score every canned control. Return (rows, surprises)."""
    rows, surprises = [], []
    for path in sorted(Path(folder).glob("*/*.json")):
        control = json.loads(path.read_text())
        got = grade_run(cases[path.parent.name], control["meta"], control["events"])
        rows.append((path.parent.name, path.stem, control["expect"], got["verdict"]))
        if got["verdict"] != control["expect"]:
            surprises.append(f"{path.parent.name}/{path.stem}: expected {control['expect']}, got {got['verdict']}")
    return rows, surprises


def grader_revision():
    def out(*args):
        return subprocess.run(["git", *args], cwd=HERE.parent, capture_output=True, text=True).stdout.strip()
    return {"commit": out("log", "-1", "--format=%H", "--", "evals/grade.py", "evals/checks"),
            "dirty": bool(out("status", "--porcelain", "--", "evals/grade.py", "evals/checks"))}


class Parser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(2, "evals: unknown or missing arguments; run with --help for usage\n")


def main(argv=None):
    parser = Parser(description=__doc__.splitlines()[0])
    parser.add_argument("run_dir", nargs="?", type=Path, help="folder of run records from evals.run")
    parser.add_argument("--controls", action="store_true", help="score the canned controls")
    parser.add_argument("--table", action="store_true", help="print the case table")
    parser.add_argument("--current-cases", action="store_true",
                        help="grade a run folder with the checkout's case files, not the recorded commit's")
    args = parser.parse_args(argv)
    if args.table or args.controls:
        cases = load_cases()
        if args.table:
            print(case_table(cases), end="")
            return 0
        rows, surprises = score_controls(cases)
        for case_id, name, expect, got in rows:
            print(f"{'PASS' if expect == got else 'FAIL'} {case_id}/{name}: expected {expect}, got {got}")
        return 1 if surprises else 0
    if not args.run_dir:
        parser.error("")
    try:
        plan = json.loads((args.run_dir / "plan.json").read_text())
        if args.current_cases:
            cases, source = load_cases(), "checkout"
        else:
            cases, source = load_cases_at(plan["cases_commit"], plan["cases"]), plan["cases_commit"]
        if not isinstance(plan.get("attempts"), int) or set(plan["cases"]) - set(cases):
            raise ValueError
    except (OSError, ValueError, KeyError, TypeError):
        print("evals: cannot grade this folder with its recorded cases: check plan.json, or pass --current-cases",
              file=sys.stderr)
        return 2
    rows, excluded = grade_runs(args.run_dir, cases, plan)
    unconfined = diagnostic(plan)
    if unconfined:
        for row in rows:
            row["excluded"] = True
    results = {"cases_from": source, "grader": grader_revision(), "diagnostic": unconfined, "rows": rows,
               "excluded": excluded}
    (args.run_dir / "results.json").write_text(json.dumps(results, indent=2) + "\n")
    print(summary(rows, excluded, unconfined))
    return 0


if __name__ == "__main__":
    sys.exit(main())
