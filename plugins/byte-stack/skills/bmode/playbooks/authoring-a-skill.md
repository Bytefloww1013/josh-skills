---
principles: principle-experience-first
optional-companions: sharpen
---

# Authoring a skill

Use when: Create or change an agent skill, its contract, and its bundled resources. Not for benchmarking outcomes (use eval) or tightening prose alone (use sharpen).

Check ownership and supported skill hosts. Define the invocation and output contract in `SKILL.md`. Keep `SKILL.md` compact, and move supporting material into separate files only when the skill needs them. Allow only six top-level keys in `SKILL.md` frontmatter: `name:`, `description:`, `allowed-tools:`, `disable-model-invocation:`, `argument-hint:`, and `paths:`. Never add runtime pins such as `model:`, `temperature:`, `max_turns:`, `context:`, or `tools:` to frontmatter. Give the description a trigger that states when an agent invokes the skill. Add a one-line `Not for ... (use X)` exclusion to the trigger whenever adjacent skills overlap.

Write the procedure, not the workaround. Describe capabilities instead of model-specific workarounds or private host tool names. If a skill is interactive-only or cannot nest delegates, state those limits in one or two lines. Pair user-only skills with `disable-model-invocation: true` and an `agents/openai.yaml` that sets `allow_implicit_invocation: false` under `policy:`. Add a short Before and After example only when prose alone is easy to misread. Write `SKILL.md` with `technical-writing`, then run `unslop` on it. Optionally run `sharpen` to compress wording or run a depth audit. Hosts cut skill listings that grow too long, so keep each description short and all of a plugin's descriptions together within 8,000 characters. For byte-stack itself, the user can run the plugin audit with `--full`, which reports the total when it goes over. Keep required resources within the installable skill. Exercise an intended trigger and a near miss in a clean installation.
