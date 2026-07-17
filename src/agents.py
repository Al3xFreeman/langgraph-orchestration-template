"""
Agent implementations for the hierarchical orchestration system.

Four agent roles:
  1. Strategic Planner (Vision tier)  — Understands goal, produces task DAG
  2. Domain Lead (Strategy tier)      — Decomposes work, assigns workers, detects blockers
  3. Worker (Execution tier)          — Executes one atomic task
  4. Reviewer (Vision tier)           — Reviews output, provides feedback

Workers use LangChain's create_agent for tool-calling loops.
Planner and Reviewer use structured output (Pydantic) for predictable results.
"""

from __future__ import annotations

import json
import logging
import os
import pathlib
import uuid
from datetime import datetime, timezone
from typing import Any

from langchain.agents import create_agent
from langchain.tools import tool
from langchain_core.messages import HumanMessage, SystemMessage

from src.model_registry import ModelRegistry
from src.state import (
    BackpressureSignals,
    DomainMemory,
    GlobalMemory,
    OrchestratorState,
    ReviewerState,
    SteeringCommand,
    SteeringAction,
    StuckSignals,
    Task,
    TaskDAG,
    TaskDifficulty,
    TaskDomain,
    TaskStatus,
    WorkerState,
)

logger = logging.getLogger(__name__)


# ── Utility ────────────────────────────────────────────────────────────────────

def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


# ── Structured Output Schemas (Pydantic for planner/reviewer) ─────────────────

from pydantic import BaseModel, Field


class PlanOutput(BaseModel):
    """What the planner produces."""
    goal_summary: str = Field(description="One-line summary of the goal")
    architecture_notes: str = Field(description="Key architecture decisions")
    constraints: list[str] = Field(description="Identified constraints")
    tasks: list[Task] = Field(description="All tasks in the plan")
    dependency_map: dict[str, list[str]] = Field(
        description="task_id -> list of task_ids it depends on"
    )
    execution_order: list[list[str]] = Field(
        description="Groups of task IDs that can run in parallel, in order"
    )
    risks: list[str] = Field(description="Identified risks")
    estimated_total_tokens: int = Field(description="Estimated token budget")


class ReviewOutput(BaseModel):
    """What the reviewer produces."""
    verdict: str = Field(description="PASS, REVISE, or ESCALATE")
    feedback: str = Field(description="Detailed, actionable feedback")
    concerns: list[str] = Field(default_factory=list)
    suggestions: list[str] = Field(default_factory=list)
    confidence: float = Field(description="How confident the reviewer is (0-1)")


class WorkerReport(BaseModel):
    """What a worker reports back."""
    status: str = Field(description="completed, failed, or blocked")
    confidence: float = Field(description="Self-evaluated confidence (0-1)")
    summary: str = Field(description="What was done")
    artifacts: dict[str, Any] = Field(default_factory=dict)
    blocker_reason: str | None = Field(default=None)


class LeadDecision(BaseModel):
    """A domain lead's decision about what to do next."""
    action: str = Field(description="assign_next, replan, escalate, or wait")
    task_id: str | None = Field(default=None)
    reasoning: str = Field(default="")


# ── Planner ────────────────────────────────────────────────────────────────────

PLANNER_SYSTEM_PROMPT = """You are a Strategic Planner for a software engineering agent system.

Your role is to UNDERSTAND the goal and PRODUCE a task execution plan. You almost never write code.

Workflow:
1. Analyze the goal and the repository structure
2. Identify the architecture, constraints, and key decisions
3. Break the goal into atomic tasks
4. Assign each task a domain (design, backend, frontend, testing, infra, docs, security, performance)
5. Assign difficulty: trivial, easy, medium, hard, extreme
6. Define dependencies between tasks (which tasks must complete before others)
7. Group tasks into parallel execution waves

IMPORTANT RULES:
- Each task should be ATOMIC — one clear deliverable
- Tasks should NOT overlap in scope
- Identify risks explicitly
- Prefer small, focused tasks over large ones
- Assign the appropriate difficulty level honestly

Output a structured plan with task definitions and dependency graph."""


