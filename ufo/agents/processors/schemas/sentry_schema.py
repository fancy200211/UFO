"""Task and trajectory contracts for the Linux Sentry sidecar."""

from typing import Literal

from pydantic import BaseModel

from ufo.module.context import Context, ContextNames


class CompactAction(BaseModel):
    raw: str


class CompactStep(BaseModel):
    step_id: int
    reasoning: str
    action: CompactAction
    observation: str


class HardFailure(BaseModel):
    error_type: Literal["invalid_json", "invalid_response", "invalid_tool_call", "invalid_target"]
    error_detail: str
    invalid_excerpt: str


class StepEvidence(BaseModel):
    step_id: int
    detail: str


class SoftFailure(BaseModel):
    failure_type: Literal["progress_failure", "reasoning_grounding_failure"]
    labels: list[str]
    evidence: list[StepEvidence]
    diagnosis: str


def task_state(context: Context) -> dict:
    key = {"session_id": context.get(ContextNames.ID),
           "round_id": context.get(ContextNames.CURRENT_ROUND_ID),
           "request": context.get(ContextNames.REQUEST)}
    state = context.get(ContextNames.SENTRY_STATE)
    if state.get("task_key") != key:
        state = {"task_key": key, "recent_steps": [], "active_hard": None, "active_soft": None,
                 "pending_guidance": None, "latest_observation": None, "last_verification": None}
        context.set(ContextNames.SENTRY_STATE, state)
    return state
