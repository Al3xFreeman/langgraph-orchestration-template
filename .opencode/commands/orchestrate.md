---
description: Run the LangGraph orchestration system
---

# Orchestration Command

This command executes the LangGraph orchestration system using:
- **Kimi K3** (via OpenCode Go) for planning and review
- **DeepSeek V4 Pro** (via OpenCode Go) for bulk implementation work

## Usage

### Plan a goal
```
/orchestrate:plan Add OAuth 2.0 login with JWT sessions
```

This runs `uv run python main.py plan "Add OAuth 2.0 login with JWT sessions"` which:
1. Invokes the Planner agent (Kimi K3) to decompose the goal
2. Outputs a task DAG with dependencies and execution waves
3. Does NOT execute any code

### Run full orchestration
```
/orchestrate:run Add OAuth 2.0 login with JWT sessions
```

This runs `uv run python main.py run --goal "Add OAuth..."` which:
1. Plans the work (Kimi K3)
2. Fans out to workers (DeepSeek V4 Pro) in parallel waves
3. Reviews each worker output (Kimi K3)
4. Loops REVISE → worker → review until PASS
5. Pauses for human input on blocked/failed tasks

### Resume after pause
```
/orchestrate:resume --thread-id abc123 --action retry --task-id task-005
/orchestrate:resume --thread-id abc123 --action edit --feedback "Use async/await, not callbacks"
```

### Check status
```
/orchestrate:status
```

## Environment Setup
Requires:
- `OPENROUTER_API_KEY` or `OPENAI_API_KEY` for the LangGraph side
- OpenCode Go subscription (via `/connect`) for the OpenCode agent side