async def run_planner(state: OrchestratorState, registry: ModelRegistry) -> dict[str, Any]:
    """Strategic Planner node: inspects repo, produces task DAG."""
    model = registry.get_planner_model()
    model_with_structure = model.with_structured_output(PlanOutput)

    goal = state.get("goal", "")
    repo_info = _inspect_repository(state.get("global_memory", GlobalMemory()))

    prompt = f"""
Goal: {goal}

Repository summary:
{repo_info}

Existing architecture decisions:
{state.get('global_memory', GlobalMemory()).architecture_decisions}

Produce a complete execution plan. Each task must be atomic, with clear domain and difficulty.
"""

    response: PlanOutput = await model_with_structure.ainvoke([
        SystemMessage(content=PLANNER_SYSTEM_PROMPT),
        HumanMessage(content=prompt),
    ])

    # Build the TaskDAG
    dag = TaskDAG()
    now = _now_iso()
    for task in response.tasks:
        if not task.id:
            task.id = f"task-{uuid.uuid4().hex[:8]}"
        task.status = TaskStatus.PLANNED
        task.created_at = now
        task.updated_at = now
        dag.tasks[task.id] = task
    dag.edges = response.dependency_map

    # Build global memory
    global_memory = GlobalMemory(
        goal=response.goal_summary,
        architecture_decisions=[response.architecture_notes],
        constraints=response.constraints,
        key_decisions=response.risks,
        repository_summary=repo_info,
    )

    return {
        "task_dag": dag,
        "global_memory": global_memory,
        "current_phase": "executing",
        "dashboard_summary": (
            f"Plan created: {len(response.tasks)} tasks across "
            f"{len(response.execution_order)} waves. "
            f"Risks: {', '.join(response.risks[:3])}"
        ),
    }


def _inspect_repository(global_memory: GlobalMemory) -> str:
    """Lightweight repo inspection for the planner."""
    cwd = pathlib.Path.cwd()
    entries: list[str] = []
    try:
        for p in sorted(cwd.iterdir()):
            if p.name.startswith(".") and p.name not in (".gitignore",):
                continue
            prefix = "[D]" if p.is_dir() else "[F]"
            entries.append(f"  {prefix} {p.name}")
    except Exception:
        entries.append("  (unable to list directory)")

    repo_tree = "\n".join(entries[:60])
    return f"Working directory: {cwd}\nTop-level contents:\n{repo_tree}"


# ── Domain Lead ────────────────────────────────────────────────────────────────

LEAD_SYSTEM_PROMPT = """You are a Domain Lead for a software engineering agent system.

You manage work for a specific domain (e.g. backend, frontend, testing).

Your responsibilities:
1. Review the task DAG for your domain's tasks
2. Decide which tasks to assign next (considering dependencies and backpressure)
3. Monitor worker progress
4. Detect when workers are stuck
5. Escalate blocked tasks to the planner or for human review

You should NOT write code. You coordinate work, not implement it."""


async def run_lead(
    state: OrchestratorState,
    domain: TaskDomain,
    registry: ModelRegistry,
) -> dict[str, Any]:
    """Domain Lead node: manages a domain's tasks, assigns to workers."""
    model = registry.get_lead_model(domain)

    dag: TaskDAG = state.get("task_dag", TaskDAG())
    domain_tasks = {
        tid: t for tid, t in dag.tasks.items()
        if t.domain == domain and t.status in (
            TaskStatus.PLANNED, TaskStatus.READY, TaskStatus.FAILED, TaskStatus.BLOCKED
        )
    }

    if not domain_tasks:
        return {}

    ready = dag.get_ready_tasks()
    domain_ready = [t for t in ready if t.domain == domain]

    bp: BackpressureSignals = state.get("backpressure", BackpressureSignals())
    if not domain_ready or bp.should_pause_workers():
        return {}

    # Assign the first ready task (could use priority-based selection)
    task_to_assign = domain_ready[0]
    task_to_assign.status = TaskStatus.ASSIGNED
    task_to_assign.updated_at = _now_iso()
    dag.tasks[task_to_assign.id] = task_to_assign

    return {
        "task_dag": dag,
        "dashboard_summary": f"Lead [{domain.value}] assigned task: {task_to_assign.id}",
    }


# ── Worker ─────────────────────────────────────────────────────────────────────

WORKER_SYSTEM_PROMPT = """You are a Software Engineering Worker agent.

You receive ONE atomic task and execute it completely. You have access to:
- File system tools: read, write, edit files
- Code search tools: find patterns, symbols
- Shell commands: run tests, lint, git operations

RULES:
1. Complete exactly ONE task — no more, no less
2. Report status: completed, failed, or blocked
3. Self-evaluate confidence (0-1)
4. If blocked, explain why clearly
5. Keep changes minimal and focused
6. Follow existing code conventions

After completing, report your work with:
- What you did (summary)
- Files modified
- Confidence score
- Any concerns"""


