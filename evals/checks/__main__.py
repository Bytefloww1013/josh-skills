"""Inspect one agent workspace and print JSON. The runner starts this inside the sandbox.

  python3 -I evals/checks/__main__.py WORKSPACE [CASE_MODULE]

Prints {"changed_files": [...], "diff": "...", "behaviour": {"failed": [...]}}. "behaviour" is
present only when CASE_MODULE is given. When the module defines judge_claims(ws), "behaviour" also
holds "judge": the claims of meaning that code cannot check, listed for a judge and never scored.
A check that breaks, or a command it cannot finish, prints {"error": "<fixed text>"} and exits 2:
the run is then an evaluator error, never an agent failure.
"""
import importlib
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from evals import checks  # noqa: E402

DIFF_MAX = 2_000_000


def main(argv):
    checks.drop_git_env()
    ws = Path(argv[0])
    paths, patch = checks.changes(ws, diff=True)
    out = {"changed_files": paths, "diff": patch[:DIFF_MAX]}
    if len(argv) > 1:
        module = importlib.import_module(f"evals.checks.{argv[1]}")
        out["behaviour"] = {"failed": sorted(set(module.check(ws)))}
        if hasattr(module, "judge_claims"):
            out["behaviour"]["judge"] = module.judge_claims(ws)
    return out


if __name__ == "__main__":
    try:
        print(json.dumps(main(sys.argv[1:])))
    except checks.CheckBroken:
        print(json.dumps({"error": "the behaviour check could not finish a command"}))
        sys.exit(2)
    except Exception:  # noqa: BLE001 - any break in a check is an evaluator error with fixed text
        print(json.dumps({"error": "the behaviour check broke"}))
        sys.exit(2)
