"""Lightweight async sidecar agent for Linux Sentry detection and verification."""

import asyncio
import json
import logging
from typing import Any, TypeVar

from pydantic import BaseModel, ValidationError

from config.config_loader import get_ufo_config
from ufo.agents.processors.schemas.sentry_schema import DetectionResult, VerificationResult
from ufo.llm import AgentType, llm_call
from ufo.prompter.sentry_prompter import SentryPrompter

logger = logging.getLogger(__name__)
T = TypeVar("T", bound=BaseModel)


class SentryAgent:
    """Invoke the dedicated SENTRY_AGENT route without executing task tools."""

    def __init__(self, prompt_path: str | None = None) -> None:
        resolved_path = prompt_path or get_ufo_config().sentry_agent.prompt
        self.prompter = SentryPrompter(resolved_path)

    async def _call_json(
        self, messages: list[dict[str, Any]], schema_cls: type[T]
    ) -> tuple[T | None, float | None]:
        try:
            response_text, cost = await asyncio.to_thread(
                llm_call.get_completion, messages, AgentType.SENTRY, False
            )
        except Exception as exc:
            logger.warning("Sentry LLM call failed (%s): %s", schema_cls.__name__, exc)
            return None, None
        try:
            data = json.loads(response_text)
            parsed = schema_cls.model_validate(data, strict=True)
            return parsed, cost
        except (TypeError, ValueError, json.JSONDecodeError, ValidationError) as exc:
            logger.warning("Sentry response validation failed (%s): %s", schema_cls.__name__, exc)
            return None, cost

    async def detect(
        self, request: str, recent_steps: list[dict[str, Any]]
    ) -> tuple[DetectionResult | None, float | None]:
        messages = self.prompter.detect_messages(request, recent_steps)
        return await self._call_json(messages, DetectionResult)

    async def verify(
        self,
        request: str,
        active_soft: dict[str, Any],
        recent_steps: list[dict[str, Any]],
        current_screenshot: dict[str, Any] | None = None,
    ) -> tuple[VerificationResult | None, float | None]:
        messages = self.prompter.verify_messages(
            request=request,
            original_failure=active_soft["original_failure"],
            recovery_advice=active_soft["recovery_advice"],
            recent_steps=recent_steps,
            trigger_screenshot=active_soft.get("trigger_screenshot"),
            current_screenshot=current_screenshot,
        )
        return await self._call_json(messages, VerificationResult)
