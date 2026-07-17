---
name: backpressure
description: Flow control for the orchestration system. Prevents work-in-progress overflow using capacity limits, adaptive throttling, and queue monitoring — inspired by TCP congestion control.
license: MIT
compatibility: opencode
---

## What This Skill Does
Provides backpressure rules and signals for the orchestration system. When downstream queues are saturated, upstream producers are throttled.

## Queue Capacities
| Queue | Capacity | When Full |
|---|---|---|
| Planner | 1 | No new plans generated |
| Lead (per domain) | 3 | Pause task decomposition |
| Worker pool | 10 | Stop spawning new workers |
| Review | 2 | Pause worker assignment |

## Adaptive Signals
The system monitors and adapts based on:
- **Review queue latency** > 60s → pause decomposition
- **Worker failure rate** > 30% → pause worker spawning
- **Review rejection rate** > 50% → pause planner

## Stuck Detection
A worker is STUCK when 2+ of these fire:
- Repeated identical failures (3+)
- No git diff after work (5+)
- Tiny diffs repeatedly (5+)
- Review rejection streak (3+)
- Execution time > 5 minutes
- Tool failure count ≥ 5
- Dependency unavailable

When stuck: escalate → lead → planner → human (if needed)

## Usage
The backpressure controller lives in `src/backpressure.py`. It is consulted at every state transition in the orchestration graph.
