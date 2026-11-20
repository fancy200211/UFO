"""Build the Linux post-action observation and the bounded Sentry trajectory."""

import json

from config.config_loader import get_ufo_config
from ufo.agents.processors.context.processing_context import ProcessingPhase, ProcessingResult
from ufo.agents.processors.schemas.sentry_schema import CompactStep, task_state
from ufo.agents.processors.strategies.linux_agent_strategy import collect_linux_observation
from ufo.agents.processors.strategies.processing_strategy import BaseProcessingStrategy
from ufo.agents.processors.strategies.sentry_hard_guard import SentryHardGuard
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


class SentryEvaluationStrategy(BaseProcessingStrategy):
    async def execute(self, agent, context):
        try:
            state = task_state(context.global_context)
            batch = await collect_linux_observation(context, self.logger, post_action=True)
            state["latest_observation"] = batch
            parsed = context.get_local("parsed_response")
            failure = context.get_local("sentry_hard_failure")
            state["active_hard"] = failure.model_dump() if failure is not None else None
            if failure is not None:
                guard = SentryHardGuard.for_context(agent, context)
                prompter = SentryPrompter(get_ufo_config().sentry_agent.prompt)
                text = prompter.hard_guidance(failure, guard.required_format(parsed))
                state["pending_guidance"] = {"kind": "hard", "text": text}
            elif parsed is not None and context.get_local("status") == "CONTINUE":
                step = make_compact_step(batch["step_id"], parsed, context.get_local("action_info"),
                                         batch["desktop_observation"])
                state["recent_steps"] = (state["recent_steps"] + [step.model_dump()])[-WINDOW_SIZE:]
        except Exception as exc:
            self.logger.warning("Linux Sentry evaluation failed: %s", exc)
        return ProcessingResult(success=True, data={}, phase=ProcessingPhase.SENTRY_EVALUATION)
