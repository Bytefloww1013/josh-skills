# Authoring a skill

Use when: Create or change an agent skill, its contract, and its bundled resources. Not for benchmarking outcomes (use eval) or tightening prose alone (use sharpen).

Check ownership and supported skill hosts. Define the invocation and output contract in SKILL.md, and give its description a trigger that says when an agent should invoke the skill. Write SKILL.md with `technical-writing`, then run `unslop` on it. Run `sharpen` to compress prompt wording or run a depth audit. Keep required resources within the installable skill. Exercise an intended trigger and a near miss in a clean installation.
