"""Deterministic validation of Linux planner output against its published tools."""

import json
import logging
from typing import Annotated, Any, Literal

from jsonschema.validators import validator_for
from pydantic import BaseModel, Field, ValidationError
from pydantic.json_schema import SkipJsonSchema

from aip.messages import MCPToolInfo, ResultStatus
from ufo.agents.processors.schemas.response_schema import AppAgentResponse
from ufo.agents.processors.schemas.sentry_schema import HardFailure
from ufo.module.context import ContextNames

logger = logging.getLogger(__name__)
EXCERPT_LIMIT = 320


class PlanningAction(BaseModel):
    function: str
    arguments: dict[str, Any]
    status: Literal["CONTINUE", "FINISH", "FAIL"]


class LinuxPlanningResponse(BaseModel):
    """The model-facing Linux protocol, before UFO adds execution metadata."""

    observation: str
    thought: str
    action: PlanningAction | Annotated[list[PlanningAction], Field(min_length=1)]
    plan: list[str]
    # Accept text from older planners without advertising an output field for it.
    result: SkipJsonSchema[str | None] = None


def _excerpt(value):
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return text[:EXCERPT_LIMIT] or "(empty)"


def _failure(kind, detail, value):
    return HardFailure(error_type=kind, error_detail=_excerpt(detail), invalid_excerpt=_excerpt(value))


class SentryHardGuard:
    def __init__(self, tools: list[MCPToolInfo], observation: dict):
        self.tools = {tool.tool_name: tool for tool in tools}
        self.observation = observation

    @classmethod
    def for_context(cls, agent, context):
        registry = context.global_context.get(ContextNames.TOOL_INFO)
        return cls(registry.get(agent.name, []), context.get_local("desktop_observation", {}))

    @staticmethod
    def _invalid_json_detail(
        raw: str, exc: json.JSONDecodeError, finish_reason: str | None = None
    ) -> str:
        if finish_reason == "length":
            return (
                "Output truncated at max_tokens (finish_reason=length). "
                "Shorten reasoning and text fields, and return one complete JSON object."
            )
        stripped = raw.strip()
        if not stripped:
            suffix = f" (finish_reason={finish_reason})" if finish_reason else ""
            return f"Empty response{suffix}. Return one valid JSON object."
        if "```" in raw or (not stripped.startswith("{") and "{" in stripped):
            return (
                "Markdown fence or extra prose detected. "
                "Return only one raw JSON object with no code block or surrounding text."
            )
        if exc.msg == "Extra data":
            return (
                f"Multiple JSON objects or trailing text ({exc}). "
                "Return exactly one JSON object."
            )
        return (
            f"Malformed JSON syntax ({exc}). "
            "Fix quotes, backslash escaping, commas, and closing delimiters."
        )

    @staticmethod
    def parse(
        raw: str | None, *, finish_reason: str | None = None
    ) -> tuple[AppAgentResponse | None, HardFailure | None]:
        text = "" if raw is None else raw
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            start = max(0, exc.pos - EXCERPT_LIMIT // 2)
            detail = SentryHardGuard._invalid_json_detail(text, exc, finish_reason)
            return None, _failure("invalid_json", detail, text[start:start + EXCERPT_LIMIT])
        except (TypeError, ValueError, RecursionError) as exc:
            return None, _failure("invalid_json", str(exc), str(raw))
        try:
            LinuxPlanningResponse.model_validate(data, strict=True)
            return AppAgentResponse.model_validate(data), None
        except ValidationError as exc:
            errors = exc.errors(include_url=False)
            # A union reports errors for both shapes. Show the branch used by this response.
            entry = next((e for e in errors if e["type"] not in ("model_type", "list_type")), errors[0])
            location = ".".join(map(str, entry["loc"])) or "response"
            value = entry["input"]
            if isinstance(value, dict):
                value = {"fields": list(value)}
            return None, _failure("invalid_response", f"{location}: {entry['msg']}", value)

    def check_actions(self, parsed):
        actions = parsed.action if isinstance(parsed.action, list) else [parsed.action]
        controls = self.observation.get("controls")
        # A failed observation supplies no evidence that a target does not exist.
        known_controls = None
        if isinstance(controls, list) and (controls or not self.observation.get("warnings")):
            known_controls = {str(c["control_id"]) for c in controls if "control_id" in c}
        for action in actions:
            if not action.function:
                continue
            tool = self.tools.get(action.function)
            if tool is None:
                return _failure("invalid_tool_call", f"Unregistered Linux tool: {action.function}", action.function)
            schema = tool.input_schema or {}
            try:
                # The published schema already excludes device-injected credentials.
                error = next(validator_for(schema)(schema).iter_errors(action.arguments), None)
            except Exception as exc:
                logger.warning("Could not check published schema for %s: %s", action.function, exc)
                error = None
            if error:
                where = ".".join(map(str, error.path)) or "arguments"
                return _failure("invalid_tool_call", f"{tool.tool_name}.{where}: {error.message}",
                                {tool.tool_name: action.arguments})
            if action.function == "click_control" and known_controls is not None:
                target = action.arguments.get("control_id")
                if target not in known_controls:
                    return _failure("invalid_target", "Control ID is absent from the current observation.", target)
            if action.function in ("activate_window", "get_desktop_observation"):
                # The environment may rebuild its control registry inside this batch.
                known_controls = None
        return None

    def check_results(self, action_info):
        for action in action_info.actions:
            result = action.result
            if result.status != ResultStatus.FAILURE:
                continue
            payload = result.result if isinstance(result.result, dict) else {}
            # A subprocess can print arbitrary text; its output is business feedback.
            if payload.get("exit_code") is not None:
                continue
            error = result.error or payload.get("error") or ""
            if not error:
                continue
            if self._explicit_rejection(action, str(error), payload):
                return _failure("invalid_target", str(error), {action.function: action.arguments})
        return None

    @staticmethod
    def _explicit_rejection(action, error, payload):
        if payload.get("error_type") in ("invalid_target", "invalid_action"):
            return True
        if action.function == "click_control":
            target = action.arguments.get("control_id")
            return error.endswith((
                f"Unknown control {target}; collect a fresh desktop observation",
                "ValueError: Unknown control; collect a fresh desktop observation",
            ))
        if action.function == "press_keys":
            return error.endswith("Provide PyAutoGUI key names, e.g. ['enter'] or ['ctrl', 's']")
        if action.function == "execute_command":
            return error in {
                "Command blocked by security policy. Only allow-listed commands may be executed.",
                "Command blocked by UFO security policy",
                "Malformed command.",
            } or error.startswith("Invalid working directory: ")
        return False

    def required_format(self, parsed):
        description = {"response": LinuxPlanningResponse.model_json_schema()}
        if parsed is not None:
            actions = parsed.action if isinstance(parsed.action, list) else [parsed.action]
            description["registered_tools"] = list(self.tools)
            description["tool_schemas"] = {a.function: self.tools[a.function].input_schema for a in actions
                                           if a.function in self.tools}
        return json.dumps(description, ensure_ascii=False, separators=(",", ":"))
