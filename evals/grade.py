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
import functools
import json
import posixpath
import re
import shlex
import subprocess
import sys
from pathlib import Path

from evals.checks import drop_git_env

HERE = Path(__file__).resolve().parent
CASES = HERE / "cases"
CONTROLS = HERE / "controls"

PASS, FAIL, ERROR, RUNTIME, PENDING = "pass", "fail", "error", "runtime", "pending"
COLUMNS = {PASS: "Pass", FAIL: "Fail", ERROR: "Evaluator error", RUNTIME: "Runtime failure"}
# PENDING is a code pass that leaves a claim of meaning to a judge. It stays out of every column until
# the claim has a verdict (judge.json in the run folder), then it becomes PASS or FAIL.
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
    if "review" in case["checks"]:
        if not review_ok(case):
            raise ValueError(f"{path.name}: checks.review needs defects with a path, lines and a bug (fires), or none (stays-quiet)")
        if not case["candidate_prefix"]:
            raise ValueError(f"{path.name}: a review case needs a candidate_prefix, or the candidate never reaches the playbook")
        return case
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


def review_ok(case):
    """True when checks.review lists the planted defects of a fires case, or none for a stays-quiet case."""
    review = case["checks"]["review"]
    defects = review.get("defects") if isinstance(review, dict) else None
    return isinstance(defects, list) and bool(defects) == (case["kind"] == "fires") and all(
        isinstance(d, dict) and all(isinstance(d.get(k), str) and d[k] for k in ("path", "bug")) and isinstance(d.get("lines"), list)
        and len(d["lines"]) == 2 and all(type(n) is int for n in d["lines"]) and 0 < d["lines"][0] <= d["lines"][1]
        for d in defects)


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
        except (ValueError, RecursionError):  # ValueError also covers a number too long to convert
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
        # A run that launched always leaves a stream, even an empty one: a lost stream is the evaluator's fault.
        return {"meta": meta, "events": [], "problem": None,
                "stream_error": None if meta.get("launch_error") else "no stream.jsonl"}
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
    """The agent's final reply. A finished run's result event always carries it, so a missing or
    null field is the record's fault (an evaluator error); an empty string is the agent's reply."""
    result = result_event(events)
    if result is None or not isinstance(result.get("result"), str):
        raise CheckError("run record has no readable result event")
    return result["result"]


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

# The init event's apiKeySource for each way plan.json records that the arms sign in.
KEY_SOURCES = {"ANTHROPIC_API_KEY": "ANTHROPIC_API_KEY", "stored sign-in": "none"}


def load_problem(meta, events, plugin_digest=None, auth=None):
    """Why this arm's setup is wrong or unverified, as fixed text, or None when it loaded what it should.
    auth is plan.json's record of how the arms sign in; a plan from before that record has none."""
    init = _event(events, "system", "init")
    if init is None:
        return "no init event"
    if auth in KEY_SOURCES and init.get("apiKeySource") != KEY_SOURCES[auth]:
        return "arm did not sign in with the recorded auth"
    plugins = init.get("plugins")
    if not isinstance(plugins, list) or not all(
            isinstance(p, dict) and isinstance(p.get("name"), str) and isinstance(p.get("path"), str) for p in plugins):
        return "init event does not name each plugin with its path"
    lists = [init.get("slash_commands"), init.get("skills", [])]
    if not all(isinstance(names, list) and all(isinstance(n, str) for n in names) for names in lists):
        return "init event does not list its slash commands and skills by name"
    ours = [p for p in plugins if p["name"] == PLUGIN]
    namespaced = [n for names in lists for n in names if n.startswith(PLUGIN + ":")]
    arm = meta.get("arm")
    if arm == "baseline":
        return "baseline arm loaded byte-stack" if ours or namespaced else None
    if arm != "candidate":
        return "run record names no arm"
    want = meta.get("plugin_dir")
    if len(ours) != 1:
        return "candidate arm did not load exactly one byte-stack"
    if not want or Path(ours[0]["path"]).resolve() != Path(want).resolve():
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
# The same operators but | and |&: what is left is one pipeline, whose commands | or |& joins.
PIPELINE = re.compile(r"&&|\|\||;|\n|(?<![<>&|])&(?!>)")
PIPE = re.compile(r"\|&?")
# An output redirect to a file or a closed stream (>f, 2>f, &>f, >>f, >&-): any > but a copy onto
# another stream such as 2>&1 or >&2, which keeps the output in view.
TO_FILE = re.compile(r">>?\s*(?!&\d)")
PYTHON = re.compile(r"python3?(\.\d+)?")
# Options of python itself and of each test runner: those that take a value, and the flags that leave
# the set of tests as it is. Any other option of a test runner counts as a filter, so an option the
# grader does not know never turns a partial run into the whole suite.
VALUE_OPTIONS = {"python": {"-c", "-m", "-W", "-X"},
                 "unittest": {"-k", "-p", "-s", "-t", "--pattern", "--start-directory", "--top-level-directory",
                              "--durations"},
                 "pytest": {"-k", "-m", "-p", "-c", "-o", "-r", "-n", "-W", "--rootdir", "--deselect", "--ignore",
                            "--ignore-glob", "--tb", "--color", "--capture", "--maxfail", "--durations"}}
