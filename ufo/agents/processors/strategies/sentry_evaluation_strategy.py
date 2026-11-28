"""Build the Linux post-action observation and orchestrate Sentry recovery state."""

from copy import deepcopy
import json
from typing import Any
import uuid

from config.config_loader import get_ufo_config
from ufo.agents.agent.sentry_agent import SentryAgent
from ufo.agents.processors.context.processing_context import ProcessingPhase, ProcessingResult
from ufo.agents.processors.schemas.sentry_schema import (
    ActiveSoft,
    CompactStep,
    HardFailure,
    SoftFailure,
    VerificationResult,
    VerifiedRecovery,
    task_state,
)
from ufo.agents.processors.strategies.linux_agent_strategy import collect_linux_observation
from ufo.agents.processors.strategies.processing_strategy import BaseProcessingStrategy
from ufo.agents.processors.strategies.sentry_hard_guard import SentryHardGuard
from ufo.module.context import Context, ContextNames
from ufo.prompter.sentry_prompter import SentryPrompter

REASONING_LIMIT = 600
ACTION_LIMIT = 1200
OBSERVATION_LIMIT = 2000
WINDOW_SIZE = 5


def truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    marker = f"[truncated; original_chars={len(text)}]"
    remaining = limit - len(marker)
    head = (remaining + 1) // 2
    return text[:head] + marker + text[len(text) - (remaining - head):]


def screenshot_ref(cache):
    if cache and cache["clean_screenshot_path"]:
        return {"step_id": cache["step_id"], "path": cache["clean_screenshot_path"]}
    return None


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _desktop_summary(observation):
    window = observation.get("active_window") or {}
    title = window.get("title", "") if isinstance(window, dict) else window
    controls = [
        {k: item[k] for k in ("name", "role", "states", "state") if k in item}
        for item in observation.get("controls", [])[:4] if isinstance(item, dict)
    ]
    summary = f"Active window: {title}. Controls: {_json(controls)}."
    if observation.get("warnings"):
        summary += " Warnings: " + _json(observation["warnings"])
    return truncate(summary, 450)


