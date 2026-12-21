# josh-skills: notes for agents

Shared agent skills and Claude Code / Antigravity / Codex plugins (see `README.md`).

## CodeGraph

When `.codegraph/` exists at the repo root, use the `codegraph_explore` MCP tool (or `codegraph explore "<query>"` via shell) before `rg`/grep or reading files to locate symbols, trace call paths, check callers/blast radius, or read line-numbered symbol/file source. Fall back to direct file reads for non-indexed files (Markdown, JSON, config) and `rg` for literal text strings.