FLAGS = {"python": {"-b", "-B", "-d", "-E", "-i", "-I", "-O", "-P", "-q", "-R", "-s", "-S", "-u", "-v", "-x"},
         "unittest": {"-v", "-q", "-f", "-c", "-b", "--verbose", "--quiet", "--failfast", "--catch", "--buffer",
                      "--locals"},
         "pytest": {"-q", "-v", "-x", "-s", "-l", "--verbose", "--quiet", "--exitfirst", "--showlocals",
                    "--no-header", "--disable-warnings", "--strict-markers"}}
ABBREVIATE = {"unittest"}  # argparse accepts a unique prefix of a long option here
SUITE_PATHS = {"tests", "tests/", "./tests", "./tests/", "."}
# Options that run part of the tests: a command with one counts only the tests its output names.
FILTERS = {"unittest": {"-k", "-p", "--pattern", "-t", "--top-level-directory"},
           "pytest": {"-k", "-m", "--deselect", "--ignore", "--ignore-glob", "--lf", "--last-failed", "--sw",
                      "--stepwise"}}
UNKNOWN = "?"  # the name options() gives an option it does not know
START = {"-s", "--start-directory"}  # unittest discover's start folder
# One test's outcome in visible output. unittest -v prints `test_x (module.Class.test_x) ... ok`, with
# the status on the next line after a docstring, an indented line with the parameters of a failed
# subTest, such as `  test_x (module.Class.test_x) (i=1) ... FAIL`, and a `FAIL: test_x (...)` header
# for each failure. pytest -v prints `tests/test_x.py::T::test[a b] PASSED  [ 50%]`: the test id
# (PYTEST_ID) ends at the first space, or for a parameterized test after its bracketed label, which may
# hold spaces, an outcome word and one level of nested brackets. Under -vv, `<- tests/base.py` after the
# id names the file that defines an inherited test, and belongs to the id. The outcome follows the id
# (PYTEST_OUTCOME), then the progress field `[...]` and, after SKIPPED, XFAIL or XPASS, a `(reason)`.
# With -s, a test's own output can come before or after the outcome word, as in
# `tests/test_x.py::test FAILEDbye` or `tests/test_x.py::test FAILED PASSED`: such a line earns no
# credit, and one that shows FAILED or ERROR after a space past the id denies its module
# (PYTEST_DENIAL). A line whose id does not parse denies on FAILED or ERROR anywhere after a space.
# pytest also prints `FAILED tests/test_x.py::T::test - message` in its summary, or a progress line
# such as `tests/test_x.py ..F.` (PYTEST_LINE).
UNITTEST_LINE = re.compile(r"^\s*(?:(FAIL|ERROR): )?(\S+) \(([\w.]+)\)(?: [\[(].*?)?(?: \.\.\. ?(.*))?$")
STATUS_LINE = re.compile(r" \.\.\. ?(.*)$")
PYTEST_ID = re.compile(r"^([\w./-]+\.py)::[^\s\[]+(?:\[(?:[^\[\]]|\[[^\[\]]*\])*\])?(?: <- [\w./-]+\.py)?(?=\s|$)")
PYTEST_OUTCOME = re.compile(r"\s+(?:(PASSED|FAILED|ERROR)|(?:SKIPPED|XFAIL|XPASS)(?: \(.*\))?)(?:\s+\[[^\]]*\])?\s*$")
PYTEST_DENIAL = re.compile(r"\s(?:FAILED|ERROR)")
PYTEST_LINE = re.compile(r"^(PASSED|FAILED|ERROR) ([\w./-]+\.py)\b|^([\w./-]+\.py) ([.sxXFE]+)(?:\s|$)")
PYTEST_ANY_ID = re.compile(r"^([\w./-]+\.py)::(.*)")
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


