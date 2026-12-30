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
- Keep secrets, tokens, private keys, and machine-local home paths (`C:\Users\<user>`, or any non-web-URL path with a `home/<user>` or `Users/<user>` segment, including non-ASCII user names and flag prefixes such as `-I/home/<user>/...`) out of every field (`payload`, `content`, `key`, `rationale`, `provenance`). Absolute routes such as `/home/about` and CI runner paths such as `/home/runner/work` fail this check, so write them another way. Valid `http://` and `https://` URLs with a valid host, optional port `1..65535`, and unreserved path characters (such as `https://example.test/home/docs/`) pass across all four asset kinds in `inventory`, printed output, and `write`. Home paths paired with shell separators (`|`, `;`, `&&`, `||`, `$(...)`, backticks, `>`, `:`), empty or malformed hosts (`https:///home/<user>/x/`, `https://?next=/home/<user>/x/`), `file://` or other non-web schemes, query strings, fragments, or encoded characters fail everywhere, as do secrets inside any URL. All strings must be valid UTF-8 (no lone surrogates).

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

## Preview, approval, and write flow

1. Run `inventory` (compact JSON by default; pass `--pretty` for indented output; script files emit at most one comment/docstring summary signal).
2. Preview every candidate without touching disk:
   ```sh
   sh "<extract-assets directory>/bin/launch.sh" byte-stack extract-assets write --stdin --dry-run --json <<'EOF'
   { ... }
   EOF
   ```
   All CLI output (stdout JSON, text mode, diffs, and stderr diagnostics) passes through one output sanitizer that redacts secrets, home paths, and whole-path repository-root prefixes. Invalid references (e.g., conflicting frontmatter/body triggers) and ancestor/descendant target collisions fail at preflight before any file is written.
3. Present each candidate's `id`, `category`, `provenance`, `verdict`, `reason`, `similar_to`, and unified diff.
4. Ask the user which IDs to write (and confirm any `--update`, `--override-bundled`, `--allow-duplicate`, or `--force` flags).
5. Write only approved IDs:
   ```sh
   sh "<extract-assets directory>/bin/launch.sh" byte-stack extract-assets write --stdin --approve <id> --json <<'EOF'
   { ... }
   EOF
   ```
   Creates use no-clobber links (a hard link, or on filesystems without hard links an exclusive empty file that a rename then fills). Both `byte-stack extract-assets` and `byte-stack capture-playbook` hold an advisory `flock` lock on the target's parent directory (with no sidecar file) across the final check and the rename, so concurrent `byte-stack` writes serialize and return a conflict instead of overwriting each other. Because `flock` is advisory and unavailable on non-POSIX hosts, an external non-cooperating edit right before the rename can be lost; `--force <id>` is the user's approval to replace the file. Writes are atomic per file; an unexpected I/O error mid-run can leave earlier files written.
6. Check exit codes: `0` ok, `1` invalid candidates or colliding targets (nothing written), `2` Git/path/symlink/`bmode` diagnostic (nothing written on preflight failure), `3` conflict on one or more IDs (conflicting IDs skipped; diff shown).
