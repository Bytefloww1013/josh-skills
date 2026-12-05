# Claims

Use when: Writing an issue, PR or comment body that will be posted with `gh`, or checking one before it is posted.

Every fact a post states that a reader could act on (a version, an advisory, a PR or issue number, a commit, a file place, a link) needs a claim that proves it at post time. The claims gate hook (`hooks/claims-guard.py`, Claude Code) enforces this for `gh issue create`, `gh issue comment`, `gh pr create`, `gh pr comment`, `gh pr edit` and `gh pr review`. Other hosts run the same checker by hand.

## The claims file

Write the body to a file and the claims beside it as `<body file>.claims`, one claim per line:

| Line | Passes when |
| --- | --- |
| `CLAIM <text> \|\| CHECK <command>` | the command exits 0, run from the checkout's top level |
| `QUOTE <path>:<line> \|\| TEXT <exact text>` | the text is in that repo file word for word (spaces and line breaks aside), starting on that line |
| `JUDGEMENT <text>` | a claims refuter upheld it for this exact body and claim (see below) |
| `PROPOSED <token>` | always: it marks a target, such as the version an upgrade moves to, not a fact |
| `NO CLAIMS` | alone in the file, when the title and body hold no checkable token |

A CHECK is one read-only command with arguments. It runs without a shell, with stdin closed and a 30-second timeout (`CLAIMS_CHECK_TIMEOUT`), inside a 240-second budget for the whole file. A pipe, `&&`, `;`, a redirection or a `$(...)` is refused. Pick a command whose exit code is the proof: `rg -q`, `git grep -q`, `git merge-base --is-ancestor`, `cargo tree -i <crate>@<version>` or `curl -fsS`, not a command that prints the value and exits 0 either way. A network CHECK adds seconds and fails offline; the refusal names the claim and the command.

Coverage: every URL, `#N` or `owner/repo#N`, RUSTSEC, CVE or GHSA id, version-like token, commit SHA (7 to 40 hex characters with a digit and a letter) and `path:line` in the title or body must appear as the same whole token on a claim line: `1.0.210` on a claim line does not cover `1.0.21` in the body. Dates, `host:port` and plain numbers are not tokens. Prose facts with none of these tokens go in as `JUDGEMENT` lines.

## Worked examples

For a body that says "The parser crate pins serde 1.0.210 and needs Rust 1.80. PR #12 (abc1234) moved the setup to src/db.rs:4. Upgrade serde to 1.0.215; see https://docs.rs/serde/1.0.210.":

```text
CLAIM serde 1.0.210 is the pinned version || CHECK rg -q -F 'serde = "1.0.210"' Cargo.toml
CLAIM MSRV is Rust 1.80 || CHECK rg -q -F 'rust-version = "1.80"' Cargo.toml
CLAIM PR #12 landed as abc1234 on main || CHECK git merge-base --is-ancestor abc1234 origin/main
QUOTE src/db.rs:4 || TEXT let pool = Pool::new();
PROPOSED 1.0.215
CLAIM the docs page https://docs.rs/serde/1.0.210 exists || CHECK curl -fsSIo /dev/null https://docs.rs/serde/1.0.210
```

Each covered token of the body (`1.0.210`, `1.80`, `#12`, `abc1234`, `src/db.rs:4`, `1.0.215`, the URL) appears on a line, and each line passes.

## Run the checker

From the checkout the post is about, resolve `scripts/check_claims.py` with `assets.py`, then:

```sh
python3 "<check_claims.py>" --title "<title>" <body file>
python3 "<check_claims.py>" --json --title "<title>" <body file>
```

It prints one line per failing claim or uncovered token, then PASS or FAIL (exit 0 or 1). The hook runs the same check again at post time and never trusts a saved pass.

## Judgement claims

A claim no command can prove ("the change is backwards compatible") is a `JUDGEMENT` line and needs an independent refuter:

1. Run `check_claims.py --judgements <body file>`. It prints each judgement with its `index` and `digest`.
2. Fill `references/briefs/claims-refuter.md` with `fill-brief.py claims-refuter`, giving `BODY` (the body file's absolute path) and `CLAIMS` (that JSON). Send it to a fresh delegate that has not seen the draft's reasoning.
3. Save its report beside the body as `<body file>.refuter.md` and run `check-report.py claims-refuter` on it. A missing or `refuted` verdict fails; fix or drop the claim and repeat.

Each verdict carries its claim's digest, a hash of the body and the claim text. Any edit to either one makes the verdict stale, and the claim fails until a new refuter upholds it.

## Inline bodies

An inline `--body` (or a heredoc in `--body "$(cat <<'EOF' ...)"`, or `--body-file -` fed by a heredoc) is allowed only when its title and body hold no URL, advisory id, version, commit SHA or `path:line`; a bare `#N` is allowed, so short replies stay cheap. Otherwise move the text to a body file with claims. A body the hook cannot read, such as `"$BODY"` or another command's output, is refused the same way. `--body "$(cat <file>)"` counts as a body file.

## Limits

- The hook sees only `gh` run directly in the Bash command (also after `cd`, an env prefix or inside `sh -c`). `gh` run from a script, `gh api` and other hosts' tools are not covered.
- Coverage is a heuristic aimed at the token kinds above; a wrong prose fact passes unless it is a `JUDGEMENT` the refuter tests.
- The hook trusts the refuter report on disk. Keep the refuter a separate delegate.
- `CLAIMS_GUARD=0` turns the hook off for a session.
