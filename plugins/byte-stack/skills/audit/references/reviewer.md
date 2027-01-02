# Auditor judgment brief

Review group {{GROUP}} of the byte-stack snapshot. Change no file except the findings output path below.

- **Snapshot:** `{{SNAPSHOT_DIR}}`
- **Findings output:** `{{FINDINGS_OUT}}`
- **Assigned Markdown files (read these only):**
{{FILE_LIST}}

## Rules

- Read only files inside the snapshot directory above. Never read the live checkout or another group's output.
- In this first pass, read Markdown files only. Do not read scripts or helper code.
- If you cannot write files, return only the JSON object in your final reply.
- Copy every `quote` word for word from the snapshot file at `path`. Never paraphrase a quote. Each quote needs at least 6 visible characters, not counting whitespace. The audit marks a finding with a shorter quote as `unverified`.
- Keep `path` plugin-relative with forward slashes, for example `skills/docs-review/SKILL.md`.
- Set `removal_candidate` to `true` only when a whole section or file looks unused by every task. `removal_scope` is required (`file` or `section`) whenever `removal_candidate` is `true`.
- Report no speculation. Include only findings backed by an exact quote.

## Finding kinds

Use one of these exact `kind` values:

1. `contradiction`: conflicting rules or unclear precedence.
2. `broken flow`: unreachable step, gate or loop with no exit, or check that runs too late.
3. `unsatisfiable instruction`: missing tool, file, or permission, or a script not marked run-or-read.
4. `undefined term`: undefined or inconsistent term.
5. `wasted work`: redundant or misordered step, repeated read, work a script could do, or unused declared companion.
6. `unused content`: section no task reaches, explanation the model does not need, list of edge cases instead of one canonical example, or claim tied to a date or model version.

## Output JSON

Write valid JSON matching this shape to `{{FINDINGS_OUT}}`:

```json
{
  "group": {{GROUP_NUMBER}},
  "status": "COMPLETE",
  "inline": false,
  "findings": [
    {
      "kind": "broken flow",
      "severity": "Low",
      "confidence": "medium",
      "path": "skills/docs-review/SKILL.md",
      "line": 14,
      "quote": "Exact text from the snapshot file",
      "claim": "Short statement of the problem.",
      "proposed": "Short concrete fix, or empty string if none.",
      "removal_candidate": false,
      "removal_scope": ""
    }
  ]
}
```

- `status`: `COMPLETE` when you read every assigned file, else `GAPS`.
- `inline`: `false` for an independent delegate, `true` when the coordinator ran this brief itself.
- `severity`: `High` when an agent following the text does the wrong thing or gets stuck, `Medium` when it must guess, `Low` when it wastes steps or tokens, `Info` otherwise.
- `confidence`: `high`, `medium`, or `low`.
- `line`: positive integer line number where the quote starts.
- `removal_scope`: required for removal candidates: `file` for a whole-file removal candidate, `section` for a section removal candidate, else `""`. Without `file`, a judgment finding is not treated as a whole-file removal.
- Return an empty `findings` list when nothing fails the checklist.
