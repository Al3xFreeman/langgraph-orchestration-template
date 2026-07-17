"""
Core state definitions for the hierarchical agent orchestration system.

Task lifecycle: NEW -> PLANNED -> READY -> ASSIGNED -> WORKING -> REVIEW -> DONE
                                                          ↓
                                                       FAILED -> REPLAN
"""

from __future__ import annotations

from enum import Enum
from typing import Annotated, Any, Literal

import operator
from pydantic import BaseModel, Field
from typing_extensions import TypedDict


# ── Task States ────────────────────────────────────────────────────────────────

class TaskStatus(str, Enum):
    """Every task has exactly one state. No ambiguity."""
    NEW = "new"
    PLANNED = "planned"      # Planner has decomposed and added to the DAG
    READY = "ready"          # Dependencies satisfied, ready for a worker
    ASSIGNED = "assigned"    # Claimed by a specific worker
    WORKING = "working"      # Worker is executing
    REVIEW = "review"        # Awaiting reviewer
    DONE = "done"
    FAILED = "failed"
    BLOCKED = "blocked"      # Cannot proceed, needs human or planner attention
    REPLAN = "replan"        # Needs replanning due to changed assumptions


class TaskDifficulty(str, Enum):
    TRIVIAL = "trivial"       # Fix typo, rename variable
    EASY = "easy"             # Simple implementation
    MEDIUM = "medium"         # Feature work, refactoring
    HARD = "hard"             # Architecture changes, complex logic
    EXTREME = "extreme"       # System redesign


class TaskDomain(str, Enum):
    """Domains that leads can specialize in."""
    PLANNING = "planning"
    DESIGN = "design"
    BACKEND = "backend"
    FRONTEND = "frontend"
    TESTING = "testing"
    INFRA = "infra"
    DOCS = "docs"
    SECURITY = "security"
    PERFORMANCE = "performance"


class Task(BaseModel):
    """A single atomic unit of work."""
    id: str
    domain: TaskDomain
    description: str
    difficulty: TaskDifficulty = TaskDifficulty.MEDIUM
    status: TaskStatus = TaskStatus.NEW
    assigned_model: str | None = None       # e.g. "openai:gpt-5.5-mini"
    assigned_worker: str | None = None       # Worker node identifier
    depends_on: list[str] = Field(default_factory=list)  # Task IDs this depends on
    estimated_tokens: int = 0
    actual_tokens: int = 0
    retry_count: int = 0
    max_retries: int = 3
    confidence: float | None = None          # Worker self-evaluation (0-1)
    review_feedback: str | None = None       # Reviewer feedback if rejected
    review_count: int = 0
    artifacts: dict[str, Any] = Field(default_factory=dict)
    error_message: str | None = None
    created_at: str | None = None
    updated_at: str | None = None


class TaskDAG(BaseModel):
    """The execution DAG: tasks and their dependency edges."""
    tasks: dict[str, Task] = Field(default_factory=dict)
    edges: dict[str, list[str]] = Field(default_factory=dict)  # task_id -> [depends_on_ids]

    def get_ready_tasks(self) -> list[Task]:
        """Tasks where all dependencies are DONE."""
        ready: list[Task] = []
        for task in self.tasks.values():
            if task.status != TaskStatus.PLANNED:
                continue
            deps_done = all(
                self.tasks[dep].status == TaskStatus.DONE
                for dep in self.edges.get(task.id, [])
            )
            if deps_done:
                ready.append(task)
        return ready

    def all_done(self) -> bool:
        return all(
            t.status == TaskStatus.DONE
            for t in self.tasks.values()
        )


# ── Backpressure Signals ──────────────────────────────────────────────────────

class BackpressureSignals(BaseModel):
    """Signals used for adaptive flow control."""
    planner_capacity: int = 1          # Max tasks planner can produce at once
    lead_queue_capacity: int = 3        # Max tasks per lead queue
    worker_queue_capacity: int = 10     # Max tasks in the worker pool
    review_queue_capacity: int = 2      # Max tasks awaiting review

    current_planner_load: int = 0
    current_lead_load: int = 0
    current_worker_load: int = 0
    current_review_load: int = 0

    planner_paused: bool = False
    decomposition_paused: bool = False
    worker_spawning_paused: bool = False

    # Adaptive thresholds
    review_queue_latency: float = 0.0    # seconds
    worker_failure_rate: float = 0.0     # proportion
    review_rejection_rate: float = 0.0   # proportion
    max_review_queue_latency: float = 60.0
    max_worker_failure_rate: float = 0.3
    max_review_rejection_rate: float = 0.5

    def should_throttle_planner(self) -> bool:
        """Planner pauses if downstream queues are saturated."""
        return (
            self.current_review_load >= self.review_queue_capacity
            or self.review_rejection_rate > self.max_review_rejection_rate
        )

    def should_pause_decomposition(self) -> bool:
        """Pause creating new tasks if review is backlogged."""
        return self.current_review_load >= self.review_queue_capacity

    def should_pause_workers(self) -> bool:
        """Pause spawning new workers if failure rate is too high."""
        return self.worker_failure_rate > self.max_worker_failure_rate


