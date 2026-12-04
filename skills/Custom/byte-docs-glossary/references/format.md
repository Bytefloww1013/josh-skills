# GLOSSARY.md format

The glossary is one markdown file, `GLOSSARY.md` at the repo root, or one per context when `GLOSSARY-MAP.md` at the root points
at several. `scripts/glossary_check.py` checks this shape.

```markdown
# <Project name>

<One or two sentences: what the project is, in its own words.>

## Language

### <Group>

**<Term>**:
<What it means in this project: one or two sentences naming the screen, rule, module, limit or data that makes it this
project's, and other terms in **bold** where it builds on them.>
_Avoid_: <wrong word>, <wrong word (a note on why, or what it means instead)>

**<Next term>**:
<Its definition.>
```

- The title is the first line. `## Language` holds every entry. Other `##` sections after it (relationships, example dialogue,
  flagged ambiguities) are free-form.
- A `### Group` heading gathers related terms; every group has at least one entry. Entries before the first group are allowed.
- An entry is the `**Term**:` line, then the definition on the next line or lines, then an optional `_Avoid_:` line, then a blank
  line.
- `_Avoid_:` lists the wrong words for this term, comma-separated. A note in parentheses after a word says why or what the word
  means instead; the checks ignore the note. List only words that are wrong in every context of the repo.
- A term appears once in the whole glossary, in any case.
- Terms read in the order the project builds them up, not alphabetically, unless the glossary already sorts them.

## A candidate, as the drafter writes it

```json
{
  "group": "<an existing ### group, or a new one>",
  "term": "<the word as the project writes it>",
  "definition": "<what it means here, one or two sentences>",
  "avoid": ["<wrong word>", "<wrong word (note)>"],
  "evidence": [{ "file": "<repo path>", "line": <the line the quote starts on>, "quote": "<the file's words, exactly>" }]
}
```
