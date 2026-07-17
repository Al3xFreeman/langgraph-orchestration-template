"""
Entry point for the hierarchical agent orchestration system.

Usage:
    python main.py plan "Add OAuth login to the app"
    python main.py run --goal "Add OAuth login"
    python main.py resume --thread-id <id> --action retry --task-id <id>
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
from pathlib import Path

from langgraph.checkpoint.memory import MemorySaver
from langgraph.types import Command

from src.graph import compile_graph
from src.state import (
    BackpressureSignals,
    GlobalMemory,
    OrchestratorState,
    SteeringAction,
    SteeringCommand,
    TaskDAG,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
)
logger = logging.getLogger("orchestrator")


async def run_orchestration(
    goal: str,
    thread_id: str = "default",
    workspace_path: str | None = None,
):
    """Run the full orchestration flow."""
    if workspace_path is None:
        workspace_path = str(Path.cwd())

    memory = MemorySaver()
    app = compile_graph(checkpointer=memory)

    config = {"configurable": {"thread_id": thread_id}}

    initial_state: OrchestratorState = {
        "messages": [],
        "goal": goal,
        "global_memory": GlobalMemory(),
        "task_dag": TaskDAG(),
        "backpressure": BackpressureSignals(),
        "domain_memories": {},
        "pending_steering": [],
        "human_interrupt_request": None,
        "human_interrupt_id": None,
        "stuck_signals": {},
        "worker_results": [],
        "dashboard_summary": "Starting...",
        "current_phase": "planning",
        "workspace_path": workspace_path,
    }

    print(f"\n{'='*60}")
    print(f"  Goal: {goal}")
    print(f"  Thread: {thread_id}")
    print(f"  Workspace: {workspace_path}")
    print(f"{'='*60}\n")

    try:
        async for event in app.astream_events(initial_state, config, version="v3"):
            kind = event.get("event", "")

            if kind == "on_chain_start":
                node_name = event.get("name", "")
                if node_name and node_name not in ("LangGraph", "__start__"):
                    print(f"\n──▶ Entering: {node_name}")

            elif kind == "on_chain_end":
                node_name = event.get("name", "")
                output = event.get("data", {}).get("output", {})
                if isinstance(output, dict):
                    summary = output.get("dashboard_summary", "")
                    if summary:
                        print(f"    {summary}")

            elif kind == "on_interrupt":
                interrupt_data = event.get("data", {})
                print(f"\n{'!'*60}")
                print(f"  HUMAN INTERRUPT — action required")
                print(f"  {json.dumps(interrupt_data, indent=2)}")
                print(f"{'!'*60}")
                print(f"\n  Resume with: python main.py resume --thread-id {thread_id}")
                print(f"  Provide action: retry | cancel | replan | edit")
                print(f"  For edit: also pass --feedback \"your guidance\"\n")
                return

        print(f"\n{'='*60}")
        print(f"  Orchestration complete")
        print(f"{'='*60}\n")

    except KeyboardInterrupt:
        print("\n\nInterrupted by user.")
    except Exception as e:
        logger.exception("Orchestration failed")
        print(f"\nError: {e}")


async def resume_orchestration(
    thread_id: str,
    action: str,
    task_id: str | None = None,
    feedback: str | None = None,
):
    """Resume a paused orchestration with human input."""
    memory = MemorySaver()
    app = compile_graph(checkpointer=memory)
    config = {"configurable": {"thread_id": thread_id}}

    resume_data = {
        "action": action,
        "task_id": task_id,
    }
    if feedback:
        resume_data["feedback"] = feedback

    print(f"\nResuming thread {thread_id} with action '{action}'...\n")

    try:
        async for event in app.astream_events(
            Command(resume=resume_data), config, version="v3"
        ):
            kind = event.get("event", "")
            if kind == "on_chain_end":
                node_name = event.get("name", "")
                output = event.get("data", {}).get("output", {})
                if isinstance(output, dict):
                    summary = output.get("dashboard_summary", "")
                    if summary and node_name and node_name not in ("LangGraph",):
                        print(f"  [{node_name}] {summary}")

    except KeyboardInterrupt:
        print("\n\nInterrupted by user.")


async def plan_only(goal: str):
    """Run just the planning phase and print the plan."""
    from src.agents import run_planner
    from src.model_registry import ModelRegistry

    registry = ModelRegistry()
    state: OrchestratorState = {
        "messages": [],
        "goal": goal,
        "global_memory": GlobalMemory(),
        "task_dag": TaskDAG(),
        "backpressure": BackpressureSignals(),
        "domain_memories": {},
        "pending_steering": [],
        "human_interrupt_request": None,
        "human_interrupt_id": None,
        "stuck_signals": {},
        "worker_results": [],
        "dashboard_summary": "",
        "current_phase": "planning",
        "workspace_path": str(Path.cwd()),
    }

    print(f"\nPlanning for: {goal}\n")
    result = await run_planner(state, registry)

    dag: TaskDAG = result.get("task_dag", TaskDAG())
    gm: GlobalMemory = result.get("global_memory", GlobalMemory())

    print(f"Goal: {gm.goal}")
    print(f"Architecture: {gm.architecture_decisions}")
    print(f"Constraints: {gm.constraints}")
    print(f"Risks: {gm.key_decisions}")
    print(f"\nTasks ({len(dag.tasks)}):")
    print("-" * 60)

    for task in sorted(dag.tasks.values(), key=lambda t: t.id):
        deps = dag.edges.get(task.id, [])
        dep_str = f" (depends on: {', '.join(deps)})" if deps else ""
        print(f"  [{task.domain.value:12}] [{task.difficulty.value:8}] {task.id}")
        print(f"    {task.description}{dep_str}")
        print()

    print("-" * 60)


def main():
    parser = argparse.ArgumentParser(
        description="Hierarchical Agent Orchestration System",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  python main.py plan "Add OAuth login to the FastAPI backend"
  python main.py run --goal "Add user authentication"
  python main.py resume --thread-id abc123 --action retry
  python main.py resume --thread-id abc123 --action edit --feedback "Use JWT, not sessions"
        """,
    )

    subparsers = parser.add_subparsers(dest="command", help="Commands")

    # plan subcommand
    plan_parser = subparsers.add_parser("plan", help="Generate a plan (no execution)")
    plan_parser.add_argument("goal", nargs="+", help="The goal description")

    # run subcommand
    run_parser = subparsers.add_parser("run", help="Run the full orchestration")
    run_parser.add_argument("--goal", required=True, help="The goal to achieve")
    run_parser.add_argument("--thread-id", default="default", help="Thread ID for persistence")
    run_parser.add_argument("--workspace", default=None, help="Workspace directory path")

    # resume subcommand
    resume_parser = subparsers.add_parser("resume", help="Resume after human interrupt")
    resume_parser.add_argument("--thread-id", required=True, help="Thread ID to resume")
    resume_parser.add_argument("--action", required=True,
                               choices=["retry", "cancel", "replan", "edit"],
                               help="Human decision")
    resume_parser.add_argument("--task-id", default=None, help="Target task ID")
    resume_parser.add_argument("--feedback", default=None, help="Guidance for retry/edit")

    args = parser.parse_args()

    if args.command == "plan":
        goal_str = " ".join(args.goal)
        asyncio.run(plan_only(goal_str))
    elif args.command == "run":
        asyncio.run(run_orchestration(
            goal=args.goal,
            thread_id=args.thread_id,
            workspace_path=args.workspace,
        ))
    elif args.command == "resume":
        asyncio.run(resume_orchestration(
            thread_id=args.thread_id,
            action=args.action,
            task_id=args.task_id,
            feedback=args.feedback,
        ))
    else:
        parser.print_help()


if __name__ == "__main__":
    main()
