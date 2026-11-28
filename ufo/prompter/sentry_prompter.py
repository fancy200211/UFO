"""Prompt rendering for Linux Sentry detection, verification, and guidance."""

import base64
import json
from pathlib import Path
import re
from typing import Any

from ufo.agents.processors.schemas.sentry_schema import (
    DetectionResult,
    SOFT_FAILURE_TAXONOMY,
    VerificationResult,
    resolution_criteria_for,
)
from ufo.prompter.basic import BasicPrompter

_PLACEHOLDER = re.compile(r"\{([a-zA-Z0-9_]+)\}")


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _render(template: str, values: dict[str, str]) -> str:
    """Replace declared placeholders in one pass so injected JSON braces are never re-parsed."""
    return _PLACEHOLDER.sub(
        lambda m: values[m.group(1)] if m.group(1) in values else m.group(0),
        template,
    )


def _image_data_url(ref: dict[str, Any] | None) -> str | None:
    if not ref or not isinstance(ref, dict):
        return None
    url = ref.get("url")
    if isinstance(url, str) and url.startswith("data:image/"):
        return url
    path_str = ref.get("path")
    if not path_str:
        return None
    path = Path(path_str)
    try:
        if not path.is_file():
            return None
        raw = path.read_bytes()
    except OSError:
        return None
    if not raw:
        return None
    return "data:image/png;base64," + base64.b64encode(raw).decode("ascii")


class SentryPrompter:
    def __init__(self, prompt_path: str):
        self.templates = BasicPrompter.load_prompt_template(prompt_path)

    def hard_guidance(self, failure: Any, required_format: str) -> str:
        values = {k: str(v) for k, v in failure.model_dump().items()}
        values["required_format"] = required_format
        return _render(self.templates["hard_guidance"], values)

    def detect_messages(self, request: str, recent_steps: list[dict[str, Any]]) -> list[dict[str, Any]]:
        text = _render(
            self.templates["detect"],
            {
                "request": str(request),
                "soft_failure_taxonomy": _json(SOFT_FAILURE_TAXONOMY),
                "recent_steps": _json(recent_steps),
                "output_schema": _json(DetectionResult.model_json_schema()),
            },
        )
        return [{"role": "user", "content": text}]

    def verify_messages(
        self,
        request: str,
        original_failure: dict[str, Any],
        recovery_advice: list[str],
        recent_steps: list[dict[str, Any]],
        *,
        trigger_screenshot: dict[str, Any] | None = None,
        current_screenshot: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        criteria = resolution_criteria_for(
            original_failure.get("failure_type", ""),
            original_failure.get("labels", []),
        )
        text = _render(
            self.templates["verify"],
            {
                "request": str(request),
                "original_failure": _json(original_failure),
                "recovery_advice": _json(recovery_advice),
                "recent_steps": _json(recent_steps),
                "resolution_criteria": _json(criteria),
                "output_schema": _json(VerificationResult.model_json_schema()),
            },
        )
        content: list[dict[str, Any]] = [{"type": "text", "text": text}]
        for prefix, ref in (
            ("Failure trigger screenshot", trigger_screenshot),
            ("Current screenshot", current_screenshot),
        ):
            data_url = _image_data_url(ref)
            if data_url is not None:
                content.append({"type": "text", "text": f"{prefix}, step_id={ref['step_id']}"})
                content.append({"type": "image_url", "image_url": {"url": data_url}})
        return [{"role": "user", "content": content}]

    def soft_guidance(
        self,
        *,
        failure_type: str,
        labels: list[str],
        evidence: list[dict[str, Any]],
        diagnosis: str,
        advice: list[str],
        retrieved_experiences: list[dict[str, Any]] | None = None,
    ) -> str:
        exp_block = ""
        if retrieved_experiences:
            exp_block = "\n" + _render(
                self.templates["experience_block"],
                {"retrieved_experiences": _json(retrieved_experiences)},
            )
        return _render(
            self.templates["soft_guidance"],
            {
                "failure_type": str(failure_type),
                "labels": _json(labels),
                "evidence": _json(evidence),
                "diagnosis": str(diagnosis),
                "advice": _json(advice),
                "experience_block": exp_block,
            },
        )