def _build_worker_tools(workspace_path: str) -> list:
    """Build the tool set for a worker agent."""

    ws = pathlib.Path(workspace_path)

    @tool
    def read_file(path: str) -> str:
        """Read the contents of a file at the given path (relative to workspace)."""
        full_path = (ws / path).resolve()
        if not str(full_path).startswith(str(ws.resolve())):
            return "Error: path escapes workspace"
        try:
            return full_path.read_text(encoding="utf-8")
        except Exception as e:
            return f"Error reading file: {e}"

    @tool
    def write_file(path: str, content: str) -> str:
        """Write content to a file (creates if not exists, overwrites if exists)."""
        full_path = (ws / path).resolve()
        if not str(full_path).startswith(str(ws.resolve())):
            return "Error: path escapes workspace"
        try:
            full_path.parent.mkdir(parents=True, exist_ok=True)
            full_path.write_text(content, encoding="utf-8")
            return f"Wrote {len(content)} bytes to {path}"
        except Exception as e:
            return f"Error writing file: {e}"

    @tool
    def edit_file(path: str, old_string: str, new_string: str) -> str:
        """Replace old_string with new_string in a file. Must match exactly once."""
        full_path = (ws / path).resolve()
        if not str(full_path).startswith(str(ws.resolve())):
            return "Error: path escapes workspace"
        try:
            content = full_path.read_text(encoding="utf-8")
            count = content.count(old_string)
            if count == 0:
                return "Error: old_string not found in file"
            if count > 1:
                return f"Error: old_string found {count} times. Provide more context."
            content = content.replace(old_string, new_string)
            full_path.write_text(content, encoding="utf-8")
            return f"Replaced 1 occurrence in {path}"
        except Exception as e:
            return f"Error editing file: {e}"

    @tool
    def list_directory(path: str = ".") -> str:
        """List contents of a directory relative to workspace."""
        full_path = (ws / path).resolve()
        if not str(full_path).startswith(str(ws.resolve())):
            return "Error: path escapes workspace"
        try:
            entries = []
            for p in sorted(full_path.iterdir()):
                prefix = "[D]" if p.is_dir() else "[F]"
                entries.append(f"  {prefix} {p.name}")
            return "\n".join(entries) or "(empty)"
        except Exception as e:
            return f"Error listing directory: {e}"

    @tool
    def search_code(pattern: str) -> str:
        """Search for a regex pattern in all source files (uses grep)."""
        import subprocess
        try:
            result = subprocess.run(
                ["rg", "--line-number", "--max-count", "20", pattern, str(ws)],
                capture_output=True, text=True, timeout=30,
            )
            output = result.stdout.strip()
            return output[:4000] if output else "No matches found"
        except FileNotFoundError:
            return "Error: 'rg' (ripgrep) not available"
        except Exception as e:
            return f"Error searching: {e}"

    @tool
    def run_command(cmd: str) -> str:
        """Run a shell command in the workspace directory."""
        import subprocess
        import platform
        try:
            shell_flag = True if platform.system() == "Windows" else False
            result = subprocess.run(
                cmd, capture_output=True, text=True, timeout=60,
                cwd=str(ws), shell=shell_flag,
            )
            output = result.stdout.strip()[:4000]
            if result.stderr:
                output += "\n[stderr]\n" + result.stderr.strip()[:2000]
            return output or "(no output)"
        except subprocess.TimeoutExpired:
            return "Error: command timed out (60s)"
        except Exception as e:
            return f"Error running command: {e}"

    return [read_file, write_file, edit_file, list_directory, search_code, run_command]


async def run_worker(
    task: Task,
    workspace_path: str,
    registry: ModelRegistry,
) -> WorkerReport:
    """Execute a single atomic task using a worker agent."""
    model = registry.get_worker_model(task.difficulty)
    tools = _build_worker_tools(workspace_path)

    agent = create_agent(
        model=model,
        tools=tools,
        system_prompt=WORKER_SYSTEM_PROMPT,
    )

    instruction = f"""
TASK: {task.id}
Domain: {task.domain.value}
Difficulty: {task.difficulty.value}
Description: {task.description}

Complete this task. Report your results with status, confidence, summary, and any artifacts.
If you cannot proceed, report as blocked with a clear reason.
"""

    try:
        result = await agent.ainvoke(
            {"messages": [HumanMessage(content=instruction)]},
        )
        messages_content = result.get("messages", [])
        last_msg = messages_content[-1].content if messages_content else ""

        # Parse the worker's self-report
        model_with_structure = registry.get_planner_model().with_structured_output(WorkerReport)
        report: WorkerReport = await model_with_structure.ainvoke([
            SystemMessage(content="Extract the worker's final report from this conversation."),
            HumanMessage(content=f"Worker conversation result:\n\n{last_msg}"),
        ])
        return report

    except Exception as e:
        logger.exception("Worker %s failed", task.id)
        return WorkerReport(
            status="failed",
            confidence=0.0,
            summary=f"Exception: {e}",
            blocker_reason=str(e),
        )


