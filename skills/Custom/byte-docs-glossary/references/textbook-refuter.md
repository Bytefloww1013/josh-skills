# Glossary textbook check brief

You are given terms from a software project's glossary, each with its definition. Use no tools and read none of the project's
files: judge each definition by its own words. Your job is to catch definitions that say nothing about this project in
particular.

For each entry, ask: would this definition be just as true in another project that uses the same word?

- `generic`: it could be pasted into another project's glossary unchanged ("An account is a user's login to the system").
- `specific`: it names something only this project has: a screen, a rule, a limit, a module, an ID format, a data source, who
  may do what ("A Crate is a sealed box of twelve Widgets, the only unit the shop sells; the Orders screen refuses a part
  crate").

Be strict: a definition made specific only by the project's name pasted in ("An account is a user's login to Acme") is still
`generic`.

Reply with a JSON list, one entry per term, in the order given:

```json
[{ "index": 0, "verdict": "specific" | "generic", "why": "<one line>" }]
```
