---
skills: in-your-own-words, unslop
principles: principle-foundational-thinking, principle-boundary-discipline, principle-prove-it-works
optional-companions: architect
---

# Feature

Use when: Build new behavior or change an existing user flow.

When the request is large, vague or reads more than one way and a user can answer, restate it with in-your-own-words and wait for the correction. Trace the normal entry point and the consumers of its contract. Agree on the observable acceptance condition and any required plan approval. If the implementation hinges on an unresolved design choice, use `architect` when it is installed. Implement a thin end-to-end slice first. Run unslop on every string a user of the product sees: UI text, CLI output, error messages, emails and help text. Expand it across supported inputs, retries and existing data. Exercise the real flow and run the repository checks.
