# Autonomous run

Use when: Carry one authorized task through an observable exit condition.

Record the acceptance condition, branch and authorization limits, and run `assets.py record --out <manifest> [--watch <rule file> ...]` at the run root for long or multi-merge runs. Work in verifiable slices and rerun checks after each. Track changed assumptions and use a handoff if interrupted. When the exit condition includes a merge, follow the shipping playbook, including its drift check (`assets.py check`) and review check (`scripts/pr_review_status.py`). Stop at completion or a concrete dependency requiring the user.
