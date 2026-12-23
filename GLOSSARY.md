# josh-skills

josh-skills holds agent skills and plugins that other repos install. This glossary fixes the names for the concepts those skills share.

## Language

### Assets

**Asset catalog**:
Every playbook, workflow, reference and script that a repo can use, both the ones bundled with a skill and the repo's own.
_Avoid_: asset list, inventory

### Review and merge

**Review verdict**:
A reviewer's single overall result for a change.
_Avoid_: approval, outcome, status

**Merge gate**:
The checks that a pull request must pass right before it merges. A passing **Review verdict** alone does not pass the gate.
_Avoid_: landing gate, final check

### Sessions

**Output cap**:
The limit on how much of one command's output reaches the main session.
_Avoid_: report gate, truncation limit
