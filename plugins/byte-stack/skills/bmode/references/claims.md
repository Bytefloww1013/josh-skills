# Claims

Use when: Writing an issue, PR or comment body that will be posted with `gh`, or checking one before it is posted.

Every fact a post states that a reader could act on (a version, an advisory, a PR or issue number, a commit, a file place, a link) needs a claim that proves it at post time. The claims gate in the `byte-stack-hook` program enforces this on Claude Code and Antigravity. It covers `gh issue create`, `gh issue comment`, `gh issue edit`, `gh pr create`, `gh pr comment`, `gh pr edit`, `gh pr review`, and the `gh api` calls that write the same text. On other hosts, run the same checker by hand.

## The claims file

Write the body to a file and the claims beside it as `<body file>.claims`, one claim per line:

| Line | Passes when |
| --- | --- |
| `CLAIM <text> \|\| CHECK <command>` | the command exits 0, run from the checkout's top level |
| `QUOTE <path>:<line> \|\| TEXT <exact text>` | the text is in that repo file word for word (spaces and line breaks aside), starting on that line |
| `JUDGEMENT <text>` | a claims refuter upheld it for this exact body and claim (see below) |
| `PROPOSED <token>` | always, when the line is exactly one covered token and nothing else: it marks a target, such as the version an upgrade moves to, or a label, such as the model version in an agent attribution line, not a fact |
| `NO CLAIMS` | alone in the file, when the title and body hold no checkable token (an empty file fails) |

A CHECK is one of the read-only forms below and nothing else. The checker matches every CHECK in the file to a form before any runs; one that isn't an allowed form fails the file and nothing runs. Use a `QUOTE`, or a `JUDGEMENT` line with the claims refuter, for a fact no form can prove. A CHECK runs without a shell, from the checkout's top level, with stdin closed, a minimal environment (`PATH` set to the system folders, `HOME`, `LANG`, no system git config, pagers off, and `GH_TOKEN`, `GITHUB_TOKEN`, `GH_HOST`, `GH_CONFIG_DIR` and `XDG_CONFIG_HOME` for `gh` only), a 30-second timeout (`CLAIMS_CHECK_TIMEOUT`) and a 240-second budget for the whole file. Pick a form whose exit code is the proof. A network CHECK adds seconds and fails offline; the refusal names the claims line and the form.

| Form | Flags it accepts | Plain arguments |
| --- | --- | --- |
| `git grep` | `-q -F -E -P -i -w -n -l -c -I` (bundled as `-qF` too), their long names, `--untracked`, `--cached`, `-e <pattern>` | pattern, then paths after `--` |
| `git merge-base` | `--is-ancestor` | two revisions |
| `git cat-file` | `-e -t -s` | one object, such as `HEAD:Cargo.toml` |
| `git ls-files` | `--error-unmatch` | paths |
| `git rev-parse` | `-q --quiet --verify` | one revision |
| `rg` | `-q -F -i -s -w -x -U -l -c` and their long names, `--hidden`, `-e -g -t -m <value>` | pattern and paths |
| `gh api` | `--paginate`, `-q`/`--jq <filter>`, `-X`/`--method GET` | one relative endpoint, not `graphql` |
| `gh issue view`, `gh pr view` | `-c --comments`, `-R`/`--repo <owner/repo>`, `--json <fields>`, `-q`/`--jq <filter>` | one number |
| `gh release view` | `-R`/`--repo <owner/repo>`, `--json <fields>`, `-q`/`--jq <filter>` | one tag |
| `jq` | `-e -r -c -s` and their long names | a filter, then files |

The executable is found on the system `PATH` (`/usr/bin`, `/bin`, `/usr/local/bin`, `/opt/homebrew/bin`), never a path in the claim. `git` runs as `git --no-pager -c core.fsmonitor=false`, and `rg` as `rg --no-config`. Any other flag, a `--flag=value` the form doesn't list, a pipe, `&&`, `;`, a redirection or a `$(...)` is refused. A failure names the claims line, its kind and the form (`claims line 2: CHECK (git grep) did not pass: exit 1`), never the claim's text, command or output.

Coverage: every URL, `#N` or `owner/repo#N`, RUSTSEC, CVE or GHSA id, version-like token, commit SHA (7 to 40 hex characters with a digit and a letter) and `path:line` (also `.github/CODEOWNERS:9`, and `Makefile:8` when the checkout tracks a file of that name) in the title or body must appear as the same whole token on a claim line: `1.0.210` on a claim line does not cover `1.0.21` in the body. Dates, `host:port` and integers are not tokens. Prose facts with none of these tokens go in as `JUDGEMENT` lines.

A bare two-part decimal such as `0.87` counts as a version, as do `Rust 1.80` and `Python 3.12`. For a measurement, add `%` or its unit. Otherwise, add a claim line that names the version.

The checker recognizes `%`, `s`, `ms`, `us`, `µs` (micro sign), `μs` (Greek mu), `ns`, `KiB`, `MiB`, `GiB`, `KB`, `MB`, `GB`, `x`, and `×` immediately after the decimal or one space later.

