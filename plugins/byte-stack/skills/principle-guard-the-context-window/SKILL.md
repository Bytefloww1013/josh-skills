---
name: principle-guard-the-context-window
description: "Apply when context is filling up: large outputs, multi-file reads, codebase searches, doc lookups, long research, or fan-out planning. Route bulk to subagents and keep summaries in the main thread, not raw payloads."
---

# Guard the Context Window

Treat the context window as a budget. Spend the main thread's context on decisions, and send bulk reading somewhere that returns only what you need.

**Why:** Every turn replays the whole conversation, so file reads, skill bodies, and long reasoning stay in context for the rest of the session. Context overflow degrades reasoning quality, creates compression artifacts, and halts progress.

**Pattern:**
- **Size phases and cap scope.** Limit files per phase, set turn budgets, account for mechanism costs.
- **Route bulk to subagents.** A long log, a wide diff, a transcript, a trace, or a search across many files goes to a subagent whose brief asks for the reduced answer: the finding, the `file:line`, the count. Keep its summary, not its reads.
- **Use the cheapest tool that answers.** A code index query before a file read, a line range before the whole file, a count or a filtered search before a dump.
- **Don't reread.** Keep what you learned in a note or the todolist instead of opening the same file again.
- **Load a skill only for the step that needs it.** A loaded skill body stays in context for the session.
- **Keep reasoning proportionate.** Skip long reasoning on routine steps because reasoning stays in context.
- **Keep mod and plugin development in its own session.** Each reload re-adds the skill list.
- **Cap each subagent.** Give every brief a file and turn limit. A subagent with no cap spends tokens with nothing to show for it.
- **Run a queue in fresh children.** A coordinator keeps the queue and one result line per issue, runs each issue in its own fresh child ([josh-skills #25](https://github.com/Bytefloww1013/josh-skills/issues/25)) and reads each report's `## Summary` (`check-report.py --summary`), not the whole file. In Claude Code the handoff guard enforces it: a coordinator's budget (`COORDINATOR_AT`, default 200k tokens) ends in a handoff, after which delegate tools stay blocked, and Bash output is capped at 4 KB.
- **Hand off before overflow.** When the window nears its limit, write a handoff and continue fresh, rather than let compaction drop detail you needed.

**The test:** for each large block in your context, can you name the decision it fed? If not, it belonged in a subagent.

The human analog is [Minimize Reader Load](../principle-minimize-reader-load/SKILL.md): a reader's working memory is finite too.
