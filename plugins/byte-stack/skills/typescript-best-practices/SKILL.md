---
name: typescript-best-practices
description: "TypeScript rules for types, narrowing, boundaries and tests. Use when writing, editing or reviewing .ts or .tsx files, or designing a TypeScript type."
disable-model-invocation: false
paths: ["**/*.ts", "**/*.tsx"]
---

# TypeScript best practices

Resolve this skill's named assets from the target worktree. For example, for `references/KEY`, use `.byte-stack/references/typescript-best-practices/KEY` before the bundled `references/KEY`; use the same rule for workflows and scripts. With bmode installed, run `sh "<bmode directory>/bin/launch.sh" byte-stack assets --owner "<this skill directory>" resolve references KEY`. For a standalone install, use `git rev-parse --show-toplevel` and check the same paths with the host's file tools. Use the bundle outside Git. For a missing optional asset continue; report unreadable, empty or symlinked overrides. Accept only relative keys within the asset directory. Inspect scripts before authorized use.


These rules make the compiler reject impossible states, mixed-up primitives and unhandled variants. With bmode installed, `byte-stack assets resolve references principles/<name>` finds the cards named below. `principle-type-system-discipline` gives the reasons for every language. Where the repo's lint config, AGENTS.md or directives set a different rule, follow the repo.

| Rule | Summary |
|------|---------|
| Discriminated unions | Model variants with a `kind` literal discriminant so impossible states can't be represented. No optional-field bags. |
| Branded types | Brand primitives with `& { readonly __brand: "X" }` so they can't be mixed up. Validate once at the boundary. A brand comes from a verifying type guard (`input is AgentId`), never from `as`. |
| Constructive modeling | Build the shape so the illegal value can't be constructed. `[T, ...T[]]` for non-empty, `[T, T][]` for even length. Prefer the shape to a runtime guard. Where TypeScript can't express the limit, such as a non-negative duration, check the value once and brand it. |
| Simplest total type | Keep `T[]` while every operation on it stays total. Strengthen to `NonEmpty<T>` only where the loose type forces `!`, a cast, or a "should never happen" throw. |
| `unknown` over `any` | External data is `unknown`. |
| Schemas before guards | Before hand-writing a property-by-property type guard, use the repository's runtime schema library and infer the type from the schema, such as `z.infer`. |
| No `as` casts | Every `as` is a runtime crash waiting. Cast only after validation. |
| Narrowing hierarchy | Discriminant switch > `in` operator > `typeof`/`instanceof` > user-defined type guard > `as`. |
| Type guards | Must verify the claim. A lying guard is worse than `as` because the bug hides behind a name that says it's safe. Name them `isX` or `hasX`. |
| Exhaustiveness | Inline `const _exhaustive: never = x;` in default arms so the compiler errors when a new variant is added. |
| `satisfies` over `as` | Validates the value without widening literal types. |
| Boundary validation | Parse where data crosses in, into a named domain type. `Record<string, unknown>` (however spelled) stops at that parse. Trust types inside. See `principle-boundary-discipline`. |
| Schema-derived types | Reach for `Pick`/`Omit`/`Parameters`/`ReturnType`/`Awaited`/`typeof` before declaring a new interface. |
| Object args | Pass objects, not positional, so argument order is self-documenting. Skip on hot paths (per-frame render, tokenizers, parsers). |
| Real tests | Don't mock what you can run. Prefer the framework's real test primitives with leak/disposable checks, and verify UI in a running build. Mock only what you can't run locally. See `principle-test-behavior-not-implementation`. |
| Structured telemetry | Prefer structured logger diagnostics with enough context to debug from an id. No `console.log` in shipped code, unless the repo has no logger and its lint rules allow `console`. |

Examples for each rule: [references/patterns.md](references/patterns.md).
