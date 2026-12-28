---
name: post-review
description: How an ordinary PR review is posted; fills REVIEW_POSTING in review-pr
---
Post exactly ONE review via `mcp__aetherclaude-github__create_pr_review` with
`pr_number=${PR_NUMBER}`.

**Use event COMMENT only — never APPROVE or REQUEST_CHANGES.** Every merge on
this project requires human review; the agent informs that decision and never
substitutes for it. Severity is carried by how you label findings in the body,
not by the review event. This holds even when you find blockers — a blocker is
a clearly-labelled numbered entry under "Blockers", not a state change on the
PR.
