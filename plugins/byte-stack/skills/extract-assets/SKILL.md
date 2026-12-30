---
name: extract-assets
description: "Scan this Git repository and propose .byte-stack/ assets to approve. Manual only (/extract-assets)."
disable-model-invocation: true
argument-hint: "[--dry-run | category]"
---

# Extract Byte Stack assets

Scan the calling Git worktree and propose reusable repository-owned `.byte-stack/` assets (`playbooks/`, `workflows/`, `references/`, `scripts/`) with exact provenance and explicit user approval.

1. Locate the installed `bmode` skill directory (sibling `../bmode` in a full plugin install). If `bmode` is unavailable in a selective install, report that `bmode` is required and stop without writing `.byte-stack/` files.
2. From the target checkout, run the read-only inventory:
   `sh "<extract-assets directory>/bin/launch.sh" byte-stack extract-assets inventory`
   The JSON is compact. Add `--pretty` for indented output. Review the returned JSON (classified files, bounded signals, bundled and repo `.byte-stack/` catalogs, exclusions, diagnostics). Read specific tracked files with bounded ranges or `rg` only when signals need clarification; never read secret, vendored, symlink, or machine-local files.
3. Resolve the synthesis guide (`sh "<bmode directory>/bin/launch.sh" byte-stack assets --owner "<extract-assets directory>" resolve references extract-assets.md`) and inspect the candidates schema (`sh "<extract-assets directory>/bin/launch.sh" byte-stack extract-assets schema`).
4. Synthesize a candidate JSON envelope covering workflows, conventions, rules, and other reusable knowledge. If the user passed a `category` (`workflow`, `convention`, `rule`, or `knowledge`), restrict synthesis to that category. Cite exact tracked provenance for every candidate and deduplicate against bundled `byte-stack`, existing `.byte-stack/`, and steering files.
5. Preview first with `--dry-run` (creates nothing on disk):
   `sh "<extract-assets directory>/bin/launch.sh" byte-stack extract-assets write --stdin --dry-run --json`
   Present each candidate's ID, category, provenance, dedupe verdict and reason, `similar_to` warnings, and unified diff. If the user passed `--dry-run`, stop here without writing; otherwise wait for explicit user approval of specific IDs (and explicit confirmation for any `--update`, `--override-bundled`, `--allow-duplicate`, or `--force` ID).
6. Write only approved IDs. Pass the same envelope on stdin, repeat `--approve <id>` for each approved ID, and add any flag that the user confirmed:
   `sh "<extract-assets directory>/bin/launch.sh" byte-stack extract-assets write --stdin --approve <id> --json`
   `write` validates each asset and checks that the repo catalog finds it, so you do not need a separate check. For each ID, report `status` and `written`. A written asset also has `resolved_origin: "repo"`, and a written playbook or workflow has `validated: true`. An unchanged or conflicting ID has neither field. Also report `skipped_catalog_entries` and `skipped_steering_files`.
   To check a file again later, run either command:
   - `sh "<bmode directory>/bin/launch.sh" byte-stack capture-playbook validate <path>` (playbooks and workflows only)
   - `sh "<bmode directory>/bin/launch.sh" byte-stack assets resolve <kind> <key>`
