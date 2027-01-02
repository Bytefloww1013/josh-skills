# Changelog

Each version lists user-visible changes to Byte Stack, newest first.

## 1.13.5

- Handle a moved PR branch and a repeated run in issue-queue. <!-- #322 -->

## 1.13.4

- Check gh calls that got past the claims hook. <!-- #319 -->

## 1.13.3

- Correct four instructions in gen-issue, issue-queue and architect. <!-- #317 -->

## 1.13.2

- Start issue-queue children in the right checkout under T3. <!-- #314 -->

## 1.13.1

- Cover text-search counts in the explain-the-number card. <!-- #312 -->

## 1.13.0

- Check a review fix for the same fault elsewhere. <!-- #309 -->

## 1.12.0

- Ask implementors to try the error, empty, retry and concurrent paths. <!-- #307 -->

## 1.11.0

- Add a test server rule to the shared brief rules. <!-- #304 -->

## 1.10.18

- Say how to fix a refused gh api call. <!-- #302 -->

## 1.10.17

- Sharpen the sub-agent prompts and add a stuck rule. <!-- #287 -->

## 1.10.16

- Clear the contradictions the full audit found (#248). <!-- #285 -->

## 1.10.15

- Speed up verify and add context budget gates (#247). <!-- #283 -->

## 1.10.14

- Add an eval case that grades a review report (#278). <!-- #281 -->

## 1.10.13

- Cover review, PR and queue playbooks and guards (#247). <!-- #279 -->

## 1.10.12

- Fold principle skills into cards and enforce the listing budget (#245). <!-- #275 -->

## 1.10.11

- Port pre-PR reminder hook to Rust with Antigravity deny-once. <!-- #273 -->

## 1.10.10

- Consolidate bmode playbooks and extract workflows. <!-- #271 -->

## 1.10.9

- Resolve audit, extract-assets, principles, and budget findings (#243). <!-- #264 -->

## 1.10.8

- Resolve 18 audit findings in architect, issue-queue, and swarm skills (#240). <!-- #265 -->
- Resolve the audit findings in the skill, playbooks and briefs. <!-- #267 -->

## 1.10.7

- Resolve 12 audit findings in sharpen, technical-writing, how, and TypeScript skills (#242). <!-- #263 -->

## 1.10.6

- Resolve 13 audit findings in handoff, review, PR, and issue skills (#241). <!-- #262 -->

## 1.10.5

- Find uname and readlink when PATH lacks system folders (#258). <!-- #260 -->

## 1.10.4

- Cut over docs, tests, evals, and perf to Rust binaries (#238). <!-- #256 -->

## 1.10.3

- Rewrite hooks in Rust as a unified hook dispatcher. <!-- #252 -->

## 1.10.2

- Rewrite skill CLIs and release updater in Rust. <!-- #251 -->

## 1.10.1

- Build Rust workspace, core library, and tooling policy. <!-- #249 -->

## 1.10.0

- Add a claude-mem search step to the delegate briefs. <!-- #233 -->

## 1.9.2

- Read the asset catalog in one place and report broken files. <!-- #228 -->

## 1.9.1

- Give review-loop the reviewer brief's severities and verdicts. <!-- #225 -->

## 1.9.0

- Add one merge gate command. <!-- #223 -->

## 1.8.5

- Share one safe writer between capture and extract. <!-- #221 -->

## 1.8.4

- Remove the shell half of the report gate. <!-- #219 -->

## 1.8.3

- Find the worktree root when a Git hook sets GIT_DIR. <!-- #215 -->

## 1.8.2

- Accept placeholders in the values of a brief. <!-- #213 -->

## 1.8.1

- Add a verify script and run it on every PR. <!-- #211 -->

## 1.8.0

- Add audit skill. <!-- #197 -->

## 1.7.10

- Gate a shell script that sends a report to stderr. <!-- #194 -->

## 1.7.9

- Gate report reads after a mid-word hash or a multi-line quote. <!-- #192 -->

## 1.7.8

- Run the handoff guard through a bytecode-caching launcher. <!-- #189 -->

## 1.7.7

- [BUG] Fix handoff guard report gate missing stderr leaks and line continuations. <!-- #184 -->

## 1.7.6

- Inline the playbook in implementor briefs instead of a versioned bmode path. <!-- #182 -->

## 1.7.5

- Judge only the current run of each check in pr_review_status. <!-- #180 -->

## 1.7.4

- Give the handoff guard report gate working advice and full pipe caps. <!-- #174 -->

## 1.7.3

- Ignore untracked plugin files in perf digests and offer run cleanup. <!-- #169 -->

## 1.7.2

- Make claims token extraction linear on long version tokens. <!-- #166 -->

## 1.7.1

- Use the language-neutral placeholder path in every brief. <!-- #164 -->

## 1.7.0

- Add takeover, file-pr, leaving-pr-comments and catch-up skills. <!-- #156 -->

## 1.6.1

- Skip decimal measurements in check_claims version tokens. <!-- #154 -->

## 1.6.0

- Infer reference suffixes and add an assets.py root command. <!-- #152 -->

## 1.5.1

- Skip saved logs and quiet clean asset checks. <!-- #148 -->

## 1.5.0

- Add escalation and re-review gates to autopilot-full. <!-- #146 -->

## 1.4.0

- Explain literal arguments and portable recovery in claims-guard refusals. <!-- #147 -->

## 1.3.1

- Broaden reviewer standards lookup and add delegate cancellation rule. <!-- #144 -->

## 1.3.0

- Warn when the installed byte-stack is older than the marketplace release. <!-- #134 -->

## 1.2.0

- Remove the coordinator budget from the handoff guard. <!-- #130 -->

## 1.1.0

- Add an on-demand evals harness for byte-stack changes built from real PRs. <!-- #124 -->

## 1.0.0

- Version byte-stack releases automatically, starting at 1.0.0. <!-- #122 -->
- Add playbook skill metadata and assets.py expand command. <!-- #117 -->
- Add skill portability rules and frontmatter allowlist. <!-- #115 -->
- Add per-version changelog and updater script. <!-- #114 -->
- Add untrusted content boundaries for browser sessions and fetched docs. <!-- #110 -->
- Strip author context from council-review packets and implementor briefs. <!-- #109 -->
- Add the claims step and skill calls to bmode playbooks. <!-- #98 -->
- Keep private names out of the handoff guard. <!-- #99 -->