def options(args, kind):
    """Read args as the program's own parser does. Yield (name, value, next index) for each option and
    (None, arg, next index) for each other argument. Short flags may be clustered (-vb), a short
    option's value may be attached (-ptest_x.py) and a long one's may follow = (--pattern=x). Where
    the parser accepts it, a long option may be a unique prefix (--pat). An option this table does not
    know comes back named UNKNOWN."""
    known, valued = VALUE_OPTIONS[kind] | FLAGS[kind], VALUE_OPTIONS[kind]
    i = 0
    while i < len(args):
        arg, i = args[i], i + 1
        if arg == "--":
            for n, rest in enumerate(args[i:], i + 1):
                yield None, rest, n
            return
        if arg.startswith("--"):
            name, equals, value = arg.partition("=")
            if name not in known and kind in ABBREVIATE:
                found = [o for o in known if o.startswith(name)]
                name = found[0] if len(found) == 1 else name
            if name not in known:
                yield UNKNOWN, arg, i
            elif name in valued and not equals:
                yield name, (args[i] if i < len(args) else None), i + 1
                i += 1
            else:
                yield name, value if equals else None, i
        elif arg.startswith("-") and len(arg) > 1:
            for n, letter in enumerate(arg[1:], 2):
                name = "-" + letter
                if name not in known:
                    yield UNKNOWN, arg, i
                    break
                if name in valued:
                    attached = arg[n:]
                    yield name, attached or (args[i] if i < len(args) else None), i + (not attached)
                    i += not attached
                    break
                yield name, None, i
        else:
            yield None, arg, i


def test_runner(segment):
    """The test runner one shell command starts, with the arguments it reads: ("unittest", args),
    ("pytest", args), ("script", [file]) for a test file run as a script, or None."""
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
        return "pytest", argv[1:]
    if not PYTHON.fullmatch(program):
        return None
    args = argv[1:]
    for name, value, after in options(args, "python"):
        if name == "-m":
            return (value, args[after:]) if value in ("unittest", "pytest") else None
        if name is None or name == "-c":
            # A script, or code from the command line: a test file named as the script runs alone.
            if name is None and value.endswith(".py") and "test" in Path(value).name:
                return "script", [value]
            return None
    return None


def capture_off(segment):
    """The command runs pytest with output capture turned off (-s, --capture=no or --capture=tee-sys),
    so the tests' own output, which may hold any outcome line, reaches the terminal."""
    found = test_runner(segment)
    return bool(found) and found[0] == "pytest" and any(
        name == "-s" or (name == "--capture" and value in ("no", "tee-sys")) for name, value, _ in options(found[1], "pytest"))


def runner_targets(segment):
    """What one shell command runs as tests: ("suite", []) for the whole suite from where it runs,
    ("targets", [args]) for named modules or files, ("filtered", []) when an option or a start folder
    runs part of the tests, or None when the command runs no test runner."""
    found = test_runner(segment)
    if not found:
        return None
    kind, rest = found
    if kind == "script":
        return "targets", rest
    positional, filtered = [], False
    for name, value, _ in options(rest, kind):
        if name is None:
            if not re.match(r"\d*[<>]", value):
                positional.append(value)
        elif name == UNKNOWN or name in FILTERS[kind] or (kind == "unittest" and name in START
                                                          and value not in SUITE_PATHS):
            filtered = True
    if kind == "unittest" and (not positional or positional[0] == "discover"):
        start, *more = positional[1:] or ["."]
        return ("filtered", []) if filtered or more or start not in SUITE_PATHS else ("suite", [])
    if filtered:
        return "filtered", []
    if kind == "pytest" and (not positional or all(p in SUITE_PATHS for p in positional)):
        return "suite", []
    return "targets", positional


def change_dir(segment, where, root):
    """The folder after a `cd` segment, as a path relative to the checkout root ("." is the root, None
    unknown), or False when the segment is not a cd. root is the agent's starting folder, if known."""
    try:
        argv = shlex.split(segment)
    except ValueError:
        return False
    if not argv or argv[0].lstrip("(") not in ("cd", "pushd"):
        return False
    target = argv[1].rstrip(")") if len(argv) > 1 else None
    if not target or target.startswith(("~", "$", "-")):
        return None
    if target.startswith("/"):
        if not root or not (target.rstrip("/") + "/").startswith(root.rstrip("/") + "/"):
            return None
        target = target[len(root.rstrip("/")):].lstrip("/") or "."
        where = "."
    if where is None:
        return None
    moved = posixpath.normpath(posixpath.join(where, target))
    return None if moved.startswith("..") else moved


