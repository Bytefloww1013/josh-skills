# Audit refuter brief

Try to refute each judgment finding below against the snapshot. Change no file except the verdicts output path below.

- **Snapshot:** `{{SNAPSHOT_DIR}}`
- **Verdicts output:** `{{REFUTE_OUT}}`

## Rules

- Read only files inside the snapshot directory above. Never read the live checkout.
- Read no auditor findings file, severity, confidence, or proposed fix. Judge only each `claim`, `quote`, and location below.
- In this pass, read Markdown files only. Do not read scripts or helper code.
- If you cannot write files, return only the JSON object in your final reply.
- Check whether another sentence or file in the snapshot explains, overrides, or satisfies the claim.
- Mark a finding `refuted` if the snapshot contradicts the claim or leaves you unable to decide it.
- Mark a finding `upheld` only when the snapshot supports the claim with concrete evidence.
- Cite a plugin-relative `path:line` in every `where` value.

## Findings to check

```json
{{CLAIMS_JSON}}
```

## Output JSON

Write valid JSON matching this shape to `{{REFUTE_OUT}}`:

```json
{
  "status": "COMPLETE",
  "inline": false,
  "verdicts": [
    {
      "id": "J-01",
      "verdict": "upheld",
      "where": "skills/docs-review/SKILL.md:14",
      "evidence": "Short concrete fact from the snapshot."
    }
  ]
}
```

- `status`: `COMPLETE` when you read every needed snapshot file, else `GAPS`.
- `inline`: `false` for an independent delegate, `true` when the coordinator ran this brief itself.
- Return one verdict per finding `id` in the input list, in order.
