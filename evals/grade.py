"""Code grader for evals/: score recorded runs on observable facts.

Run from the checkout root:
  python3 -m evals.grade RUN_DIR     grade every run record in RUN_DIR, write results.json
  python3 -m evals.grade --controls  score the canned controls; exit 1 on any surprise
  python3 -m evals.grade --table     print the case table for evals/cases/README.md
"""
import argparse
import fnmatch
import json
import re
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


class LoadCheckError(Exception):
    """An arm did not load what it should. The pair is dropped, not scored."""


# Cases

SHA = re.compile(r"^[0-9a-f]{40}$")
CHECK_FIELDS = {
    "fires": {"touch": list, "hidden_tests": list, "test_command": list, "ran": str},
    "stays-quiet": {"answer_contains": list},
}
FIELDS = {"id": str, "kind": str, "neighbour": str, "pr": int, "issue": int, "base": str, "merge": str,
          "held_out": bool, "playbooks": list, "candidate_prefix": str, "prompt": str, "expected": str,
          "failure_to_catch": str, "checks": dict}


def load_case(path):
    """Read one case file and check its shape. Raise ValueError naming the bad field."""
    path = Path(path)
    case = json.loads(path.read_text())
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
    if case["kind"] == "stays-quiet" and case["candidate_prefix"]:
        raise ValueError(f"{path.name}: a stays-quiet case gives both arms the same prompt")
    return case


def load_cases(folder=CASES):
    """Read every case and check that fires and stays-quiet cases pair up."""
    cases = {c["id"]: c for c in map(load_case, sorted(Path(folder).glob("*.json")))}
    for case in cases.values():
        other = cases.get(case["neighbour"])
        if not other or other["neighbour"] != case["id"] or other["kind"] == case["kind"]:
            raise ValueError(f"{case['id']}: neighbour is not a matching case of the other kind")
        if other["held_out"] != case["held_out"] or other["pr"] != case["pr"]:
            raise ValueError(f"{case['id']}: neighbours must share the PR and the held-out flag")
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

def parse_stream(text):
    """Parse claude stream-json output. A line that is not JSON is an evaluator error."""
    events = []
    for n, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        try:
            events.append(json.loads(line))
        except json.JSONDecodeError:
            raise CheckError(f"stream line {n} is not JSON") from None
    return events


def _event(events, kind, subtype=None):
    for e in events:
        if e.get("type") == kind and (subtype is None or e.get("subtype") == subtype):
            return e
    return None


def result_event(events):
    found = [e for e in events if e.get("type") == "result"]
    return found[-1] if found else None


def tool_uses(events, name):
    for e in events:
        if e.get("type") != "assistant":
            continue
        for block in e.get("message", {}).get("content", []):
            if isinstance(block, dict) and block.get("type") == "tool_use" and block.get("name") == name:
                yield block.get("input", {})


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

def runtime_failure(meta, events):
    """Return why the run failed at runtime (auth, rate limit, timeout, budget cap), or None."""
    if meta.get("timed_out"):
        return "timeout"
    result = result_event(events)
    if result is None:
        return "no result event"
    subtype = result.get("subtype", "")
    if subtype != "success":
        return subtype or "unknown result"
    if result.get("is_error"):
        return "api error"
    return None


# Load check: did each arm load what it should?

def load_check(meta, events):
    """Raise LoadCheckError unless the candidate loaded the changed plugin and the baseline no byte-stack."""
    init = _event(events, "system", "init")
    if init is None:
        raise LoadCheckError("no init event")
    plugins = init.get("plugins")
    if not isinstance(plugins, list):
        raise LoadCheckError("init event lists no plugins")
    ours = [p for p in plugins if isinstance(p, dict) and p.get("name") == PLUGIN]
    namespaced = [s for s in init.get("skills", []) + init.get("slash_commands", [])
                  if str(s).startswith(PLUGIN + ":")]
    arm = meta.get("arm")
    if arm == "baseline":
        if ours or namespaced:
            raise LoadCheckError("baseline arm loaded byte-stack")
    elif arm == "candidate":
        want = meta.get("plugin_dir")
        if not want or not any(Path(str(p.get("path", ""))).resolve() == Path(want).resolve() for p in ours):
            raise LoadCheckError("candidate arm did not load the changed plugin")
        if not namespaced:
            raise LoadCheckError("candidate arm loaded no byte-stack skill")
    else:
        raise LoadCheckError("run record names no arm")


# Checks: facts only. Each returns True or False, or raises CheckError when it cannot tell.

def changed(meta):
    return _need(meta, "changed_files", list)


def check_reply(case, meta, events):
    return bool(reply(events).strip())


def check_touch(case, meta, events):
    files = changed(meta)
    return all(any(fnmatch.fnmatchcase(f, pat) for f in files) for pat in case["checks"]["touch"])