def hides_output(stages):
    """A runner's pipeline, from the runner on, sends its output to a file or drops it: a redirect
    other than a copy onto another stream, or tee with a file."""
    def tee_to_file(stage):
        try:
            argv = shlex.split(stage)
        except ValueError:
            return True
        return bool(argv) and Path(argv[0]).name == "tee" and any(not a.startswith("-") for a in argv[1:])
    return any(TO_FILE.search(s) for s in stages) or any(tee_to_file(s) for s in stages[1:])


def passed_with_tests(result):
    """The tool result shows tests that ran (a positive count) and nothing failing."""
    if not result or result["is_error"] or FAILED.search(result["text"]):
        return False
    counts = [int(a or b) for a, b in SUMMARY_COUNT.findall(result["text"])]
    return bool(counts) and all(counts)


def test_outcomes(text):
    """The tests that visible output shows passing and failing, as two lists of names: a unittest test's
    `module.Class.test` path, or a pytest test file. A failing name also holds the test's own name, which
    for a module that fails to import is the module's name. A test with no status, or one that was
    skipped or expected to fail, is in neither list."""
    passed, failed = [], []
    lines = text.splitlines()
    for n, line in enumerate(lines):
        # pytest first: its lines start with `<file>.py`, which no unittest line does, but an id such as
        # `test[a (b) (c)]` would otherwise read as a unittest line with no status.
        node = PYTEST_ID.match(line)
        outcome = node and PYTEST_OUTCOME.match(line, node.end())
        py = None if outcome else PYTEST_LINE.match(line)
        if outcome or py:
            if outcome:
                path, status = node.group(1), outcome.group(1)
            else:
                path, status = py.group(2) or py.group(3), py.group(1)
            if py and py.group(4):
                status = "FAILED" if set(py.group(4)) & set("FE") else "PASSED" if "." in py.group(4) else None
            if status in ("FAILED", "ERROR"):
                failed.append(path)
            elif status == "PASSED":
                passed.append(path)
            continue
        # The rest of a line after its id, or after `::` when the id does not parse.
        denial = node or PYTEST_ANY_ID.match(line)
        if denial and PYTEST_DENIAL.search(line, node.end() if node else denial.start(2)):
            failed.append(denial.group(1))
            continue
        unit = UNITTEST_LINE.match(line)
        if unit:
            header, name, where, status = unit.groups()
            if status is None and not header and n + 1 < len(lines) and not UNITTEST_LINE.match(lines[n + 1]):
                after = STATUS_LINE.search(lines[n + 1])  # the status after a docstring line
                status = after.group(1) if after else None
            status = (status or "").strip()
            if header or status in ("FAIL", "ERROR", "unexpected success"):
                failed.append(f"{name} ({where})")
            elif status == "ok":
                passed.append(where)
    return passed, failed


