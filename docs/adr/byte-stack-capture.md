# Capturing repo-specific playbooks into `.byte-stack/`

- **Status:** Accepted
- **Date:** 2026-11-26
- **Decision type:** Type 1 (persisted `.byte-stack/` frontmatter schema & integrity hash contract); Type 2 (trigger UX & skill packaging)
- **Deciders:** Repo maintainer; agent-drafted: yes
- **Scope:** `plugins/byte-stack/skills/bmode/**`, `plugins/byte-stack/skills/capture-playbook/**`, `tests/test_byte_stack_*.py`
- **Supersedes:** none (extends [byte-stack-assets.md](byte-stack-assets.md))
- **Amended by docs/adr/byte-stack-rust-rewrite.md** (2026-12-30): Rust crates replace the Python scripts and the rule to use only the Python standard library. The other decisions stay. See [byte-stack-rust-rewrite.md](byte-stack-rust-rewrite.md).

## Context and forces

Teams using `byte-stack` across repositories repeatedly rediscover local workflows (release procedures, migration checks, custom test choreography), yet `.byte-stack/playbooks/` stays empty because authoring boilerplate by hand after finishing work creates friction.

Constraints from [byte-stack-assets.md](byte-stack-assets.md) and the distribution test suite:
1. Runtime tooling needs only Git and the compiled `byte-stack` program. `byte-stack-core` keeps to the direct dependencies that the Rust ADR lists, and none of them is a YAML parser or a JSON Schema validator.
2. No repository-writing lifecycle hooks; Antigravity and Codex ship zero `byte-stack` hooks. Since #236, Antigravity runs the plugin-drift guard and the claims gate, and neither writes to the repository.
3. Selective `bmode` installs (`npx skills add Bytefloww1013/josh-skills --skill bmode`) remain self-contained inside `skills/bmode/`.
4. Captured files live in user repositories where humans edit them manually; those edits must never be silently overwritten.
5. `bmode/SKILL.md` base context and Antigravity's skill-description budget must remain minimal.

## Strategy trade-off table

| Strategy | Token cost | Maintainability | Caller friction | Host portability | Verdict |
| --- | --- | --- | --- | --- | --- |
| **1. Post-task opt-in prompt + deterministic CLI scaffolder (Chosen)** | Low (~4 lines in `bmode/SKILL.md`; schema/guide loaded only on opt-in) | High (`byte-stack capture-playbook` in the committed program; zero hooks; unit-testable seam) | Low (single-line `y/N` nudge only when reusability gate passes) | Full (Claude Code, Antigravity, Codex, selective `bmode`) | **Chosen** |
| **2. Explicit promotion command only** | Very low in `bmode`; small global skill index entry | High (shares same CLI scaffolder) | Medium-high (caller must remember to invoke it after every qualifying run) | Full for plugin installs | **Folded in** as thin `capture-playbook` skill calling Strategy 1's CLI |
| **3. Passive candidate detection (history mining)** | Medium-high bursts from transcript scanning & clustering | Low (private host-specific transcript formats; needs hooks/daemons) | Medium (delayed out-of-context proposals) | Poor (Claude-specific without custom adapters) | **Rejected** |
| **Do nothing (manual authoring)** | Zero | Highest | Highest (must recall syntax and write from scratch) | Full | **Rejected** |

## Workflow comparison

| Workflow mechanism | Strengths | Weaknesses | Fit |
| --- | --- | --- | --- |
| **Pure deterministic script** | Strict validation, zero-diff idempotency, fast unit tests | No session extraction or `$bmode` trigger | Insufficient alone |
| **Dedicated LLM-only skill** | Minimal code | Format drift, broken triggers, risk of overwriting manual edits | Unsafe |
| **Hybrid (`bmode` gate + thin explicit skill + deterministic CLI scaffolder)** | LLM extracts JSON only; the CLI owns validation, rendering, `content-sha256`, `--dry-run` diffs, and atomic writes | ~350 lines of code (measured for the first, Python version) + schema + reference guide | **Chosen** |

## Decision

