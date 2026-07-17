---
name: orchestration
description: Hierarchical agent orchestration system with planning, execution, review, and steering. Uses LangGraph for state management with backpressure and human-in-the-loop.
license: MIT
compatibility: opencode
metadata:
  audience: developers
  workflow: agentic-coding
---

## What This System Does
- **Planner** (Kimi K3): Decomposes goals into task DAGs with dependencies and execution waves
- **Domain Leads** (DeepSeek V4 Pro): Manage subsets of tasks per domain, prioritize, detect blockers
- **Workers** (DeepSeek V4 Pro): Execute one atomic task each — no planning, no architecture
- **Reviewer** (Kimi K3): Evaluates output against correctness, security, style, consistency
- **Backpressure**: Every queue has capacity limits. When downstream is full, upstream pauses
- **Human-in-the-loop**: Stuck/failed tasks pause for human steering (retry, cancel, replan, edit)

## Commands
- `/orchestrate:plan "goal description"` — Plan a goal without executing
- `/orchestrate:run "goal description"` — Full orchestration (plan → execute → review)
- `/orchestrate:resume --thread-id <id> --action retry|cancel|replan|edit` — Resume after interrupt
- `/orchestrate:status` — Check current progress

## Architecture
```
You (OpenCode) → planner (Kimi K3) → leads (DeepSeek) → workers (DeepSeek) → reviewer (Kimi K3)
                                     ↑                        ↓
                              backpressure              review loop
                                     ↑                        ↓
                              human-in-the-loop ←────────────┘
```

## Agents
All agents are defined as hidden subagents in `opencode.json` and `.opencode/agents/`. They are invoked by the LangGraph orchestration system, not by users directly.

## How to Use
1. Set up OpenCode Go subscription via `/connect`
2. OpenCode Go provides access to Kimi K3 and DeepSeek V4 Pro
3. The LangGraph Python runtime uses the OpenCode Go API endpoint
4. Custom OpenCode commands bridge user input to the LangGraph system
