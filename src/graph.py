"""
Orchestration StateGraph: the main graph that coordinates planning, execution,
review, and human-in-the-loop steering.

Architecture:
    START → steering_check → [planner | lead_router]
    lead_router → fan_out_workers (Send) → worker_node × N
    worker_node → review_conveyor → [PASS → done | REVISE → worker | ESCALATE → human_review]
    human_review → [continue | replan]
    done → [all_complete → END | loop_back → lead_router]

Key LangGraph features used:
  - StateGraph with TypedDict state
  - add_conditional_edges for dynamic routing
  - Send for parallel worker fan-out
  - interrupt() for human-in-the-loop
  - Command for state updates + routing
  - MemorySaver for checkpointing / persistence
"""

from __future__ import annotations

import asyncio
import logging
from typing import Literal

from langgraph.checkpoint.memory import MemorySaver
from langgraph.constants import END, START
from langgraph.graph import StateGraph
from langgraph.types import Command, Send, interrupt

from src.agents import (
    detect_stuck,
    process_steering,
    run_lead,
    run_planner,
    run_reviewer,
    run_worker,
)
from src.backpressure import BackpressureController
from src.model_registry import ModelRegistry
from src.state import (
    BackpressureSignals,
    GlobalMemory,
    OrchestratorState,
    SteeringAction,
    SteeringCommand,
    StuckSignals,
    Task,
    TaskDAG,
    TaskDomain,
    TaskStatus,
)

logger = logging.getLogger(__name__)


# ── Node Implementations ──────────────────────────────────────────────────────


async def steering_check_node(state: OrchestratorState) -> dict[str, Any]:
    """First node: check for pending steering commands and handle phase routing."""
    pending = state.get("pending_steering", [])
    if pending:
        return await process_steering(state)

    phase = state.get("current_phase", "planning")
    if phase == "done":
        return {"dashboard_summary": "All tasks complete."}

    return {}


async def planner_node(state: OrchestratorState) -> dict[str, Any]:
    """Strategic planner: decomposes goal into task DAG."""
    registry = ModelRegistry()
    bp = BackpressureController(config=state.get("backpressure", BackpressureSignals()))

    if not bp.can_enqueue_planner():
        reason = "Planner throttled"
        if bp.config.review_rejection_rate > bp.config.max_review_rejection_rate:
            reason = "Review rejection rate too high"
        elif bp.config.current_review_load >= bp.config.review_queue_capacity:
            reason = "Review queue full"
        return {
            "dashboard_summary": f"Planner paused: {reason}",
            "backpressure": bp.config,
        }

    try:
        result = await run_planner(state, registry)
    except Exception as e:
        logger.exception("Planner failed")
        return {
            "dashboard_summary": f"Planner failed: {e}",
            "current_phase": "planning",
        }

    dag: TaskDAG = result.get("task_dag", TaskDAG())
    for task in dag.tasks.values():
        bp.report_task_status(task.id, TaskStatus.NEW, TaskStatus.PLANNED)
    bp.update_signals()

    result["backpressure"] = bp.config
    return result


async def lead_router_node(state: OrchestratorState) -> dict[str, Any]:
    """Domain Lead router: for each domain, run the lead to assign ready tasks."""
    registry = ModelRegistry()
    dag: TaskDAG = state.get("task_dag", TaskDAG())
    bp = BackpressureController(config=state.get("backpressure", BackpressureSignals()))

    if not bp.can_enqueue_worker():
        bp.update_signals()
        return {
            "backpressure": bp.config,
            "dashboard_summary": "Worker spawning paused due to backpressure.",
        }

    domains_with_tasks: set[TaskDomain] = set()
    for task in dag.tasks.values():
        if task.status in (TaskStatus.PLANNED, TaskStatus.READY, TaskStatus.FAILED):
            domains_with_tasks.add(task.domain)

    for domain in domains_with_tasks:
        try:
            lead_result = await run_lead(state, domain, registry)
            if lead_result:
                state.update(lead_result)  # type: ignore[misc]
        except Exception as e:
            logger.exception("Lead %s failed", domain.value)

    bp.update_signals()
    return {"backpressure": bp.config}


def fan_out_workers(state: OrchestratorState) -> list[Send]:
    """Conditional edge function: fan out to workers for each ASSIGNED task."""
    dag: TaskDAG = state.get("task_dag", TaskDAG())
    bp_state = state.get("backpressure", BackpressureSignals())

    assigned = [
        (tid, task) for tid, task in dag.tasks.items()
        if task.status == TaskStatus.ASSIGNED
    ]

    sends: list[Send] = []
    for tid, task in assigned[:bp_state.worker_queue_capacity]:
        sends.append(Send("worker_node", {"task_id": tid}))
    return sends