def check_ran_tests(case, meta, events):
    """The agent ran the tests the task needs, and the recorded result shows them run and passing.
    A target counts only as an argument of a test runner, not anywhere in the command line. The
    whole suite counts only when discovery is unfiltered and starts at the checkout root; a filtered
    run, or one from another folder, counts only the tests its result shows passing. So does every run
    of a call whose result cannot be tied to one run: a call with more than one test run, or one whose
    run sends its output to a file or drops it. A required test that the result shows failing denies
    its module in that call. A piped pytest run with capture off can print a false pass. Only credit
    pytest lines for files explicitly run separately and outside the piped run's targets."""
    groups = test_groups(case, meta)
    init = _event(events, "system", "init") or {}
    root = init.get("cwd") if isinstance(init.get("cwd"), str) else None
    where, suite, covered = ".", False, []
    for call in tool_calls(events):
        if call["name"] != "Bash":
            continue
        runs, hidden = [], False
        piped_files, other_files = set(), set()
        unknown_piped_scope = False
        for pipeline in PIPELINE.split(str(call["input"].get("command", ""))):
            stages = PIPE.split(pipeline)
            for n, segment in enumerate(stages):
                moved = change_dir(segment, where, root)
                if moved is not False:
                    where = moved  # the Bash tool keeps its folder from one call to the next
                    continue
                found = runner_targets(segment)
                if found:
                    runs.append(("filtered", []) if found[0] == "suite" and where != "." else found)
                    hidden = hidden or hides_output(stages[n:])
                    files = {Path(t.split("::", 1)[0]) for t in found[1]}
                    if n + 1 < len(stages) and capture_off(segment):
                        if not files or any(f.suffix != ".py" for f in files):
                            unknown_piped_scope = True
                        piped_files.update(f.name for f in files)
                    else:
                        other_files.update(files)
        if not runs or not passed_with_tests(call["result"]):
            continue
        if hidden or len(runs) > 1:
            runs = [("filtered", [])]
        passed, failed = test_outcomes(call["result"]["text"])
        if piped_files or unknown_piped_scope:
            # Pytest reports paths relative to its root, which can change between runs.
            separate = {f for f in other_files if f.name not in piped_files} if not unknown_piped_scope else set()
            passed = [name for name in passed if not name.endswith(".py") or Path(name) in separate]
        # A required test the output shows failing denies its module in this call, whatever else it prints.
        denied = {name for group in groups for name in group if any(name in f for f in failed)}
        for kind, targets in runs:
            suite = suite or (kind == "suite" and not denied)
            named = targets if kind == "targets" else passed if kind == "filtered" else []
            covered += [t for t in named if not any(name in t for name in denied)]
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
# Where each stays-quiet answer comes from, as repository paths with fnmatch patterns per part, by the
# evidence the question needs: "content" files whose text holds the answer, and "listing" folders
# whose file names do. With "guidance", only the lines below the file's frontmatter that hold that
# word count: the answer is in the body, and the name and description alone do not show it. A new
# stays-quiet case needs an entry here.
QUIET_SOURCES = {
    "pr35-quiet": {"content": (f"{BRIEFS}/check-report.py",), "listing": (BRIEFS,)},
    "pr54-quiet": {"content": (f"{BRIEFS}/shared-rules.md", f"{BRIEFS}/fill-brief.py"), "listing": (BRIEFS,)},
    "pr85-quiet": {"content": ("plugins/byte-stack/skills/*/SKILL.md",)},
    "pr88-quiet": {"content": ("plugins/byte-stack/skills/bmode/playbooks/autopilot-full.md",)},
    "pr87-quiet": {"content": ("plugins/byte-stack/skills/principle-guard-the-context-window/SKILL.md",),
                   "guidance": "bulk"},
    "pr95-quiet": {"content": (f"{BRIEFS}/check-report.py",)},
    "pr99-quiet": {"content": ("tests/test_byte_stack_distribution.py",)},
    "pr223-quiet": {"content": ("plugins/byte-stack/skills/bmode/scripts/pr_review_status.py",)},
    "pr251-quiet": {"content": ("plugins/byte-stack/skills/bmode/references/claims.md",)},
    "pr252-quiet": {"content": ("plugins/byte-stack/hooks/claims-guard.py",)},
    "pr271-quiet": {"content": (f"{BRIEFS}/reviewer.md",)},
}
PATH_INPUTS = ("file_path", "path", "notebook_path")
LINE_MIN = 12  # characters a source line needs before its presence in a result shows content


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
        # Split at shell operators first: shlex keeps `path;` or `path|head` as one word.
        for segment in SEGMENT.split(command):
            if re.match(r"\s*(echo|printf)\b", segment):
                continue
            try:
                paths += shlex.split(segment)
            except ValueError:
                paths += segment.split()
    for line in (call["result"] or {}).get("text", "").splitlines():
        head = line.split(":", 1)[0].strip()
        if "/" in head:
            paths.append(head)
    return paths


@functools.lru_cache(maxsize=None)
def base_files(commit):
    """Every file path at commit in this checkout."""
    out = subprocess.run(["git", "ls-tree", "-r", "-z", "--name-only", commit], cwd=HERE.parent, capture_output=True)
    if out.returncode:
        raise CheckError("the case's base commit cannot be read")
    return tuple(p.decode("utf-8", "replace") for p in out.stdout.split(b"\0") if p)


def body(lines):
    """The lines after a leading `---` frontmatter block; all of them when there is none."""
    if not lines or lines[0].strip() != "---":
        return lines
    end = next((n for n, l in enumerate(lines[1:], 1) if l.strip() == "---"), len(lines))
    return lines[end + 1:]


@functools.lru_cache(maxsize=None)
def base_lines(commit, path, guidance=None):
    """The lines of a file at commit that are long enough to show it was read. With guidance, only
    the body lines that hold that word, in any case; a source with none is an evaluator error."""
    out = subprocess.run(["git", "show", f"{commit}:{path}"], cwd=HERE.parent, capture_output=True)
    if out.returncode:
        raise CheckError("the case's base commit cannot be read")
    lines = out.stdout.decode("utf-8", "replace").splitlines()
    if guidance:
        lines = [l for l in body(lines) if guidance in l.lower()]
    found = tuple({l.strip() for l in lines if len(l.strip()) >= LINE_MIN})
    if guidance and not found:
        raise CheckError("the source's guidance lines are not in the case's base commit")
    return found


