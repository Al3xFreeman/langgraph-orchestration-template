"""
Backpressure controller: prevents the system from being overwhelmed.

Every queue has capacity limits. When downstream queues are saturated,
upstream producers are throttled — exactly like TCP flow control.

The controller monitors:
  - Queue depths at each tier
  - Review latency
  - Worker failure rates
  - Review rejection rates

And produces signals that the orchestrator uses to:
  - Pause/resume the planner
  - Limit worker spawning
  - Hold task decomposition
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field

from src.state import BackpressureSignals, TaskStatus


@dataclass
class QueueMetrics:
    """Metrics for a single queue."""
    depth: int = 0
    capacity: int = 10
    total_processed: int = 0
    total_failures: int = 0
    total_latency: float = 0.0
    last_process_time: float = 0.0

    @property
    def available(self) -> int:
        return max(0, self.capacity - self.depth)

    @property
    def is_full(self) -> bool:
        return self.depth >= self.capacity

    @property
    def failure_rate(self) -> float:
        if self.total_processed == 0:
            return 0.0
        return self.total_failures / self.total_processed

    @property
    def avg_latency(self) -> float:
        if self.total_processed == 0:
            return 0.0
        return self.total_latency / self.total_processed

    def record_success(self, latency: float = 0.0):
        self.depth = max(0, self.depth - 1)
        self.total_processed += 1
        self.total_latency += latency
        self.last_process_time = time.time()

    def record_failure(self, latency: float = 0.0):
        self.depth = max(0, self.depth - 1)
        self.total_processed += 1
        self.total_failures += 1
        self.total_latency += latency
        self.last_process_time = time.time()

    def enqueue(self):
        self.depth += 1


@dataclass
class BackpressureController:
    """Manages flow control across the entire orchestration system."""

    config: BackpressureSignals = field(default_factory=BackpressureSignals)

    # Per-tier queue tracking
    planner_queue: QueueMetrics = field(default_factory=QueueMetrics)
    lead_queue: QueueMetrics = field(default_factory=QueueMetrics)
    worker_queue: QueueMetrics = field(default_factory=QueueMetrics)
    review_queue: QueueMetrics = field(default_factory=QueueMetrics)

    # Initialize capacities from config
    def __post_init__(self):
        self._sync_capacities()

    def _sync_capacities(self):
        """Sync queue capacities from config."""
        self.planner_queue.capacity = self.config.planner_capacity
        self.lead_queue.capacity = self.config.lead_queue_capacity
        self.worker_queue.capacity = self.config.worker_queue_capacity
        self.review_queue.capacity = self.config.review_queue_capacity

    def can_enqueue_planner(self) -> bool:
        return self.planner_queue.available > 0 and not self.config.planner_paused

    def can_enqueue_worker(self) -> bool:
        return (
            self.worker_queue.available > 0
            and not self.config.worker_spawning_paused
        )

    def can_enqueue_review(self) -> bool:
        return self.review_queue.available > 0

    def can_decompose(self) -> bool:
        return not self.config.decomposition_paused

    def update_signals(self) -> BackpressureSignals:
        """Recalculate all backpressure signals based on current queue state."""
        self.config.current_planner_load = self.planner_queue.depth
        self.config.current_leader_load = self.lead_queue.depth
        self.config.current_worker_load = self.worker_queue.depth
        self.config.current_review_load = self.review_queue.depth

        self.config.worker_failure_rate = self.worker_queue.failure_rate
        self.config.review_rejection_rate = self.lead_queue.failure_rate
        self.config.review_queue_latency = self.review_queue.avg_latency

        # Adaptive throttling
        self.config.planner_paused = self.config.should_throttle_planner()
        self.config.decomposition_paused = self.config.should_pause_decomposition()
        self.config.worker_spawning_paused = self.config.should_pause_workers()

        return self.config

    def report_task_status(self, task_id: str, old_status: TaskStatus, new_status: TaskStatus):
        """Update queue metrics based on task status transitions."""
        match new_status:
            case TaskStatus.PLANNED:
                self.planner_queue.enqueue()
            case TaskStatus.ASSIGNED | TaskStatus.WORKING:
                if old_status == TaskStatus.PLANNED:
                    self.planner_queue.record_success()
                self.worker_queue.enqueue()
            case TaskStatus.REVIEW:
                self.worker_queue.record_success()
                self.review_queue.enqueue()
            case TaskStatus.DONE:
                self.review_queue.record_success()
            case TaskStatus.FAILED:
                if old_status == TaskStatus.WORKING:
                    self.worker_queue.record_failure()
                elif old_status == TaskStatus.REVIEW:
                    self.review_queue.record_failure()