A measurement ends at the end of the text, whitespace, a straight or curly quote, a backtick, or one of `,;:)]}!?`. A single period also ends it if the next character is neither a letter, a digit, nor an underscore.

- Percentages, times, and byte counts can take `/s`, `/ms`, `/op`, `/req`, `/sec`, `/call`, or `/iter` before the measurement ends.
- In a range, `-`, `–`, or `..` introduces a second integer or decimal with its own unit. The same ending rules apply to that endpoint.

For example, `12.5%.`, `1.5 ms/op`, and `1.2 s-2 s` are measurements. The versions in `TLS 1.3 x-509` and `Go 1.22 x/crypto` need claims.

A `v` prefix, three or more numeric parts, or a pre-release suffix always marks a version, even with a unit or `%`. Examples include `v1.2%`, `1.2.3 ms`, and `1.2-rc1`.

## Worked examples

For a body that says "The parser crate pins serde 1.0.210 and needs Rust 1.80. PR #12 (abc1234) moved the setup to src/db.rs:4. Upgrade serde to 1.0.215; see https://github.com/serde-rs/serde/releases/tag/v1.0.210.":

```text
CLAIM serde 1.0.210 is the pinned version || CHECK rg -q -F 'serde = "1.0.210"' Cargo.toml
CLAIM MSRV is Rust 1.80 || CHECK rg -q -F 'rust-version = "1.80"' Cargo.toml
CLAIM PR #12 landed as abc1234 on main || CHECK git merge-base --is-ancestor abc1234 origin/main
QUOTE src/db.rs:4 || TEXT let pool = Pool::new();
PROPOSED 1.0.215
CLAIM the release page https://github.com/serde-rs/serde/releases/tag/v1.0.210 exists || CHECK gh release view v1.0.210 -R serde-rs/serde
```

Each covered token of the body (`1.0.210`, `1.80`, `#12`, `abc1234`, `src/db.rs:4`, `1.0.215`, the URL) appears on a line, and each line passes. A URL outside GitHub has no CHECK form: make it a `JUDGEMENT` line for the refuter.

## Run the checker

Run it from the checkout the post is about:

```sh
sh "<bmode directory>/bin/launch.sh" byte-stack check-claims --title "<title>" <body file>
sh "<bmode directory>/bin/launch.sh" byte-stack check-claims --json --title "<title>" <body file>
```

It prints one line per failing claim or uncovered token, then PASS or FAIL (exit 0 or 1). The hook runs the same check again at post time and never trusts a saved pass.

## Judgement claims

A claim no command can prove ("the change is backwards compatible") is a `JUDGEMENT` line and needs an independent refuter:

1. Run `byte-stack check-claims --judgements --title "<title>" <body file>` (leave out `--title` for a comment). It prints each judgement with its `index` and `digest`.
2. Fill `references/briefs/claims-refuter.md` with `byte-stack fill-brief claims-refuter`, giving `TITLE` (the post's title, or `none` for a comment), `BODY` (the body file's absolute path) and `CLAIMS` (that JSON). Send it to a fresh delegate that has not seen the draft's reasoning.
3. Save its report beside the body as `<body file>.refuter.md` and run `byte-stack check-report claims-refuter` on it. A missing or `refuted` verdict fails; fix or drop the claim and repeat.

Each verdict carries its claim's digest, a hash of the title, the body and the claim text. Any edit to one of them makes the verdict stale, and the claim fails until a new refuter upholds it. The claims gate refuses a title the shell computes (`--title "$X"` or `"$(cat file)"`), and checks a title-only `gh pr edit` or `gh issue edit` like an inline body. `byte-stack check-claims`, the claims gate and `byte-stack check-report claims-refuter` read the verdict list with one validator: an entry with a wrong index, a digest that isn't 16 hex characters, a verdict other than `upheld` or `refuted`, no evidence, or a second verdict that disagrees for the same digest fails the whole report.

## Inline bodies

An inline `--body` (or a heredoc in `--body "$(cat <<'EOF' ...)"`, or `--body-file -` fed by a heredoc) is allowed only when its title and body hold no URL, advisory id, version, commit SHA or `path:line`; a bare `#N` is allowed, so short replies stay cheap. Otherwise move the text to a body file with claims. A body the hook cannot read, such as `"$BODY"` or another command's output, is refused the same way; a `$` inside single quotes or a quoted heredoc is literal text. `--body "$(cat <file>)"` counts as a body file. The built-in aliases `gh issue new` and `gh pr new` are gated like `create`, and `gh pr create --dry-run` posts nothing and is left alone.

## Limits

- The hook sees only `gh` run directly in the Bash command (also after `cd`, an env prefix or inside `sh -c`). `gh` run from a script, `gh api` and other hosts' tools are not covered.
- Coverage is a heuristic aimed at the token kinds above; a wrong prose fact passes unless it is a `JUDGEMENT` the refuter tests.
- The hook trusts the refuter report on disk. Keep the refuter a separate delegate.
- If the check itself breaks on a recognized post, the hook refuses that post.
- `CLAIMS_GUARD=0` turns the hook off for a session. The hook ignores the value when the project's own settings set it.