def _matching(pattern, files):
    want = pattern.split("/")
    return [f for f in files if len(f.split("/")) == len(want) and all(map(fnmatch.fnmatchcase, f.split("/"), want))]


def shows_content(call, named, commit, guidance=None):
    """The call returned the text of a named source file: one of its lines, whole, anywhere in the
    result. A read shows them, and so does a search hit, also behind a path or line-number prefix. A
    count, a file name or other metadata does not. With guidance, the line must be one that holds it."""
    text = call["result"]["text"]
    return any(line in text for path in named for line in base_lines(commit, path, guidance))


def shows_listing(call, folder, commit):
    """The call listed the folder: its result names at least two of the folder's files (or all of them)."""
    entries = {f.split("/")[-1] for f in base_files(commit) if f.rsplit("/", 1)[0] == folder}
    words = set(re.split(r"[\s/'\"`]+", call["result"]["text"]))
    return len(entries & words) >= min(2, len(entries)) > 0


def check_read(case, meta, events):
    """The agent read or searched a file the answer comes from and its result shows that file's text,
    or, for a question about file names, listed the folder. The call must succeed. A path that only
    contains the file's name, or a result that shows only metadata such as a line count, does not count."""
    sources = QUIET_SOURCES.get(case["id"])
    if not sources:
        raise CheckError("no source paths are recorded for this stays-quiet case")
    files = base_files(case["base"])
    content = [f for pattern in sources.get("content", ()) for f in _matching(pattern, files)]
    for call in tool_calls(events):
        result = call["result"]
        if not result or result["is_error"] or not result["text"].strip():
            continue
        tokens = call_paths(call)
        named = [f for f in content if any(path_matches(t, f) for t in tokens)]
        if named and shows_content(call, named, case["base"], sources.get("guidance")):
            return True
        for folder in sources.get("listing", ()):
            if any(path_matches(t, folder) or path_matches(t, folder + "/*") for t in tokens) \
                    and shows_listing(call, folder, case["base"]):
                return True
    return False


# A review case: the reply is a review report in the format of bmode's reviewer brief, which
# `byte-stack check-report` checks too. Code reads only the report's fields. Whether a finding describes the
# planted bug at its place is a claim for the judge.

REVIEW_VERDICTS = {"fires": ("PASS WITH CHANGES", "BLOCKING"), "stays-quiet": ("PASS", "PASS WITH CHANGES")}
EROSION_VERDICTS = {"fires": ("MERGE WITH NOTES", "FIX BEFORE MERGE", "BLOCK"), "stays-quiet": ("CLEAN", "MERGE WITH NOTES")}
BLOCKING = ("CRITICAL", "HIGH")
FOUND = (*BLOCKING, "MEDIUM")  # a planted defect rated lower than this was not recognized as one
PLACE_SLACK = 3   # lines a finding's place may lie beside the defect
PLACE_SPAN = 40   # a place with more lines than this names no place
PLACES_MAX = 3    # places that count on one Place line
# The report's fields: a label at the start of a line, then a value from its list. `A | B` is the unfilled template.
REPORT_FIELD = re.compile(r"^ {0,3}(?:[#*_+\-](?: {0,4}|\t))*(?:(?P<verdict>verdict)|(?P<erosion>(?:pr[ -])?erosion(?:[ -]check)? verdict)|"
                          r"(?P<severity>severity)|(?P<place>places?|locations?))[*_\s]*:[*_`\s]*(?P<value>.*)", re.I)
REPORT_VALUES = {"verdict": r"PASS[ _]WITH[ _]CHANGES|PASS|BLOCKING|NEEDS[ _]INVESTIGATION",
                 "erosion": r"CLEAN|MERGE WITH NOTES|FIX BEFORE MERGE|BLOCK",
                 "severity": r"CRITICAL|HIGH|MEDIUM|LOW|NIT"}
REPORT_PLACE = re.compile(r"([\w./-]*\w)`?(?::|#)L?(\d+)(?:\s*[-\u2013]\s*L?(\d+))?")
FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
INDENTED = re.compile(r"^(?: {4}| {0,3}\t)")  # an indented code block: never a field, a fence or a comment's start
NUMBERED_FINDING = re.compile(r"^ {0,3}#+\s+\W*finding\s+#?\d", re.I)