1. **Path invariant:** Captured repo assets live strictly under `<worktree-root>/.byte-stack/{playbooks,workflows}/<key>`.
2. **No silent or hook-driven writes:** No lifecycle hook writes `.byte-stack/`. Capturing requires caller opt-in, and `--dry-run` creates zero files or directories.
3. **Self-contained core:** The compiled program with its launcher (`bin/`), `capture-payload.schema.json`, and `capture-playbook.md` live inside `skills/bmode/` so selective `bmode` installs work independently. `skills/capture-playbook/` is a thin explicit entrypoint calling the same CLI.
4. **Boundary validation:** Extraction payloads conform to `capture-payload.schema.json` (Draft 2020-12) and are validated strictly by `validate_payload()` in `byte-stack-core`'s `assets::capture` module.
5. **Single owner for keys & frontmatter:** `byte-stack-core`'s `assets` module owns `validate_key()` and `parse_frontmatter()`. The `assets`, `capture-playbook` and `extract-assets` commands call them there.
6. **Backward-compatible loader:** the `assets` module reads frontmatter `use-when:` first and falls back to `Use when: ` in the body, keeping all bundled and hand-authored playbooks working unchanged. Generated playbooks emit `use-when:` in frontmatter only.
7. **Manual-edit protection & idempotency:** Generated files record `managed-by: byte-stack/capture` and `content-sha256`. Repeat identical runs exit `0` (`unchanged`, zero diff, mtime preserved). Clean managed updates require `--update`. Manually edited or hand-authored files exit `3` (`conflict`) with unified diff and are untouched unless `--force` is explicitly supplied. `write_asset` in the `fs_safe` module compares the target with the bytes that the plan read, right before it commits the write. If a file has appeared or changed, the write keeps it and exits `3`, even with `--force`. A program that ignores the advisory lock can still lose a save that lands between that compare and the rename (see decision 4 in [byte-stack-extract.md](byte-stack-extract.md)).

## Boundary connascence

| # | Crossing elements | Type | Locality | Degree | Verdict | Guard / Fix |
| --- | --- | --- | --- | --- | --- | --- |
| 1 | Agent extraction -> `capture-playbook` JSON | Name + Type | Cross-process | 2 | OK | Strict `capture-payload.schema.json` (`additionalProperties: false`) + `validate_payload()` |
| 2 | `capture-playbook` <-> `assets` | Algorithm + Meaning | Across commands | 2 | Fixed | `byte-stack-core` owns `validate_key()`, `checked()`, `parse_frontmatter()` |
| 3 | `capture-playbook` & `extract-assets` <-> `byte-stack-core` | Name + Algorithm | Across crates | 2 | Fixed | `fs_safe` owns `write_asset()` and the directory lock. `safety` owns the home-path rule and the secret patterns |
| 4 | Stored `.byte-stack/*.md` <-> future `capture-playbook` | Algorithm + Meaning | Across releases | N repos | Watch | `schema-version: 1` + pinned golden `content-sha256` test |
| 5 | Generated file <-> `assets` (`use-when:` vs `Use when:`) | Meaning + Value | Across modules | 2 | Fixed | Emit `use-when:` in frontmatter only; the `assets` module rejects conflicting dual triggers |
| 6 | `bmode/SKILL.md` & `capture-playbook/SKILL.md` -> CLI | Name | Cross-skill | 2 | OK | Integration tests verify exact documented CLI contract |

## Consequences

- **Positive:** Repeatable repo choreography is captured immediately after verified runs with minimal base-context overhead, strict schema guarantees, and zero risk to hand-edited playbooks.
- **Negative / accepted costs:** Post-task triggering relies on model adherence to the 4-line `## Capture` gate in `bmode/SKILL.md`; adding `capture-playbook` consumes ~104 chars in the global skill list.
- **Trade-offs:** Flat scalar YAML frontmatter avoids a PyYAML dependency and is extensible under `schema-version`.

## Fitness functions

| ID | Invariant | Check | Runs in |
| --- | --- | --- | --- |
| `FF-CAP-1` | Schema validation, `--dry-run`, zero-diff idempotency, manual-edit protection, late-file conflicts, symlink safety, `$bmode` discovery | `python3 tests/test_byte_stack_capture.py && cargo test --locked` | Local + CI |
| `FF-CAP-2` | Backward compatibility of bundled/local playbooks & frontmatter parser | `python3 tests/test_byte_stack_assets.py` | Local + CI |
| `FF-CAP-3` | No repository-writing hooks added, and no Codex hooks, valid manifests, no disallowed terms | `python3 tests/test_byte_stack_distribution.py && python3 tests/test_antigravity_plugin_install.py` | Local + CI |
| `FF-CAP-4` | `bmode/SKILL.md` <= 70 lines; `capture-playbook` description <= 140 chars | Assertions in `tests/test_byte_stack_capture.py` | Local + CI |

## Revisit when

- Claude Code, Antigravity, and Codex expose a common post-task hook and transcript API suitable for cross-host passive mining.
- Repositories need multi-file captured assets (such as paired `playbooks/` and `scripts/`) scaffolded atomically.