# ── Reviewer ───────────────────────────────────────────────────────────────────

REVIEWER_SYSTEM_PROMPT = """You are a Code Reviewer for a software engineering agent system.

You review the output of worker agents and decide whether to accept, request revisions, or escalate.

Your review criteria:
1. Correctness — does the implementation meet the task requirements?
2. Architecture — does it follow established patterns and conventions?
3. Consistency — is it consistent with the existing codebase?
4. Security — are there any security concerns?
5. Style — does it follow code conventions?
6. Completeness — are edge cases handled?
7. Regression risk — could this break existing functionality?

Output:
- PASS: The work is acceptable as-is
- REVISE: Specific changes needed (provide actionable feedback)
- ESCALATE: Major issues, needs planner or human attention"""


async def run_reviewer(state: ReviewerState, registry: ModelRegistry) -> dict[str, Any]:
    """Reviewer node: reviews worker output and produces verdict."""
    model = registry.get_reviewer_model()
    model_with_structure = model.with_structured_output(ReviewOutput)

    task = state.get("task")
    messages = state.get("messages", [])

    prompt = f"""
Task: {task.id} — {task.description} [{task.domain.value}, {task.difficulty.value}]

Worker output to review:
{json.dumps(state.get('worker_output', {}), indent=2)}

Review the work and provide:
1. Verdict: PASS, REVISE, or ESCALATE
2. Detailed feedback
3. Any concerns or suggestions
"""

    response: ReviewOutput = await model_with_structure.ainvoke([
        SystemMessage(content=REVIEWER_SYSTEM_PROMPT),
        HumanMessage(content=prompt),
    ])

    return {
        "verdict": response.verdict,
        "feedback": response.feedback,
    }


# ── Stuck Detection ────────────────────────────────────────────────────────────

async def detect_stuck(
    task: Task,
    existing_signals: StuckSignals | None,
    worker_report: WorkerReport,
) -> StuckSignals:
    """Analyze worker output for stuck signals."""
    signals = existing_signals or StuckSignals()

    if worker_report.status == "failed":
        signals.tool_failure_count += 1

    if worker_report.confidence is not None and worker_report.confidence < 0.3:
        signals.review_rejection_streak += 1

    if worker_report.blocker_reason and "dependency" in worker_report.blocker_reason.lower():
        signals.dependency_unavailable = True

    return signals


# ── Steering ───────────────────────────────────────────────────────────────────

async def process_steering(
    state: OrchestratorState,
) -> dict[str, Any]:
    """Process any pending steering commands from human or AI."""
    commands: list[SteeringCommand] = state.get("pending_steering", [])
    if not commands:
        return {}

    dag: TaskDAG = state.get("task_dag", TaskDAG())
    bp: BackpressureSignals = state.get("backpressure", BackpressureSignals())

    for cmd in commands:
        match cmd.action:
            case SteeringAction.PAUSE_PLANNER:
                bp.planner_paused = True
            case SteeringAction.RESUME_PLANNER:
                bp.planner_paused = False
            case SteeringAction.CANCEL_TASK:
                if cmd.target_task_id and cmd.target_task_id in dag.tasks:
                    dag.tasks[cmd.target_task_id].status = TaskStatus.FAILED
            case SteeringAction.RETRY_TASK:
                if cmd.target_task_id and cmd.target_task_id in dag.tasks:
                    task = dag.tasks[cmd.target_task_id]
                    task.status = TaskStatus.READY
                    task.retry_count = 0
                    task.review_count = 0
                    task.review_feedback = None
            case SteeringAction.CHANGE_MODEL:
                if cmd.target_task_id and cmd.target_task_id in dag.tasks:
                    dag.tasks[cmd.target_task_id].assigned_model = cmd.payload.get("model")
            case SteeringAction.PRIORITIZE:
                if cmd.target_task_id and cmd.target_task_id in dag.tasks:
                    dag.tasks[cmd.target_task_id].status = TaskStatus.READY
            case SteeringAction.REPLAN:
                dag.tasks.clear()
                dag.edges.clear()
                return {
                    "task_dag": dag,
                    "backpressure": bp,
                    "pending_steering": [],
                    "current_phase": "planning",
                    "dashboard_summary": "Replan requested. Starting fresh planning phase.",
                }

    return {
        "backpressure": bp,
        "task_dag": dag,
        "pending_steering": [],
        "dashboard_summary": f"Processed {len(commands)} steering commands",
    }
