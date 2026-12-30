---
name: leaving-pr-comments
description: "Use whenever leaving comments on GitHub."
disable-model-invocation: false
---

# Leaving PR Comments

Prefix every agent-authored comment left on the user's behalf with this GitHub
note callout:

```md
> [!NOTE]
> 🤖 **<model> responding on behalf of <user>**

Actual comment starts here.
```

Use the human-readable name of the model that wrote the comment, as reported by
the harness, runtime info, or model catalog, and the user's name or GitHub
login. Treat models reported by the harness as public by default; do not omit or
replace a known model name because it is newer than your training cutoff or
unfamiliar.

Use the harness name alone only when the harness does not expose a model name.
Do not guess or substitute another model's name.

Before posting, check the entire comment, including quoted text and
attachments, for secrets and private details.

Keep the attribution inside the note and the actual reply outside it. The
context line must start with the robot emoji. Do not add a horizontal rule,
Setext underline, heading, signature footer, or a second attribution.

Apply this format to top-level PR comments, inline review comments, replies to
bots or reviewers, and written explanations used before resolving or
dismissing feedback. Do not add it to PR descriptions, commit messages, or text
the user explicitly asked to post verbatim without attribution.

Write the comment itself in a direct style:

- Lead with the conclusion.
- Cite the relevant code, behavior, check, or reproduction.
- Keep it concise and avoid filler, canned thanks, or status narration.
- Distinguish verified facts from judgment.

Locate the installed `bmode` skill directory (sibling `../bmode` in a full
plugin install). If `bmode` is unavailable in a selective install, report that
`bmode` is required to check the claims, give the user the drafted comment, and
stop without posting.

Save the final comment to `<file>` with `<file>.claims` per bmode's
`references/claims.md`. A model name with a version, such as `Example Model 2.1`, holds a
version token: cover it with a `PROPOSED <token>` line, using the token the
checker reports (`2.1`). Use `--body-file <file>` for `gh pr comment`. Before
any `gh api` post (including inline review comments) or when the hook is
absent, run `sh "<bmode directory>/bin/launch.sh" byte-stack check-claims <file>` by hand. Post only if it passes.

Preview the final Markdown before posting so quoting and blank lines render as
shown. After posting, verify that GitHub returned the comment or review URL.
Resolve a review thread only after its response was posted successfully.