def _action_text(actions):
    records = [{"function": a.function, "arguments": a.arguments, "status": a.status} for a in actions]
    raw = _json(records)
    if len(raw) <= ACTION_LIMIT:
        return raw
    # A large argument in the middle must not hide the names of other tools in the batch.
    names = truncate(", ".join(a.function for a in actions), ACTION_LIMIT // 4)
    return names + "\n" + truncate(raw, ACTION_LIMIT - len(names) - 1)


def make_compact_step(step_id, parsed, action_info, observation):
    actions = parsed.action if isinstance(parsed.action, list) else [parsed.action]
    outcomes, excerpts = [], []
    executed = action_info.actions if action_info else []
    for index, action in enumerate(actions):
        if not action.function or index >= len(executed):
            outcomes.append(f"{action.function or '(no tool)'}: not executed")
            continue
        result = executed[index].result
        payload = result.result
        header = f"{action.function}: {result.status.value}"
        if isinstance(payload, dict) and "exit_code" in payload:
            header += f" exit_code={payload['exit_code']}"
        error = result.error or (payload.get("error") if isinstance(payload, dict) else None)
        if error:
            header += " error=" + truncate(str(error), 300)
        outcomes.append(header)
        if action.function == "get_desktop_observation" and isinstance(payload, dict):
            excerpts.append(_desktop_summary(payload))
        elif payload is not None:
            if isinstance(payload, dict):
                payload = {k: v for k, v in payload.items()
                           if k not in ("ui_tree", "controls") and not k.endswith("screenshot_url")}
            excerpts.append(payload if isinstance(payload, str) else _json(payload))
    # Place statuses, errors, exit codes and a small UI sample ahead of lengthy stdout/stderr.
    overview = truncate("\n".join(outcomes), OBSERVATION_LIMIT // 2)
    prefix = overview + "\n" + _desktop_summary(observation)
    result_text = "\n".join(excerpts)
    evidence = prefix + "\n" + truncate(result_text, OBSERVATION_LIMIT - len(prefix) - 1)
    return CompactStep(step_id=step_id, reasoning=truncate(parsed.thought, REASONING_LIMIT),
                       action={"raw": _action_text(actions)}, observation=evidence)


def record_hard_failure_in_state(
    state: dict[str, Any], failure: HardFailure, guidance_text: str
) -> None:
    """Record a hard failure and suspend any active soft recovery without resetting its count."""
    state["active_hard"] = failure.model_dump()
    active_soft = state.get("active_soft")
    if active_soft is not None:
        active_soft["status"] = "pending"
    state["pending_guidance"] = {"kind": "hard", "text": guidance_text}


def advance_recovery_window(state: dict[str, Any], step_dict: dict[str, Any]) -> bool:
    """Append a valid CONTINUE step, resume active_soft, and return True when window reaches 5."""
    state["recent_steps"] = (state.get("recent_steps", []) + [step_dict])[-WINDOW_SIZE:]
    active_soft = state.get("active_soft")
    if active_soft is None:
        return False
    active_soft["status"] = "recovering"
    active_soft["recovery_count"] = int(active_soft.get("recovery_count", 0)) + 1
    return active_soft["recovery_count"] >= WINDOW_SIZE


def apply_verification_outcome(
    state: dict[str, Any],
    request: str,
    verification: VerificationResult | None,
    prompter: SentryPrompter,
) -> dict[str, Any] | None:
    """Apply resolved/unresolved/unverified verification outcome and return snapshot if resolved."""
    active_soft = state.get("active_soft")
    if active_soft is None:
        return None
    if verification is None:
        state["last_verification"] = {
            "status": "unverified",
            "reason": "Verification call or response parsing failed.",
        }
        active_soft["status"] = "recovering"
        active_soft["recovery_count"] = 0
        return None
    if verification.recovery_status == "resolved":
        snapshot = VerifiedRecovery(
            event_id=active_soft["event_id"],
            request=request,
            original_failure=deepcopy(active_soft["original_failure"]),
            trigger_step=deepcopy(active_soft["trigger_step"]),
            recovery_advice=deepcopy(active_soft["recovery_advice"]),
            retrieved_experiences=deepcopy(active_soft.get("retrieved_experiences", [])),
            recent_steps=deepcopy(state.get("recent_steps", [])),
            verification=deepcopy(verification),
        ).model_dump()
        state["last_verification"] = {
            "status": "resolved",
            "reason": verification.diagnosis,
        }
        state["active_soft"] = None
        state["pending_guidance"] = None
        return deepcopy(snapshot)

    state["last_verification"] = {
        "status": "unresolved",
        "reason": verification.diagnosis,
    }
    active_soft["status"] = "recovering"
    active_soft["recovery_count"] = 0
    active_soft["recovery_advice"] = list(verification.advice)
    orig = active_soft["original_failure"]
    text = prompter.soft_guidance(
        failure_type=orig["failure_type"],
        labels=orig["labels"],
        evidence=[item.model_dump() for item in verification.evidence],
        diagnosis=verification.diagnosis,
        advice=verification.advice,
        retrieved_experiences=[],
    )
    state["pending_guidance"] = {"kind": "soft", "text": text}
    return None


def mark_incomplete(context_or_state: Context | dict[str, Any], reason: str) -> bool:
    """Mark any active soft failure as incomplete and clear active recovery state."""
    state = (
        context_or_state
        if isinstance(context_or_state, dict)
        else context_or_state.get(ContextNames.SENTRY_STATE)
    )
    if not isinstance(state, dict) or state.get("active_soft") is None:
        return False
    state["last_verification"] = {"status": "incomplete", "reason": reason}
    state["active_soft"] = None
    state["pending_guidance"] = None
    return True


def _accumulate_cost(context, result_data: dict[str, Any], sentry_cost: float | None) -> None:
    if isinstance(sentry_cost, (int, float)):
        base = result_data.get("llm_cost", context.get_local("llm_cost"))
        base_value = base if isinstance(base, (int, float)) else 0.0
        result_data["llm_cost"] = base_value + sentry_cost


class SentryEvaluationStrategy(BaseProcessingStrategy):
    async def execute(self, agent, context):
        result_data: dict[str, Any] = {"verified_recovery": None}
        try:
            state = task_state(context.global_context)
            batch = await collect_linux_observation(context, self.logger, post_action=True)
            state["latest_observation"] = batch
            parsed = context.get_local("parsed_response")
            failure = context.get_local("sentry_hard_failure")
            status = context.get_local("status")

            if failure is not None:
                guard = SentryHardGuard.for_context(agent, context)
                prompter = SentryPrompter(get_ufo_config().sentry_agent.prompt)
                text = prompter.hard_guidance(failure, guard.required_format(parsed))
                record_hard_failure_in_state(state, failure, text)
                return ProcessingResult(
                    success=True, data=result_data, phase=ProcessingPhase.SENTRY_EVALUATION
                )

            state["active_hard"] = None
            if parsed is None or status != "CONTINUE":
                mark_incomplete(
                    state,
                    f"Task ended with status {status or 'UNKNOWN'} before recovery verification completed.",
                )
                return ProcessingResult(
                    success=True, data=result_data, phase=ProcessingPhase.SENTRY_EVALUATION
                )

            step = make_compact_step(
                batch["step_id"],
                parsed,
                context.get_local("action_info"),
                batch["desktop_observation"],
            ).model_dump()
            request = context.get("request") or context.get_local("request") or ""
            sentry_agent = getattr(agent, "sentry_agent", None) or SentryAgent(
                get_ufo_config().sentry_agent.prompt
            )

            if state["active_soft"] is None:
                state["recent_steps"] = (state["recent_steps"] + [step])[-WINDOW_SIZE:]
                detection, cost = await sentry_agent.detect(request, state["recent_steps"])
                _accumulate_cost(context, result_data, cost)
                if detection is not None and detection.failure_type != "no_failure":
                    original_failure = SoftFailure(
                        failure_type=detection.failure_type,
                        labels=list(detection.labels),
                        evidence=list(detection.evidence),
                        diagnosis=detection.diagnosis,
                    )
                    state["active_soft"] = ActiveSoft(
                        event_id=str(uuid.uuid4()),
                        original_failure=original_failure,
                        recovery_advice=list(detection.advice),
                        retrieved_experiences=[],
                        status="recovering",
                        recovery_count=0,
                        trigger_step=CompactStep.model_validate(step),
                        trigger_screenshot=screenshot_ref(batch),
                    ).model_dump()
                    text = sentry_agent.prompter.soft_guidance(
                        failure_type=detection.failure_type,
                        labels=detection.labels,
                        evidence=[item.model_dump() for item in detection.evidence],
                        diagnosis=detection.diagnosis,
                        advice=detection.advice,
                        retrieved_experiences=[],
                    )
                    state["pending_guidance"] = {"kind": "soft", "text": text}
            else:
                ready = advance_recovery_window(state, step)
                if ready:
                    verification, cost = await sentry_agent.verify(
                        request,
                        state["active_soft"],
                        state["recent_steps"],
                        current_screenshot=screenshot_ref(batch),
                    )
                    _accumulate_cost(context, result_data, cost)
                    result_data["verified_recovery"] = apply_verification_outcome(
                        state, request, verification, sentry_agent.prompter
                    )
        except Exception as exc:
            self.logger.warning("Linux Sentry evaluation failed: %s", exc)
        return ProcessingResult(
            success=True, data=result_data, phase=ProcessingPhase.SENTRY_EVALUATION
        )
