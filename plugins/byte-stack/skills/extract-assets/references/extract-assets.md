# Synthesizing `.byte-stack/` asset candidates

Use the deterministic output of `byte-stack extract-assets inventory` to propose high-value, repository-specific `.byte-stack/` assets without duplicating existing catalogs or steering files.

## Category-to-asset mapping

| Category | Target `kind` | What belongs here |
| --- | --- | --- |
| `workflow` | `playbooks/` or `workflows/` | Multi-step repo procedures discovered in CI pipelines, Makefiles, package scripts, or release/check scripts. Use `playbooks/` for top-level routed tasks (`use_when` required) and `workflows/` for reusable sub-procedures. |
| `convention` | `references/` | Code style, naming, formatting, linter, typechecker, and architecture conventions distilled from configs, ADRs, and directives. |
| `rule` | `references/` (or `playbooks/`/`workflows/` when procedural) | Git, branching, commit, hook, review, and repository process rules not already enforced silently by steering files. |
| `knowledge` | `references/` or `scripts/` | Reusable subsystem notes, checklists, or small self-contained helper scripts (`executable: true` when directly runnable). |

## Candidate envelope rules

Build a JSON document matching `references/extract-candidates.schema.json` (`byte-stack extract-assets schema`):

- Top level: `{"schema_version": 1, "candidates": [...]}`.
- Every candidate has `id` equal to `"<kind>/<key>"`, `category`, `kind`, `key`, at least one `provenance` entry, and an optional `rationale`.
- `playbooks` and `workflows` carry `payload` (the `byte-stack capture-playbook` fields minus `schema_version`, `kind`, and `key`: `title`, `steps`, `verification`, optional `prerequisites`/`guardrails`, and required `use_when` for `playbooks`). Keys must be lowercase kebab-case ending in `.md`.
- `references` carry LF Markdown `content` (max 64 KiB) with a lowercase kebab-case `.md` key.
- `scripts` carry LF `content` (max 64 KiB) with a lowercase key (optional extension) and optional `executable: true`.
- Keep secrets and local home-directory paths out of every field. A path that looks like a home directory passes only inside a plain `http://` or `https://` URL. For example, `/home/<user>/notes.md` fails and `https://example.test/home/docs/` passes.

## Provenance requirements

Every candidate must cite at least one tracked, non-excluded regular file in `provenance`:

- `path`: repo-relative POSIX path from the inventory.
- `command` (optional): for structured files (`package.json`, JSON, TOML/INI/CFG, Makefile/Justfile, YAML workflows/hooks), must equal an extracted `command` signal as printed by `inventory` (whitespace-normalized; supports `\` continuations and Make recipe prefix stripping). For other files (prose, shell, source), must appear verbatim on one line (supporting `\` continuations), bounded by start/end of line, whitespace, or quotes/backticks on both sides. In Markdown only a command inside a shell fence continues: a comment line does not, a doubled backslash does not, and a command never joins the closing fence.
- `key` (optional): for structured files, must equal an extracted `key` signal as printed by `inventory` (e.g. `scripts.<name>`, `tool.ruff.line-length`, `hooks.PreToolUse`). Not supported on prose, shell, or source files (cite `path` and `line` instead).
- `line` (optional): 1-based line number within the cited file; when combined with `command` or `key`, it must equal that extracted signal's line (or the matching line in non-structured files).

## Deduplication rules

`byte-stack extract-assets write` computes a verdict for every candidate and never skips silently:

| Verdict | Meaning | Flag needed alongside `--approve <id>` |
| --- | --- | --- |
| `new` | No collision with `.byte-stack/`, bundled `bmode`, or steering files | None |
| `exists-identical` | Existing `.byte-stack/<kind>/<key>` matches byte-for-byte | None (no-op, mtime preserved) |
| `exists-differs` | Existing `.byte-stack/<kind>/<key>` differs (including CRLF vs LF bytes on `references/` and `scripts/`) | `--update <id>` for unmodified managed playbooks/workflows; `--force <id>` for manual/modified files and all `references/`/`scripts/` |
| `overrides-bundled` | Same `kind`/`key` as a bundled `byte-stack` asset | `--override-bundled <id>` |
| `restates-steering` | All provenance cites steering files (`.claude/settings.json` is classified as hooks, not steering), or >= 80% of lines appear verbatim (whole-line match) in steering files | `--allow-duplicate <id>` |
| `duplicates-catalog` | Same normalized trigger or title, or byte-identical same-kind content, as another bundled, repo, or earlier accepted batch entry | `--allow-duplicate <id>` |

Flags are single-purpose: `--force <id>` authorizes replacing a differing file only and never bypasses `restates-steering`, `duplicates-catalog`, or `overrides-bundled`. When a candidate both differs from an existing file and triggers a dedupe block, preview reports both conflicts and the diff, and writing requires both flags.

Soft `similar_to` warnings (capped at 3) compare playbooks/workflows against playbook/workflow titles and triggers, references against reference titles, and non-script candidates against steering files (including bullet-normalized line overlap). Scripts emit no `similar_to` noise.

A file record with `"signals_withheld": N` had N signals left out because they hold a secret, a home path or the repository root; cite such a line with `path` plus `line`, without its text.

A repo catalog entry in the inventory with `"truncated": true` was listed from the first 4 KiB of its file only. Run `byte-stack assets resolve <kind> <key>` before you rely on a truncated entry.

Both commands read the same catalog as `byte-stack assets`. A file that it can't use, such as one with invalid UTF-8 or conflicting triggers, is never a duplicate. `inventory` reports the file in `diagnostics`. `write` reads whole Markdown files. It names each broken file in `skipped_catalog_entries` (JSON) or prints a warning line with the reason (text). Writing to the path of a broken file is still a conflict.

When `write` skips a tracked steering file (because it is a symlink, is not a regular file, is missing from the worktree, or cannot be read), `write` reports each skipped repo-relative path in `skipped_steering_files` (JSON) and in a sanitized warning line (text) without failing the write.

## `write` input, output, and exit codes

`SKILL.md` Steps 5 and 6 give the preview, approval, and write order. Pass the envelope to `write --stdin` in a quoted heredoc, so that the shell does not expand it:

```sh
sh "<extract-assets directory>/bin/launch.sh" byte-stack extract-assets write --stdin --dry-run --json <<'EOF'
{ ... }
EOF
```

- `--json` prints one result for each candidate. After a write, the result also holds the validation and discovery fields that `SKILL.md` Step 6 lists.
- All output is sanitized. It redacts secrets, home paths, and the repository root.
- Creates are no-clobber, and each file write is atomic. Concurrent `byte-stack` writes to the same file report a conflict. An edit that another program makes during the write can be lost.
- An unexpected I/O error during a run can leave earlier files written.

| Exit code | Meaning |
| --- | --- |
| `0` | Every requested ID was written or was already identical, or the preview found no conflict. |
| `1` | A candidate is invalid, an ID is unknown, `--approve` is missing without `--dry-run`, or targets collide. Nothing was written. |
| `2` | A Git, path, symlink, or `bmode` check failed, or a check after the write failed. A failure before the first write leaves nothing written. |
| `3` | At least one ID has a conflict. `write` skipped the conflicting IDs and shows their diffs. |
