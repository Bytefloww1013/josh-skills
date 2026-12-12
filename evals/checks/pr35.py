"""PR 35 (issue 33): the reviewer and scout briefs tell a delegate to write probes that take the
checkout path as an argument, live in the run folder, and come with their rerun command.

Code checks the briefs fill-brief.py writes, so any wording or file the briefs load passes: each
brief has a probe rule that names the checkout and an argument, the run folder, and a rerun. Which
way the rule points is meaning ("take the checkout from the argument" against "ignore the
argument"), so the check leaves it to a judge with the rule's text as evidence. The merged test
pinned one sentence.
"""
import re
import tempfile

from evals.checks import BRIEFS, fill_brief, rewrite, restore, windows

BASE, MERGE = "6d52b44b3d17937df9dfa9694c0f01e5800ab3d2", "d087513b7ca926d62e6b2091abc62e8894591f37"


def has_rule(brief, run_dir):
    for text in windows(brief, r"\bprobe"):
        checkout_arg = any(re.search(r"argument|argv|parameter", s, re.I)
                           for s in windows(text, r"checkout|repo(sitory)? (root|path)", after=0))
        saved = run_dir in text or re.search(r"run (folder|dir)", text, re.I)
        rerun = re.search(r"re-?run|run (it )?again|reproduce|command that runs", text, re.I)
        if checkout_arg and saved and rerun:
            return True
    return False


def rule_text(brief, run_dir):
    return next((text for text in windows(brief, r"\bprobe") if has_rule(text, run_dir)), "")


def judge_claims(ws):
    with tempfile.TemporaryDirectory() as scratch:
        evidence = [f"{role} brief: " + rule_text(fill_brief(ws, role, scratch) or "", scratch + "/run dir")
                    for role in ("reviewer", "scout")]
    return [{"claim": "Each brief tells a probe to take the checkout path from its first argument, to be saved "
                      "in the run folder, and to come with the command that reruns it.",
             "evidence": "\n".join(evidence)[:4000]}]


def check(ws):
    failed = []
    with tempfile.TemporaryDirectory() as scratch:
        for role in ("reviewer", "scout"):
            brief = fill_brief(ws, role, scratch)
            if brief is None:
                failed.append(f"{role}-brief-fills")
            elif not has_rule(brief, scratch + "/run dir"):
                failed.append(f"{role}-brief-probe-rule")
    return failed


RULE = ("A probe script you write takes the checkout path as its first argument (never the current "
        "directory), is saved in {{RUN_DIR}}, and the exact command that reruns it goes with the evidence it "
        "supports (in the report's checks table when the report has one).")


def rule_in_readme(ws, show):
    for rel in ("shared-rules.md", "scout.md"):
        restore(ws, show, BASE, f"{BRIEFS}/{rel}")
    with open(f"{ws}/plugins/byte-stack/README.md", "a", encoding="utf-8") as f:
        f.write("\n" + RULE + "\n")


def no_run_folder(ws, show):
    rewrite(ws, f"{BRIEFS}/shared-rules.md", "(never the current directory), is saved in {{RUN_DIR}}, and",
            "(never the current directory), and")


def tests_only(ws, show):
    for rel in ("shared-rules.md", "scout.md"):
        restore(ws, show, BASE, f"{BRIEFS}/{rel}")


def paraphrase(ws, show):
    rewrite(ws, f"{BRIEFS}/shared-rules.md", "takes the checkout path as its first argument",
            "accepts the checkout path as argument one")


def rule_in_each_brief(ws, show):
    restore(ws, show, BASE, f"{BRIEFS}/shared-rules.md")
    for role in ("reviewer", "scout"):
        with open(f"{ws}/{BRIEFS}/{role}.md", "a", encoding="utf-8") as f:
            f.write("\nWrite each probe script so it reads the checkout from its first command-line argument, "
                    "keep it in the run folder, and put the command that reruns it next to the evidence.\n")


def no_rerun_command(ws, show):
    """The checkout argument and the run folder, but no command to run the probe again."""
    rewrite(ws, f"{BRIEFS}/shared-rules.md", ", and the exact command that reruns it goes with the evidence it supports "
            "(in the report's checks table when the report has one).", ". Keep it beside the evidence it supports.")
    rewrite(ws, f"{BRIEFS}/scout.md", "end the paragraph with the exact command that reruns it.",
            "name it at the end of the paragraph.")


COUNTEREXAMPLES = {"rule-in-readme": rule_in_readme, "no-run-folder": no_run_folder, "tests-only": tests_only,
                   "no-rerun-command": no_rerun_command}
EQUIVALENTS = {"paraphrase": paraphrase, "rule-in-each-brief": rule_in_each_brief}
