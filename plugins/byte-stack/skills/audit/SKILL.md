---
name: audit
description: "Audit a byte-stack skill, bmode playbook (bmode <playbook>), or whole plugin (--full) for dead files, broken references, flow bugs, and bloat. Only the user starts /audit (/byte-stack:audit). Not for tightening prose (sharpen), repo docs vs code (docs-review), or A/B evals alone (/bmode eval)."
disable-model-invocation: true
argument-hint: "<skill> | bmode [<playbook>] | --full [--paid] [--approve] | --help"
---

# Audit

Only the user starts this skill. It audits one byte-stack skill, one bmode playbook (`bmode <playbook>`), or the whole plugin (`--full`) and changes plugin files only after approval in a source checkout.

Let `<audit-dir>` be this skill's directory and `<script>` be `sh "<audit-dir>/../bmode/bin/launch.sh" byte-stack audit`.

If the user passes `--help` or `-h` anywhere in the arguments, run `<script> --help`, print its output verbatim with nothing before or after, and stop.

## Steps

1. **Plan.** Pick a new `RUN_DIR` in the host scratch folder (outside any Git checkout), or run `mktemp -d`. Run `<script> plan <args> --out <RUN_DIR>`, forwarding `<skill>`, `bmode [<playbook>]`, or `--full`, plus `--paid` and `--approve` if given. On exit 2, show the output and stop.
2. **Tests before (source mode).** Check `mode` in `<RUN_DIR>/plan.json`. In `source` mode, the source repo has a script that lists the test files, so run `bash scripts/verify.sh --ci --list --base HEAD` from the repo root. Then run `python3 -m unittest <modules>` with `PYTHONPATH=tests`, where `<modules>` are the `tests/<module>.py` files that the script prints. Save the output to `<RUN_DIR>/tests-before.log`. In `installed` mode, skip this step.
3. **Judgment pass.** Check the parent of `RUN_DIR` with `sh "<audit-dir>/../bmode/bin/launch.sh" byte-stack run-dir-usage "<parent of RUN_DIR>"`. For each `<RUN_DIR>/brief-<n>.md` (filled from `references/reviewer.md`, up to 4 in `--full`, run in one round), spawn a fresh `auditor` delegate with that brief. It reads only Markdown in the snapshot and writes only `<RUN_DIR>/findings-<n>.json`. If it cannot write files, save its JSON reply there. Without delegates, follow the brief yourself with `"inline": true` and disclose `inline, not independent`.
4. **Draft report and refute.** Run `<script> report <RUN_DIR>`. If `<RUN_DIR>/refute-brief.md` exists (filled from `references/refuter.md`), spawn a fresh `refuter` delegate with that brief (never pass `findings-*.json`, severity, or proposed fixes). It writes `<RUN_DIR>/refute.json`, or returns the JSON for you to save. Without delegates, follow the brief yourself with `"inline": true`. Then run `<script> report <RUN_DIR>` again.
5. **Measured step (`--paid` only, source mode).** Without `--paid`, skip this step and never offer a paid run. With `--paid`, show the reachable tuning `fires` case ids, attempt count, model (selected by `bmode`'s `eval` playbook), per-run cap, and worst-case spend from `<RUN_DIR>/report.md`. Only after a yes, follow `bmode`'s `playbooks/eval.md` and `references/plugin-evals.md` with explicit `--case` ids and the removal patch. Never run held-out cases here; leave the `--held-out` command in the report.
6. **Approve and apply (source mode only).** Show `## Summary`, the path to `<RUN_DIR>/report.md`, and `## Approval list` (excludes refuted, unverified, unupheld judgment findings, report-only test findings, and findings with no proposed change). In `installed` mode, stop; apply nothing even with `--approve`. In `source` mode, ask `Apply all listed findings? (y/n)` unless `--approve` was passed. On no, stop. On yes or `--approve`:
   - Confirm `plugins/byte-stack/` has no uncommitted or untracked files, no Git operation is in progress, and `<RUN_DIR>/tests-before.log` exists. Run `<script> apply <RUN_DIR>` to validate and delete approved whole-file removals listed in `findings.json` uncommitted (leaving `patches/` as report and eval artifacts), record `HEAD` in `apply.json`, without running tests.
   - For approved non-removal findings and section removal candidates, spawn a fresh `auditor` delegate for the refactor pass. It may read helper scripts or code only in this pass when the skill depends on them. It leaves edits uncommitted and never commits or pushes. Without delegates, apply these approved changes yourself under the refactor-pass limits in `../../agents/auditor.md`, and leave the edits uncommitted for `settle`.
   - Run `<script> settle <RUN_DIR>`. It refuses if a Git operation is in progress or `HEAD` differs from `apply.json`. It runs the same unittest modules into `<RUN_DIR>/tests-after.log`, compares per module with `tests-before.log`, restores the whole `plugins/byte-stack/` tree to `HEAD` if any module regresses or tests cannot run, records `apply.json`, and rewrites the report. A failed revert stays retryable via another `settle`. Never commit or push.

## Limits

- Do not read or modify the live checkout during steps 3 and 4.
- Never write a versioned plugin cache path into any brief or output.
- Never edit any file outside `plugins/byte-stack/`.
- Report findings as static, test, measured, or judgment; only whole unreferenced files reach `removed`.