# ── Steering Commands ─────────────────────────────────────────────────────────

class SteeringAction(str, Enum):
    NOOP = "noop"
    PAUSE_PLANNER = "pause_planner"
    RESUME_PLANNER = "resume_planner"
    PRIORITIZE = "prioritize"       # Reprioritize specific tasks
    REPLAN = "replan"               # Force replanning
    MERGE_TASKS = "merge_tasks"
    SPLIT_TASK = "split_task"
    RETRY_TASK = "retry_task"
    CANCEL_TASK = "cancel_task"
    CHANGE_MODEL = "change_model"   # Route a task to a different model
    INCREASE_REVIEW_QUALITY = "increase_review_quality"
    SWITCH_STRATEGY = "switch_strategy"


class SteeringCommand(BaseModel):
    """Human or AI steering input."""
    action: SteeringAction
    target_task_id: str | None = None
    target_domain: TaskDomain | None = None
    payload: dict[str, Any] = Field(default_factory=dict)


# ── Stuck Detection ───────────────────────────────────────────────────────────

class StuckSignals(BaseModel):
    """Signals that indicate a worker (or the system) is stuck."""
    repeated_identical_failures: int = 0
    no_git_diff_count: int = 0
    tiny_diff_repeatedly: int = 0
    review_rejection_streak: int = 0
    execution_time_seconds: float = 0.0
    tool_failure_count: int = 0
    dependency_unavailable: bool = False
    max_identical_failures: int = 3
    max_no_diff: int = 5
    max_tiny_diff: int = 5
    max_rejection_streak: int = 3
    max_execution_time: float = 300.0
    max_tool_failures: int = 5

    def is_stuck(self) -> bool:
        signals_fired = 0
        if self.repeated_identical_failures >= self.max_identical_failures:
            signals_fired += 1
        if self.no_git_diff_count >= self.max_no_diff:
            signals_fired += 1
        if self.tiny_diff_repeatedly >= self.max_tiny_diff:
            signals_fired += 1
        if self.review_rejection_streak >= self.max_rejection_streak:
            signals_fired += 1
        if self.execution_time_seconds > self.max_execution_time:
            signals_fired += 1
        if self.tool_failure_count >= self.max_tool_failures:
            signals_fired += 1
        if self.dependency_unavailable:
            signals_fired += 1
        return signals_fired >= 2  # At least two signals for STUCK


# ── Memory Layers ─────────────────────────────────────────────────────────────

class GlobalMemory(BaseModel):
    """Architecture, requirements, constraints, decisions."""
    goal: str = ""
    architecture_decisions: list[str] = Field(default_factory=list)
    constraints: list[str] = Field(default_factory=list)
    key_decisions: list[str] = Field(default_factory=list)
    repository_summary: str = ""


class DomainMemory(BaseModel):
    """Decisions specific to a domain (backend, frontend, etc.)."""
    domain: TaskDomain
    decisions: list[str] = Field(default_factory=list)
    strategy: str = ""
    conventions: list[str] = Field(default_factory=list)


# ── Orchestrator State (the main graph state) ─────────────────────────────────

class OrchestratorState(TypedDict):
    """Top-level state for the hierarchical orchestration graph."""
    # ── Messages (for LangChain agent compatibility) ──
    messages: Annotated[list[Any], operator.add]

    # ── Goal & Planning ──
    goal: str
    global_memory: GlobalMemory
    task_dag: TaskDAG

    # ── Task Queues (backpressure-managed) ──
    backpressure: BackpressureSignals

    # ── Domain Memories ──
    domain_memories: dict[str, DomainMemory]

    # ── Steering ──
    pending_steering: list[SteeringCommand]
    human_interrupt_request: str | None
    human_interrupt_id: str | None

    # ── Stuck Detection ──
    stuck_signals: dict[str, StuckSignals]   # task_id -> stuck signals

    # ── Work Results ──
    worker_results: Annotated[list[dict[str, Any]], operator.add]

    # ── Summary for user display ──
    dashboard_summary: str
    current_phase: str  # "planning" | "executing" | "reviewing" | "steering" | "done"
    workspace_path: str


# ── Worker Subgraph State ─────────────────────────────────────────────────────

class WorkerState(TypedDict):
    """State for an individual worker execution."""
    messages: Annotated[list[Any], operator.add]
    task: Task
    workspace_path: str
    result: dict[str, Any] | None
    confidence: float


# ── Reviewer Subgraph State ────────────────────────────────────────────────────

class ReviewerState(TypedDict):
    """State for the reviewer execution."""
    messages: Annotated[list[Any], operator.add]
    task: Task
    verdict: Literal["PASS", "REVISE", "ESCALATE"] | None
    feedback: str