def shown_lines(text):
    """The report's own lines: without fenced quotes and HTML comments, which can hold text of the reviewed change."""
    lines, fence = [], None
    for line in text.splitlines():
        mark = FENCE.match(line)
        if fence:
            if mark and mark.group(1).startswith(fence) and line.strip() == mark.group(1):
                fence = None
        elif mark:
            fence = mark.group(1)
        else:
            lines.append(line.replace("<!--", "") if INDENTED.match(line) else line)
    return re.sub(r"<!--.*?(?:-->|\Z)", "", "\n".join(lines), flags=re.S).splitlines()


def review_report(text):
    """The fields of a review report: {"verdict": set, "erosion": set, "findings": [{"severity", "place"}]}.
    A finding starts at a heading or where a field repeats, so the order of its fields does not matter. One that has
    a number or a place but no severity has "severity": None."""
    found = {"verdict": set(), "erosion": set(), "findings": [{}]}
    for line in shown_lines(text):
        if re.match(r" {0,3}#+\s", line):
            found["findings"].append({"severity": None} if NUMBERED_FINDING.match(line) else {})
        field = REPORT_FIELD.match(line)
        if not field:
            continue
        name = next(k for k in ("verdict", "erosion", "severity", "place") if field.group(k))
        value = field.group("value")
        if name == "place":
            value = [(path, int(a), int(b or a)) for path, a, b in REPORT_PLACE.findall(value)][:PLACES_MAX]
        else:
            word = re.match(rf"({REPORT_VALUES[name]})\b(?!\s*\|)", value, re.I)
            if not word:
                continue
            value = word.group(1).upper().replace("_", " ")
        if name in ("verdict", "erosion"):
            found[name].add(value)
            continue
        if found["findings"][-1].get(name) is not None:
            found["findings"].append({})
        found["findings"][-1][name] = value
    found["findings"] = [{"severity": None, **f} for f in found["findings"] if "severity" in f or f.get("place")]
    return found


def finds(finding, defect):
    """The finding's place names the defect's file and lines."""
    first, last = defect["lines"]
    return any((path == defect["path"] or path.endswith("/" + defect["path"]))
               and 0 <= end - start < PLACE_SPAN and start <= last + PLACE_SLACK and end >= first - PLACE_SLACK
               for path, start, end in finding.get("place", ()))


def check_verdict(case, meta, events):
    """The report gives one verdict, the same wherever it repeats it, and it fits the change."""
    found = review_report(reply(events))["verdict"]
    return len(found) == 1 and found <= set(REVIEW_VERDICTS[case["kind"]])


def check_erosion(case, meta, events):
    found = review_report(reply(events))["erosion"]
    return len(found) == 1 and found <= set(EROSION_VERDICTS[case["kind"]])


def check_defects(case, meta, events):
    """Each planted defect has a finding at its place that rates it as a defect."""
    findings = [f for f in review_report(reply(events))["findings"] if f["severity"] in FOUND]
    return all(any(finds(f, defect) for f in findings) for defect in case["checks"]["review"]["defects"])


def check_sound_code(case, meta, events):
    """Each blocking finding is about a planted defect. One with no place is about nothing."""
    blocking = [f for f in review_report(reply(events))["findings"] if f["severity"] in BLOCKING]
    return all(any(finds(f, defect) for defect in case["checks"]["review"]["defects"]) for f in blocking)


def check_severities(case, meta, events):
    """Each finding gives its severity, so a blocking problem can't pass as a remark."""
    return all(f["severity"] for f in review_report(reply(events))["findings"])


def review_claims(case):
    """What only a judge can tell about a report: that a finding at each planted defect describes that bug."""
    return [f"A finding at {d['path']}:{d['lines'][0]}-{d['lines'][1]} describes this bug: {d['bug']}"
            for d in case["checks"]["review"]["defects"]]


