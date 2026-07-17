---
name: review-loop
description: Review-and-revise cycle for worker output. Strong model (Kimi K3) reviews, provides feedback, and decides PASS/REVISE/ESCALATE. Prevents infinite retry loops.
license: MIT
compatibility: opencode
---

## What This Skill Does
Defines the review loop protocol: after each worker completes a task, a strong reviewer model evaluates the output before marking it as DONE.

## Protocol
```mermaid
graph TD
    W[Worker completes task] --> R[Reviewer evaluates]
    R -->|PASS| D[DONE]
    R -->|REVISE| F[Feedback to worker]
    R -->|ESCALATE| H[Human or Planner]
    F --> W2[Worker revises]
    W2 --> R2[Reviewer re-evaluates]
    R2 -->|PASS| D
    R2 -->|REVISE again| C{3rd rejection?}
    C -->|Yes| H
    C -->|No| F
```

## Review Criteria
1. **Correctness** — Meets task requirements?
2. **Architecture** — Follows established patterns?
3. **Consistency** — Matches existing codebase?
4. **Security** — Any vulnerabilities?
5. **Style** — Follows conventions?
6. **Completeness** — Edge cases handled?
7. **Regression risk** — Could break existing functionality?

## Escape Hatches
- Max 3 REVISE cycles per task — then ESCALATE
- If reviewer confidence < 0.4 → skip review, go directly to planner
- Human can override any review decision via steering commands
