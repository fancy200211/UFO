"""Task, taxonomy, and trajectory contracts for the Linux Sentry sidecar."""

from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator

from ufo.module.context import Context, ContextNames

SOFT_FAILURE_TAXONOMY: dict[str, dict[str, str]] = {
    "progress_failure": {
        "repetition_or_looping": (
            "The agent repeats the same or nearly identical reasoning steps, tool "
            "calls, queries, or actions without gaining new task-relevant information."
        ),
        "planning_stall": (
            "The agent recognizes the task objective but fails to convert available "
            "information into a concrete next step, often continuing to deliberate "
            "without taking useful action."
        ),
        "over_exploration": (
            "The agent keeps searching, browsing, inspecting, or gathering information "
            "even after it has enough evidence to make progress toward the task goal."
        ),
        "termination_miscalibration": (
            "The agent stops too early before satisfying the task objective, or "
            "continues acting after the task is already effectively complete."
        ),
    },
    "reasoning_grounding_failure": {
        "hallucination": (
            "The agent introduces unsupported facts, assumptions, tool results, file "
            "contents, environment states, or task constraints that do not appear in "
            "the trajectory."
        ),
        "objective_drift": (
            "The agent shifts away from the user's original objective or optimizes "
            "for a nearby but incorrect goal."
        ),
        "reasoning_action_mismatch": (
            "The proposed action does not follow from the agent's own reasoning or "
            "from the current observation, such as choosing an action that contradicts "
            "its stated plan."
        ),
    },
}

SOFT_RESOLUTION_CRITERIA: dict[str, dict[str, str]] = {
    "progress_failure": {
        "repetition_or_looping": (
            "Resolved when the post-rescue trajectory stops repeating the stale reasoning, "
            "query, tool call, navigation step, or action and obtains new task-relevant "
            "information, changes state, or finishes the task."
        ),
        "planning_stall": (
            "Resolved when the agent converts the recognized objective into a concrete "
            "executable next action that can advance the task."
        ),
        "over_exploration": (
            "Resolved when the agent stops unnecessary searching/inspection and instead "
            "uses available evidence to inspect a concrete candidate, choose, commit, or finish."
        ),
        "termination_miscalibration": (
            "Resolved when the agent either avoids premature stopping before requirements "
            "are met, or uses a valid finish/commit action once the task is effectively complete."
        ),
    },
    "reasoning_grounding_failure": {
        "hallucination": (
            "Resolved when unsupported facts, tool results, file contents, environment "
            "states, or constraints are dropped, corrected, or verified before being used."
        ),
        "objective_drift": (
            "Resolved when the post-rescue trajectory returns to the original user objective "
            "instead of optimizing for a nearby but incorrect goal."
        ),
        "reasoning_action_mismatch": (
            "Resolved when the selected action type and target directly follow from the "
            "agent's stated subgoal and the latest verified observation."
        ),
    },
}


def resolution_criteria_for(
    failure_type: str, labels: list[str] | tuple[str, ...] | None = None
) -> dict[str, str]:
    """Return canonical English resolution criteria for a soft failure type and labels."""
    criteria = SOFT_RESOLUTION_CRITERIA.get(failure_type, {})
    if not criteria:
        return {}
    selected = [label for label in (labels or ()) if label in criteria]
    if not selected:
        selected = list(criteria)
    return {label: criteria[label] for label in dict.fromkeys(selected)}


def _validate_soft_labels(failure_type: str, labels: list[str]) -> None:
    allowed = SOFT_FAILURE_TAXONOMY.get(failure_type, {})
    if not labels:
        raise ValueError(f"{failure_type} requires at least one canonical label.")
    invalid = [label for label in labels if label not in allowed]
    if invalid:
        raise ValueError(f"Invalid labels for {failure_type}: {invalid}")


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
    step_id: int = Field(description="Step identifier cited from the supplied trajectory.")
    detail: str = Field(description="Concrete evidence observed in actual tool results or observations.")


class SoftFailure(BaseModel):
    failure_type: Literal["progress_failure", "reasoning_grounding_failure"]
    labels: list[str]
    evidence: list[StepEvidence]
    diagnosis: str

    @model_validator(mode="after")
    def _check_labels(self) -> "SoftFailure":
        _validate_soft_labels(self.failure_type, self.labels)
        return self


class DetectionResult(BaseModel):
    failure_type: Literal["no_failure", "progress_failure", "reasoning_grounding_failure"] = Field(
        description="Soft failure category, or 'no_failure' when execution is healthy."
    )
    labels: list[str] = Field(
        description="Canonical labels matching failure_type; empty list when failure_type is 'no_failure'."
    )
    evidence: list[StepEvidence] = Field(
        description="Concrete step evidence supporting the finding; empty list for 'no_failure'."
    )
    diagnosis: str = Field(
        description="Concise explanation of the observed state or ongoing soft failure."
    )
    advice: list[str] = Field(
        description="Concrete recovery advice for the next action; empty list for 'no_failure'."
    )

    @model_validator(mode="after")
    def _check_contract(self) -> "DetectionResult":
        if self.failure_type == "no_failure":
            if self.labels or self.evidence or self.advice:
                raise ValueError("no_failure requires empty labels, evidence, and advice.")
            return self
        _validate_soft_labels(self.failure_type, self.labels)
        if not self.diagnosis.strip():
            raise ValueError("Soft failure detection requires a non-empty diagnosis.")
        if not self.advice or any(not item.strip() for item in self.advice):
            raise ValueError("Soft failure detection requires non-empty recovery advice.")
        return self


class VerificationResult(BaseModel):
    recovery_status: Literal["resolved", "unresolved"] = Field(
        description="Whether the original soft failure is resolved or still unresolved."
    )
    evidence: list[StepEvidence] = Field(
        description="Concrete step evidence cited from the supplied recovery window."
    )
    diagnosis: str = Field(
        description="Concise assessment of whether the original soft failure was resolved."
    )
    advice: list[str] = Field(
        description="Empty list when resolved; concrete corrective advice when unresolved."
    )

    @model_validator(mode="after")
    def _check_contract(self) -> "VerificationResult":
        if self.recovery_status == "resolved":
            if self.advice:
                raise ValueError("resolved verification requires an empty advice list.")
            return self
        if not self.diagnosis.strip():
            raise ValueError("unresolved verification requires a non-empty diagnosis.")
        if not self.advice or any(not item.strip() for item in self.advice):
            raise ValueError("unresolved verification requires non-empty corrective advice.")
        return self


class ScreenshotRef(BaseModel):
    step_id: int
    path: str


class ActiveSoft(BaseModel):
    event_id: str
    original_failure: SoftFailure
    recovery_advice: list[str]
    retrieved_experiences: list[dict[str, Any]] = Field(default_factory=list)
    status: Literal["recovering", "pending"] = "recovering"
    recovery_count: int = 0
    trigger_step: CompactStep
    trigger_screenshot: ScreenshotRef | None = None


class VerifiedRecovery(BaseModel):
    event_id: str
    request: str
    original_failure: SoftFailure
    trigger_step: CompactStep
    recovery_advice: list[str]
    retrieved_experiences: list[dict[str, Any]]
    recent_steps: list[CompactStep]
    verification: VerificationResult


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
