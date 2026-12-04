# Autopilot full

Use when: Complete a queue of independent issues through review and authorized landing.

Order the queue by dependency. Start each independent issue from the target base in its own checkout. Build, verify and review each change separately. Open or merge PRs only within the authorization for that queue. Before each merge, resolve and run `scripts/pr_review_status.py` on the PR (`python3 "<script path>" <PR URL>`). Read every review and comment it prints. Fix or answer each finding, resolve its thread, push, wait for the checks, and rerun it until it exits 0 on the head you merge. Record head, checks and remaining blockers for each issue.