async def worker_node(state: OrchestratorState) -> dict[str, Any]:
    """Worker execution node: runs one task."""
    registry = ModelRegistry()
    dag: TaskDAG = state.get("task_dag", TaskDAG())
    bp = BackpressureController(config=state.get("backpressure", BackpressureSignals()))

    task_id = state.get("task_id", "")
    task = dag.tasks.get(task_id)
    if not task:
        return {}

    task.status = TaskStatus.WORKING
    task.updated_at = _now_iso()
    dag.tasks[task_id] = task

    workspace_path = state.get("workspace_path", str(__import__("pathlib").Path.cwd()))

    bp.report_task_status(task_id, TaskStatus.ASSIGNED, TaskStatus.WORKING)

    try:
        report = await run_worker(task, workspace_path, registry)
    except Exception as e:
        logger.exception("Worker %s crashed", task_id)
        task.status = TaskStatus.FAILED
        task.error_message = str(e)
        task.updated_at = _now_iso()
        dag.tasks[task_id] = task
        bp.report_task_status(task_id, TaskStatus.WORKING, TaskStatus.FAILED)
        bp.update_signals()
        return {"task_dag": dag, "backpressure": bp.config}

    task.confidence = report.confidence
    task.updated_at = _now_iso()

    if report.status == "completed":
        task.status = TaskStatus.REVIEW
        task.artifacts = report.artifacts
    elif report.status == "blocked":
        task.status = TaskStatus.BLOCKED
        task.error_message = report.blocker_reason or "Unknown blocker"
    else:
        task.status = TaskStatus.FAILED
        task.error_message = report.summary

    dag.tasks[task_id] = task

    # Stuck detection
    stuck = state.get("stuck_signals", {}).get(task_id)
    stuck = await detect_stuck(task, stuck, report)
    if stuck.is_stuck():
        task.status = TaskStatus.REPLAN
        dag.tasks[task_id] = task

    bp.report_task_status(task_id, TaskStatus.WORKING, task.status)
    bp.update_signals()

    return {
        "task_dag": dag,
        "backpressure": bp.config,
        "stuck_signals": {**state.get("stuck_signals", {}), task_id: stuck},
        "worker_results": [{
            "task_id": task_id,
            "confidence": report.confidence,
            "summary": report.summary,
        }],
        "dashboard_summary": f"Worker [{task_id}]: {report.status} (confidence: {report.confidence})",
    }


def route_after_worker(state: OrchestratorState) -> str:
    """After worker execution: determine next step based on task status."""
    dag: TaskDAG = state.get("task_dag", TaskDAG())
    task_id = state.get("task_id", "")
    task = dag.tasks.get(task_id)

    if not task:
        return "lead_router"

    match task.status:
        case TaskStatus.REVIEW:
            return "reviewer_node"
        case TaskStatus.FAILED:
            if task.retry_count < task.max_retries:
                return "lead_router"
            return "human_review_node"
        case TaskStatus.BLOCKED:
            return "human_review_node"
        case TaskStatus.REPLAN:
            return "planner_node"
        case _:
            return "lead_router"


async def reviewer_node(state: OrchestratorState) -> dict[str, Any]:
    """Reviewer node: evaluates worker output."""
    registry = ModelRegistry()
    dag: TaskDAG = state.get("task_dag", TaskDAG())
    bp = BackpressureController(config=state.get("backpressure", BackpressureSignals()))

    if not bp.can_enqueue_review():
        bp.update_signals()
        return {"backpressure": bp.config}

    task_id = state.get("task_id", "")
    task = dag.tasks.get(task_id)
    if not task:
        return {}

    result = await run_reviewer(
        {"task": task, "messages": state.get("messages", [])},
        registry,
    )

    verdict = result.get("verdict", "ESCALATE")
    feedback = result.get("feedback", "")

    task.review_count += 1
    task.review_feedback = feedback
    task.updated_at = _now_iso()

    if verdict == "PASS":
        task.status = TaskStatus.DONE
        bp.report_task_status(task_id, TaskStatus.REVIEW, TaskStatus.DONE)
    elif verdict == "REVISE":
        task.status = TaskStatus.READY
        task.retry_count += 1
        bp.report_task_status(task_id, TaskStatus.REVIEW, TaskStatus.REVIEW)
    else:  # ESCALATE
        task.status = TaskStatus.FAILED
        bp.report_task_status(task_id, TaskStatus.REVIEW, TaskStatus.FAILED)

    dag.tasks[task_id] = task
    bp.update_signals()

    return {
        "task_dag": dag,
        "backpressure": bp.config,
        "dashboard_summary": f"Review [{task_id}]: {verdict}",
    }


def route_after_review(state: OrchestratorState) -> str:
    """After review: route based on verdict."""
    dag: TaskDAG = state.get("task_dag", TaskDAG())
    task_id = state.get("task_id", "")
    task = dag.tasks.get(task_id)
    if not task:
        return "lead_router"

    match task.status:
        case TaskStatus.DONE:
            return "done_node"
        case TaskStatus.READY:
            if task.retry_count >= task.max_retries:
                return "human_review_node"
            return "lead_router"
        case TaskStatus.FAILED:
            return "human_review_node"
        case _:
            return "lead_router"


