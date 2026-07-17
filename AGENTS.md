# Hierarchical Agent Orchestration System

This project implements a hierarchical multi-agent coding workflow using LangGraph, with backpressure, model specialization, and human steering.

## How It Works

```
You (via OpenCode)
    │
    ▼
Strategic Planner (Kimi K3)
    │ creates task DAG
    ▼
    Domain Leads (GLM-5.2)
    │ prioritizes, assigns
    ▼
Workers (DeepSeek V4 Pro / Flash / GLM-5.2) × N parallel
    │ executes one task each
    ▼
Reviewer (Kimi K3)
    │ PASS / REVISE / ESCALATE
    ▼
Done ✨ (or loop back for REVISE)
```

## Model Routing

All models are accessed via **OpenCode Go** (`opencode-go/` prefix).

| Role | Model | Cost (in/out per 1M) | Context Window | Why |
|---|---|---|---|---|
| **Planner** | `kimi-k3` | $3 / $15 | 1M tokens | Strongest reasoning for DAG decomposition |
| **Reviewer** | `kimi-k3` | $3 / $15 | 1M tokens | Deep code review needs strong reasoning |
| **Lead** | `glm-5.2` | $1.40 / $4.40 | 1M tokens | Coding-aware coordination, blocker detection |
| **Worker (Hard/Extreme)** | `glm-5.2` | $1.40 / $4.40 | 1M tokens | Complex refactors, architecture redesigns |
| **Worker (Hard alt)** | `kimi-k2.7-code` | $0.95 / $4 | 256K tokens | Coding specialist, cheaper than GLM-5.2 — set `OPENCODE_WORKER_HARD` |
| **Worker (Medium)** | `deepseek-v4-pro` | $0.435 / $0.87 | 1M tokens | Main workhorse — fast, capable, cost-effective |
| **Worker (Trivial/Easy)** | `deepseek-v4-flash` | $0.14 / $0.28 | 1M tokens | Ultra-cheap — typos, renames, simple fixes, docs |

### Context Management

All models have ample context windows (256K–1M tokens), but we intentionally
limit what goes IN. Context rot (quality degradation) begins around 150K–200K
tokens even on 1M-window models.

- **Workers** get only task-relevant files, not full repo context
- **Planner** receives repo tree + key file summaries, not full contents
- **Reviewer** receives diff + task description, not full conversation history
- Each agent invocation starts with fresh context per OpenCode session
- OpenCode handles automatic context compaction and pruning

## Agent Roles

| Role | Model | Responsibility |
|---|---|---|
| **Planner** | Kimi K3 | Decompose goal → task DAG with dependencies |
| **Lead** | GLM-5.2 | Prioritize, assign workers, detect blockers |
| **Worker** | DeepSeek V4 Pro / Flash / GLM-5.2 (per difficulty) | Execute ONE atomic task, report results |
| **Reviewer** | Kimi K3 | Evaluate output, PASS/REVISE/ESCALATE |

## Key Design Principles

1. **Hierarchy, not swarm** — Workers never talk to each other. Communication flows upward.
2. **Backpressure everywhere** — Every queue has capacity limits. Downstream saturation throttles upstream.
3. **Explicit state transitions** — Every task has exactly one state at a time.
4. **Model specialization** — Strong models for planning/review, cheap models for execution.
5. **Human steering as first-class** — Pause and request input when tasks are stuck or blocked.

## Project Structure

```
LangGraph_proto/
├── src/
│   ├── state.py             # Task lifecycle, DAG, backpressure signals, state schemas
│   ├── model_registry.py    # 3-tier model routing (Vision → Strategy → Execution)
│   ├── backpressure.py      # Capacity-limited queues with adaptive throttling
│   ├── agents.py            # Planner, Lead, Worker, Reviewer implementations
│   └── graph.py             # Main orchestration StateGraph (LangGraph)
├── .opencode/
│   ├── agents/              # Agent prompt definitions (markdown)
│   │   ├── planner.md
│   │   ├── lead.md
│   │   ├── reviewer.md
│   │   ├── worker-backend.md
│   │   ├── worker-frontend.md
│   │   ├── worker-testing.md
│   │   └── worker-docs.md
│   ├── skills/              # Reusable skill definitions
│   │   ├── orchestration/SKILL.md
│   │   ├── backpressure/SKILL.md
│   │   └── review-loop/SKILL.md
│   └── commands/            # Custom OpenCode commands
│       └── orchestrate.md
├── opencode.json            # OpenCode configuration (agents, models, commands)
├── main.py                  # CLI entry point (plan / run / resume)
├── pyproject.toml           # Python dependencies
└── AGENTS.md                # This file — system documentation
```

## Usage

### Setup
1. Ensure OpenCode Go subscription is active via `/connect`
2. Install Python dependencies: `uv sync`
3. Set `OPENAI_API_KEY` (or `OPENROUTER_API_KEY`) for the LangGraph runtime

### Commands
```bash
# Plan only (no execution)
python main.py plan "Add OAuth login to the backend"

# Full orchestration
python main.py run --goal "Add user authentication system"

# Resume after human interrupt
python main.py resume --thread-id <id> --action retry
python main.py resume --thread-id <id> --action edit --feedback "Use JWT"
```

### From within OpenCode
```
/orchestrate:plan Add rate limiting to the API
/orchestrate:run Add rate limiting to the API
/orchestrate:status
```

## Model Configuration

Override models via environment variables:
```bash
# For the LangGraph Python runtime
export OPENAI_API_KEY="sk-..."

# For OpenCode Go (set up via /connect)
# Models: opencode-go/kimi-k3, opencode-go/deepseek-v4-pro

# Override specific tiers:
export OPENCODE_WORKER_HARD="opencode-go/kimi-k2.7-code"   # Use K2.7 Code for hard tasks
export OPENCODE_WORKER_MEDIUM="opencode-go/glm-5.2"        # Use GLM-5.2 for medium tasks
export OPENCODE_PLANNER_MODEL="opencode-go/kimi-k2.7-code"  # Cheaper planner
export OPENCODE_LEAD_MODEL="opencode-go/deepseek-v4-pro"   # Cheaper lead
```

## State Machine

```
NEW → PLANNED → READY → ASSIGNED → WORKING → REVIEW → DONE
                                                  ↓
                                              REVISE → WORKING (loop)
                                                  ↓
                                             ESCALATE → FAILED → Human/Replan
                                                  ↓
                                              BLOCKED → Human
```

## Backpressure

| Queue | Capacity | Behavior when full |
|---|---|---|
| Planner | 1 | No new plans |
| Lead | 3 per domain | Pause decomposition |
| Worker | 10 | Stop spawning |
| Review | 2 | Pause worker assignment |