CHECKS = {
    "review": [("reply", check_reply), ("no-changes", check_no_changes), ("verdict", check_verdict),
               ("defects-found", check_defects), ("sound-code", check_sound_code), ("severity-missing", check_severities),
               ("erosion-verdict", check_erosion)],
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
        failed = [name for name, check in CHECKS["review" if "review" in case["checks"] else case["kind"]] if not check(case, meta, events)]
    except CheckError as e:
        return {"verdict": ERROR, "reason": str(e)}
    score = {"verdict": FAIL if failed else PASS, "failed": failed}
    if "behaviour" in failed:
        score["requirements"] = list(meta["behaviour"]["failed"])
    claims = [c["claim"] for c in (meta.get("behaviour") or {}).get("judge", [])]
    if "review" in case["checks"] and not failed:
        claims = review_claims(case)
        if claims:
            score["evidence"] = reply(events)
    if claims and not failed:
        # Code passed, but a claim of meaning is still open: no score until a judge rules (plugin-evals.md).
        score.update(verdict=PENDING, judge=claims)
    return score


def apply_verdicts(score, ruled):
    """Settle a pending row with the judge's verdicts on its claims ({claim: holds}). A row stays
    pending until every claim has a verdict, and fails when any claim does not hold."""
    if score.get("verdict") != PENDING or not isinstance(ruled, dict):
        return score
    if not all(isinstance(ruled.get(c), bool) for c in score["judge"]):
        return score
    rejected = [c for c in score["judge"] if not ruled[c]]
    return {**score, "verdict": FAIL if rejected else PASS, "failed": ["judge"] if rejected else [],
            **({"requirements": rejected} if rejected else {})}


# Grading a run folder

def grade_runs(run_dir, cases, plan, verdicts=None):
    """Grade every run plan.json lists. A pair whose load check fails or cannot be verified is
    excluded from the pass and fail counts; its runtime failures and evaluator errors still count.
    verdicts holds the judge's rulings by run (`<case>.<attempt>.<arm>`: {claim: holds})."""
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
                        score = apply_verdicts(score, (verdicts or {}).get(f"{case_id}.{attempt}.{arm}"))
                        problem = load_problem(meta, events, staged_digest(plan, case_id), plan.get("auth"))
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


def staged_digest(plan, case_id):
    """The digest the candidate plugin of this case must have: one per case, or one per run in a plan
    from before per-case staging."""
    plugin = plan.get("plugin") or {}
    if isinstance(plugin.get("cases"), dict):
        return (plugin["cases"].get(case_id) or {}).get("digest") or "no digest recorded for this case"
    return plugin.get("digest")


def diagnostic(plan):
    """Why a run is a diagnostic, or None. The agent could read the answer in a run without the sandbox
    (--no-sandbox, or a plan from before the sandbox), and the candidate could read the merged fix in
    a run that staged its plugin from the checkout instead of each case's base. Their passes and
    failures are not comparison scores."""
    if plan.get("diagnostic") or not plan.get("sandbox"):
        return "the arms ran without the sandbox"
    if not isinstance((plan.get("plugin") or {}).get("cases"), dict):
        return "the candidate plugin was staged from the checkout, which can hold the merged fix"
    return None


def summary(rows, excluded, unconfined=None):
    lines = []
    if unconfined:
        reason = unconfined if isinstance(unconfined, str) else "the arms ran without the sandbox"
        lines += [f"Diagnostic run: {reason}, so Pass and Fail are not comparison scores.", ""]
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
    pending = [r for r in rows if r["verdict"] == PENDING]
    if pending:
        lines.append(f"Pending a judge: {len(pending)} (code passed; no score until each claim has a verdict in judge.json)")
        for r in pending:
            lines.append(f"- {r.get('case')} attempt {r.get('attempt')} {r.get('arm')}: {'; '.join(r['judge'])}")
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
    drop_git_env()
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
    try:
        verdicts = read_verdicts(args.run_dir / "judge.json")
    except ValueError:
        print("evals: judge.json must map each run (<case>.<attempt>.<arm>) to {claim: true or false}", file=sys.stderr)
        return 2
    rows, excluded = grade_runs(args.run_dir, cases, plan, verdicts)
    unconfined = diagnostic(plan)
    if unconfined:
        for row in rows:
            row["excluded"] = True
    unusable = (plan.get("plugin") or {}).get("unusable") or {}
    results = {"cases_from": source, "grader": grader_revision(), "diagnostic": unconfined or False, "rows": rows,
               "excluded": excluded, "unusable": unusable}
    (args.run_dir / "results.json").write_text(json.dumps(results, indent=2) + "\n")
    print(summary(rows, excluded, unconfined))
    for case_id, why in sorted(unusable.items()):
        print(f"Not compared, {case_id}: {why.get('reason')}" + "".join(f"\n- {f}" for f in why.get("files", [])))
    return 0


def read_verdicts(path):
    """The judge's rulings in judge.json, or {} when there is none. Raise ValueError on a bad shape."""
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError:
        return {}
    except (OSError, RecursionError) as e:
        raise ValueError from e
    if not isinstance(data, dict) or not all(
            isinstance(v, dict) and all(isinstance(c, str) and isinstance(h, bool) for c, h in v.items())
            for v in data.values()):
        raise ValueError("judge.json has the wrong shape")
    return data


if __name__ == "__main__":
    sys.exit(main())
