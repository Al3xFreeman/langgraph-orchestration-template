"""
Model registry with 5-tier routing optimized for OpenCode Go subscription.

═══ Context Windows (total input+output) ═══════════════════════════════════
  Kimi K3            1,000,000 tokens (1M)   — planning, review
  GLM-5.2            1,000,000 tokens (1M)   — lead, hard tasks
  Kimi K2.7 Code       256,000 tokens (256K) — coding-specialized
  DeepSeek V4 Pro    1,000,000 tokens (1M)   — main workhorse
  DeepSeek V4 Flash  1,000,000 tokens (1M)   — trivial/easy tasks

═══ Output Limits (max_tokens — completion cap per turn) ═══════════════════
  Planner:        8,192  (structured JSON — plans are schemas, not prose)
  Reviewer:       8,192  (structured verdict — PASS/REVISE/ESCALATE + feedback)
  Lead:           4,096  (coordination decisions — short and focused)
  Worker Hard:   32,768  (architecture rewrites, large refactors)
  Worker Medium: 16,384  (feature implementation, standard edits)
  Worker Easy:    8,192  (typo fixes, renames, simple changes)

═══ Context Management ════════════════════════════════════════════════════
  All 5 models have ample context windows, but we intentionally limit what
  goes INTO context. Context rot (quality degradation with too much noise)
  begins around 150K-200K tokens even on 1M-window models.

  Strategy:
    - Workers get ONLY task-relevant files (not the whole repo)
    - Planner gets repo summary (tree + key files), not full contents
    - Reviewer gets the diff + task description, not full conversation
    - Each invocation starts fresh — no accumulated conversation bloat
    - OpenCode itself handles context pruning via compaction

═══ Model Costs (OpenCode Go, per 1M tokens) ══════════════════════════════
  Kimi K3            $3.00 / $15.00    in/out  — expensive, use sparingly
  GLM-5.2            $1.40 / $4.40     in/out  — mid-range, strong coding
  Kimi K2.7 Code     $0.95 / $4.00     in/out  — coding-specialized, cheaper
  DeepSeek V4 Pro    $0.435 / $0.87    in/out  — workhorse, cheap
  DeepSeek V4 Flash  $0.14 / $0.28     in/out  — ultra-cheap, bulk work
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any

from langchain.chat_models import init_chat_model

from src.state import TaskDifficulty, TaskDomain


@dataclass
class ModelConfig:
    """Configuration for a single model in the registry.

    Attributes:
        model_spec:       Provider model ID (e.g. 'opencode-go/kimi-k3')
        display_name:     Human-readable name
        cost_in_per_1m:   Input cost per 1M tokens
        cost_out_per_1m:  Output cost per 1M tokens
        context_window:   Total context window (input + output tokens)
        max_tokens:       Maximum COMPLETION tokens per turn (output cap)
        temperature:      Sampling temperature
    """
    model_spec: str
    display_name: str
    cost_in_per_1m: float
    cost_out_per_1m: float
    context_window: int
    max_tokens: int
    temperature: float

    def resolve_spec(self) -> str:
        import re
        return re.sub(r"\{env:(\w+)\}", lambda m: os.environ.get(m.group(1), ""), self.model_spec)


# ═══════════════════════════════════════════════════════════════════════════════
# Model Definitions
# ═══════════════════════════════════════════════════════════════════════════════

KIMI_K3 = ModelConfig(
    model_spec="opencode-go/kimi-k3",
    display_name="Kimi K3",
    cost_in_per_1m=3.00,
    cost_out_per_1m=15.00,
    context_window=1_000_000,
    max_tokens=8192,          # Structured JSON output — plan schemas are compact
    temperature=0.1,
)

GLM_52 = ModelConfig(
    model_spec="opencode-go/glm-5.2",
    display_name="GLM-5.2",
    cost_in_per_1m=1.40,
    cost_out_per_1m=4.40,
    context_window=1_000_000,
    max_tokens=32768,         # Large code generation — architecture refactors
    temperature=0.0,
)

KIMI_K27_CODE = ModelConfig(
    model_spec="opencode-go/kimi-k2.7-code",
    display_name="Kimi K2.7 Code",
    cost_in_per_1m=0.95,
    cost_out_per_1m=4.00,
    context_window=256_000,   # 256K — less than others, but plenty for coding
    max_tokens=16384,         # Coding tasks are tool-mediated, not huge monologues
    temperature=0.0,
)

DEEPSEEK_V4_PRO = ModelConfig(
    model_spec="opencode-go/deepseek-v4-pro",
    display_name="DeepSeek V4 Pro",
    cost_in_per_1m=0.435,
    cost_out_per_1m=0.87,
    context_window=1_000_000,
    max_tokens=16384,         # Feature implementation — standard use
    temperature=0.0,
)

DEEPSEEK_V4_FLASH = ModelConfig(
    model_spec="opencode-go/deepseek-v4-flash",
    display_name="DeepSeek V4 Flash",
    cost_in_per_1m=0.14,
    cost_out_per_1m=0.28,
    context_window=1_000_000,
    max_tokens=8192,          # Typo fixes, renames — tiny outputs
    temperature=0.0,
)

# ═══════════════════════════════════════════════════════════════════════════════
# Env-overridable role assignments
# ═══════════════════════════════════════════════════════════════════════════════

def _env_model(env_var: str, fallback: ModelConfig) -> ModelConfig:
    spec = os.environ.get(env_var)
    if not spec:
        return fallback
    return ModelConfig(
        model_spec=spec,
        display_name=f"(env:{env_var})",
        cost_in_per_1m=fallback.cost_in_per_1m,
        cost_out_per_1m=fallback.cost_out_per_1m,
        context_window=fallback.context_window,
        max_tokens=fallback.max_tokens,
        temperature=fallback.temperature,
    )


@dataclass
class ModelRegistry:
    """Routes tasks to models based on role and difficulty.

    Override any tier via environment variables:
      OPENCODE_PLANNER_MODEL  — e.g. opencode-go/kimi-k2.7-code (cheaper)
      OPENCODE_REVIEW_MODEL   — e.g. opencode-go/glm-5.2 (cheaper)
      OPENCODE_LEAD_MODEL     — e.g. opencode-go/deepseek-v4-pro (cheaper)
      OPENCODE_WORKER_HARD    — e.g. opencode-go/kimi-k2.7-code (coding specialist)
      OPENCODE_WORKER_MEDIUM  — e.g. opencode-go/glm-5.2 (more capable)
      OPENCODE_WORKER_EASY    — e.g. opencode-go/deepseek-v4-pro (more capable)
    """

    planner: ModelConfig = field(default_factory=lambda: _env_model("OPENCODE_PLANNER_MODEL", KIMI_K3))
    reviewer: ModelConfig = field(default_factory=lambda: _env_model("OPENCODE_REVIEW_MODEL", KIMI_K3))
    lead: ModelConfig = field(default_factory=lambda: _env_model("OPENCODE_LEAD_MODEL", GLM_52))
    worker_hard: ModelConfig = field(default_factory=lambda: _env_model("OPENCODE_WORKER_HARD", GLM_52))
    worker_medium: ModelConfig = field(default_factory=lambda: _env_model("OPENCODE_WORKER_MEDIUM", DEEPSEEK_V4_PRO))
    worker_easy: ModelConfig = field(default_factory=lambda: _env_model("OPENCODE_WORKER_EASY", DEEPSEEK_V4_FLASH))

    _model_cache: dict[str, Any] = field(default_factory=dict, repr=False)

    def get_planner_model(self):
        return self._get_or_create(self.planner)

    def get_reviewer_model(self):
        return self._get_or_create(self.reviewer)

    def get_lead_model(self, _domain: TaskDomain | None = None):
        return self._get_or_create(self.lead)

    def get_worker_model(self, difficulty: TaskDifficulty):
        match difficulty:
            case TaskDifficulty.TRIVIAL | TaskDifficulty.EASY:
                config = self.worker_easy
            case TaskDifficulty.MEDIUM:
                config = self.worker_medium
            case TaskDifficulty.HARD | TaskDifficulty.EXTREME:
                config = self.worker_hard
        return self._get_or_create(config)

    def _get_or_create(self, config: ModelConfig):
        cache_key = f"{config.model_spec}:{config.temperature}"
        if cache_key not in self._model_cache:
            model_spec = config.resolve_spec()
            opencode_base = os.environ.get("OPENCODE_GO_BASE_URL")
            opencode_key = os.environ.get("OPENCODE_GO_API_KEY")

            if opencode_base and opencode_key:
                from langchain_openai import ChatOpenAI
                actual_model = model_spec.replace("opencode-go/", "")
                self._model_cache[cache_key] = ChatOpenAI(
                    model=actual_model,
                    base_url=opencode_base,
                    api_key=opencode_key,
                    temperature=config.temperature,
                    max_tokens=config.max_tokens,
                )
            else:
                self._model_cache[cache_key] = init_chat_model(
                    model_spec,
                    temperature=config.temperature,
                    max_tokens=config.max_tokens,
                )
        return self._model_cache[cache_key]

    @classmethod
    def list_models(cls) -> list[dict]:
        """Return all configured models with full metadata for display."""
        return [
            {
                "role": "Planner",
                "model": KIMI_K3.display_name,
                "spec": KIMI_K3.model_spec,
                "context": f"{KIMI_K3.context_window:,} tokens",
                "output": f"{KIMI_K3.max_tokens:,} tokens",
                "cost_in": f"${KIMI_K3.cost_in_per_1m:.2f}/1M",
                "cost_out": f"${KIMI_K3.cost_out_per_1m:.2f}/1M",
                "why": "Strongest reasoning for DAG decomposition",
            },
            {
                "role": "Reviewer",
                "model": KIMI_K3.display_name,
                "spec": KIMI_K3.model_spec,
                "context": f"{KIMI_K3.context_window:,} tokens",
                "output": f"{KIMI_K3.max_tokens:,} tokens",
                "cost_in": f"${KIMI_K3.cost_in_per_1m:.2f}/1M",
                "cost_out": f"${KIMI_K3.cost_out_per_1m:.2f}/1M",
                "why": "Deep code analysis needs strongest reasoning",
            },
            {
                "role": "Lead",
                "model": GLM_52.display_name,
                "spec": GLM_52.model_spec,
                "context": f"{GLM_52.context_window:,} tokens",
                "output": f"{GLM_52.max_tokens:,} tokens",
                "cost_in": f"${GLM_52.cost_in_per_1m:.2f}/1M",
                "cost_out": f"${GLM_52.cost_out_per_1m:.2f}/1M",
                "why": "Coding-aware coordination, blocker detection",
            },
            {
                "role": "Worker (Hard/Extreme)",
                "model": GLM_52.display_name,
                "spec": GLM_52.model_spec,
                "context": f"{GLM_52.context_window:,} tokens",
                "output": f"{GLM_52.max_tokens:,} tokens",
                "cost_in": f"${GLM_52.cost_in_per_1m:.2f}/1M",
                "cost_out": f"${GLM_52.cost_out_per_1m:.2f}/1M",
                "why": "Complex architecture, refactors, system redesign",
            },
            {
                "role": "Worker (Hard alt)",
                "model": KIMI_K27_CODE.display_name,
                "spec": KIMI_K27_CODE.model_spec,
                "context": f"{KIMI_K27_CODE.context_window:,} tokens",
                "output": f"{KIMI_K27_CODE.max_tokens:,} tokens",
                "cost_in": f"${KIMI_K27_CODE.cost_in_per_1m:.2f}/1M",
                "cost_out": f"${KIMI_K27_CODE.cost_out_per_1m:.2f}/1M",
                "why": "Coding-specialized, cheaper than GLM-5.2 — set via OPENCODE_WORKER_HARD",
            },
            {
                "role": "Worker (Medium)",
                "model": DEEPSEEK_V4_PRO.display_name,
                "spec": DEEPSEEK_V4_PRO.model_spec,
                "context": f"{DEEPSEEK_V4_PRO.context_window:,} tokens",
                "output": f"{DEEPSEEK_V4_PRO.max_tokens:,} tokens",
                "cost_in": f"${DEEPSEEK_V4_PRO.cost_in_per_1m:.2f}/1M",
                "cost_out": f"${DEEPSEEK_V4_PRO.cost_out_per_1m:.2f}/1M",
                "why": "Main workhorse — fast, capable, cost-effective",
            },
            {
                "role": "Worker (Trivial/Easy)",
                "model": DEEPSEEK_V4_FLASH.display_name,
                "spec": DEEPSEEK_V4_FLASH.model_spec,
                "context": f"{DEEPSEEK_V4_FLASH.context_window:,} tokens",
                "output": f"{DEEPSEEK_V4_FLASH.max_tokens:,} tokens",
                "cost_in": f"${DEEPSEEK_V4_FLASH.cost_in_per_1m:.2f}/1M",
                "cost_out": f"${DEEPSEEK_V4_FLASH.cost_out_per_1m:.2f}/1M",
                "why": "Ultra-cheap — typos, renames, simple fixes, docs",
            },
        ]
