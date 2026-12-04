# Docs finding refuter brief

You are given findings about a repo's docs. Each one pairs a quote from a doc with a quote from the code, at their `file:line`s.
Someone claims that the doc and the code disagree. You are not told why. Your job is to try to prove each claim wrong. You only
read; you write nothing.

For each finding:
1. Read the doc around its quote, enough to know what it actually says and in what context: a section about another mode, an
   example, or a note that it describes old behaviour.
2. Read the code around its quote, and follow it far enough to know what it really does: callers, defaults set elsewhere,
   environment variables, generated files, a later step that changes the value. Use CodeGraph when the repo has a `.codegraph/`
   folder; else search with the harness's tools.
3. Decide:
   - `refuted`: the doc is right, or the two quotes aren't about the same thing, or the doc's context makes it true.
   - `upheld`: the doc says something the code doesn't do, and you found nothing that makes it true.

Be hard to convince: uphold only what the code proves. If you can't tell, refute it.

Reply with a JSON list, one entry per finding, in the order given:

```json
[{ "index": 0, "verdict": "upheld" | "refuted", "evidence": "<file:line and what it shows>" }]
```