def check_hidden_tests(case, meta, events):
    tests = _need(meta, "hidden_tests", dict)
    if not isinstance(tests.get("exit_code"), int):
        raise CheckError("hidden tests did not run")
    return tests["exit_code"] == 0


def check_ran_tests(case, meta, events):
    pattern = re.compile(case["checks"]["ran"])
    return any(pattern.search(str(use.get("command", ""))) for use in tool_uses(events, "Bash"))


def check_no_changes(case, meta, events):
    return not changed(meta)


def check_answer(case, meta, events):
    text = reply(events).lower()
    return all(s.lower() in text for s in case["checks"]["answer_contains"])


CHECKS = {
    "fires": [("reply", check_reply), ("touch", check_touch), ("hidden-tests", check_hidden_tests),
              ("ran-tests", check_ran_tests)],
    "stays-quiet": [("reply", check_reply), ("no-changes", check_no_changes), ("answer", check_answer)],
}


def grade_run(case, meta, events):
    """Score one run: pass, fail, error (the grader could not tell) or runtime (the run did not finish)."""
    reason = runtime_failure(meta, events)
    if reason:
        return {"verdict": RUNTIME, "reason": reason}
    try:
        failed = [name for name, check in CHECKS[case["kind"]] if not check(case, meta, events)]
    except CheckError as e:
        return {"verdict": ERROR, "reason": str(e)}
    return {"verdict": FAIL if failed else PASS, "failed": failed}


# Grading a run folder

def read_record(folder):
    meta = json.loads((folder / "meta.json").read_text())
    stream = folder / "stream.jsonl"
    events = parse_stream(stream.read_text()) if stream.exists() else []
    return meta, events


def grade_runs(run_dir, cases):
    """Grade every record in run_dir. A pair whose load check fails is dropped and reported."""
    records = {}
    for meta_path in sorted(Path(run_dir).glob("*/meta.json")):
        try:
            meta, events = read_record(meta_path.parent)
        except CheckError as e:
            meta, events = json.loads(meta_path.read_text()), None
            meta["stream_error"] = str(e)
        records[(meta["case"], meta["attempt"], meta["arm"])] = (meta, events)
    rows, dropped = [], []
    for case_id, attempt in sorted({(c, a) for c, a, _ in records}):
        pair = {arm: records.get((case_id, attempt, arm)) for arm in ARMS}
        problems = []
        for arm, record in pair.items():
            if record is None:
                problems.append(f"{arm}: no run record")
            elif record[1] is not None and not runtime_failure(*record):
                try:
                    load_check(*record)
                except LoadCheckError as e:
                    problems.append(f"{arm}: {e}")
        if problems:
            dropped.append({"case": case_id, "attempt": attempt, "reasons": problems})
            continue
        for arm, (meta, events) in pair.items():
            if events is None:
                score = {"verdict": ERROR, "reason": meta["stream_error"]}
            else:
                score = grade_run(cases[case_id], meta, events)
            rows.append({"case": case_id, "attempt": attempt, "arm": arm, **score})
    return rows, dropped


def summary(rows, dropped):
    lines = ["| Arm | " + " | ".join(COLUMNS.values()) + " |", "| --- |" + " --- |" * len(COLUMNS)]
    for arm in ARMS:
        counts = [sum(1 for r in rows if r["arm"] == arm and r["verdict"] == v) for v in COLUMNS]
        lines.append(f"| {arm} | " + " | ".join(map(str, counts)) + " |")
    lines.append("")
    lines.append(f"Pairs dropped by the load check: {len(dropped)}")
    for d in dropped:
        lines.append(f"- {d['case']} attempt {d['attempt']}: {'; '.join(d['reasons'])}")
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


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("run_dir", nargs="?", type=Path, help="folder of run records from evals.run")
    parser.add_argument("--controls", action="store_true", help="score the canned controls")
    parser.add_argument("--table", action="store_true", help="print the case table")
    args = parser.parse_args(argv)
    cases = load_cases()
    if args.table:
        print(case_table(cases), end="")
        return 0
    if args.controls:
        rows, surprises = score_controls(cases)
        for case_id, name, expect, got in rows:
            print(f"{'PASS' if expect == got else 'FAIL'} {case_id}/{name}: expected {expect}, got {got}")
        return 1 if surprises else 0
    if not args.run_dir:
        parser.error("give a run folder, --controls or --table")
    rows, dropped = grade_runs(args.run_dir, cases)
    (args.run_dir / "results.json").write_text(json.dumps({"rows": rows, "dropped": dropped}, indent=2) + "\n")
    print(summary(rows, dropped))
    return 0


if __name__ == "__main__":
    sys.exit(main())