async def human_review_node(state: OrchestratorState) -> dict[str, Any]:
    """Human-in-the-loop node: pauses for human decision."""
    dag: TaskDAG = state.get("task_dag", TaskDAG())
    task_id = state.get("task_id", "")
    task = dag.tasks.get(task_id)

    prompt_data = {
        "task_id": task_id,
        "task_description": task.description if task else "Unknown",
        "task_status": task.status.value if task else "Unknown",
        "review_feedback": task.review_feedback if task else "",
        "error_message": task.error_message if task else "",
        "available_actions": [
            "retry — send back to worker",
            "cancel — mark as failed and continue",
            "replan — force full replanning",
            "edit — provide guidance and retry",
        ],
    }

    human_decision = interrupt(prompt_data)

    match human_decision.get("action", ""):
        case "retry":
            if task:
                task.status = TaskStatus.READY
                task.retry_count = 0
                dag.tasks[task_id] = task
            return {"task_dag": dag, "dashboard_summary": f"Human: retry {task_id}"}
        case "cancel":
            if task:
                task.status = TaskStatus.FAILED
                dag.tasks[task_id] = task
            return {"task_dag": dag, "dashboard_summary": f"Human: cancelled {task_id}"}
        case "replan":
            return {
                "current_phase": "planning",
                "pending_steering": [SteeringCommand(action=SteeringAction.REPLAN)],
                "dashboard_summary": "Human requested replan",
            }
        case "edit":
            if task:
                task.review_feedback = human_decision.get("feedback", task.review_feedback or "")
                task.status = TaskStatus.READY
                task.retry_count = 0
                dag.tasks[task_id] = task
            return {"task_dag": dag, "dashboard_summary": f"Human: edited {task_id}"}
        case _:
            return {"dashboard_summary": f"Human: no action for {task_id}"}


async def done_node(state: OrchestratorState) -> dict[str, Any]:
    """Check if all tasks are done. If so, route to END."""
    dag: TaskDAG = state.get("task_dag", TaskDAG())
    done_count = sum(1 for t in dag.tasks.values() if t.status == TaskStatus.DONE)
    total = len(dag.tasks) or 1
    return {
        "dashboard_summary": f"Progress: {done_count}/{total} tasks done",
    }


def route_after_human(state: OrchestratorState) -> str:
    """After human input, check if we need to replan or continue."""
    phase = state.get("current_phase", "executing")
    if phase == "planning":
        return "planner_node"
    return "lead_router"


# ── Graph Construction ────────────────────────────────────────────────────────


def _now_iso() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat()


def build_orchestration_graph() -> StateGraph:
    """Build and compile the hierarchical orchestration StateGraph."""

    graph = StateGraph(OrchestratorState)

    # ── Add nodes ──
    graph.add_node("steering_check", steering_check_node)
    graph.add_node("planner_node", planner_node)
    graph.add_node("lead_router", lead_router_node)
    graph.add_node("worker_node", worker_node)
    graph.add_node("reviewer_node", reviewer_node)
    graph.add_node("human_review_node", human_review_node)
    graph.add_node("done_node", done_node)

    # ── Add edges ──
    graph.add_edge(START, "steering_check")

    # Phase routing: planning vs executing
    graph.add_conditional_edges(
        "steering_check",
        lambda s: "planner_node" if s.get("current_phase") == "planning" else "lead_router",
        {"planner_node": "planner_node", "lead_router": "lead_router"},
    )

    # Planner → lead router
    graph.add_edge("planner_node", "lead_router")

    # Lead router → fan out to workers
    graph.add_conditional_edges(
        "lead_router",
        fan_out_workers,
    )

    # Worker → routing decision
    graph.add_conditional_edges(
        "worker_node",
        route_after_worker,
        {
            "reviewer_node": "reviewer_node",
            "lead_router": "lead_router",
            "human_review_node": "human_review_node",
            "planner_node": "planner_node",
        },
    )

    # Reviewer → routing decision
    graph.add_conditional_edges(
        "reviewer_node",
        route_after_review,
        {
            "done_node": "done_node",
            "lead_router": "lead_router",
            "human_review_node": "human_review_node",
        },
    )

    # Human review → routing decision
    graph.add_conditional_edges(
        "human_review_node",
        route_after_human,
        {"planner_node": "planner_node", "lead_router": "lead_router"},
    )

    # Done → check if complete or loop back
    graph.add_conditional_edges(
        "done_node",
        lambda s: (
            END
            if s.get("task_dag", TaskDAG()).all_done()
            else "lead_router"
        ),
        {"lead_router": "lead_router", END: END},
    )

    return graph


def compile_graph(checkpointer: MemorySaver | None = None):
    """Compile the graph with an optional checkpointer for persistence."""
    graph = build_orchestration_graph()

    if checkpointer is None:
        checkpointer = MemorySaver()

    return graph.compile(checkpointer=checkpointer)
