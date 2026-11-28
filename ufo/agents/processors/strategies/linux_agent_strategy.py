import asyncio
import json
from pathlib import Path
import traceback
from typing import List, TYPE_CHECKING


from ufo.agents.processors.app_agent_processor import AppAgentLoggingMiddleware
from ufo.agents.processors.context.processing_context import (
    ProcessingContext,
    ProcessingResult,
    ProcessingPhase,
)
from ufo.agents.processors.core.strategy_dependency import depends_on, provides
from ufo.agents.processors.schemas.actions import (
    ListActionCommandInfo,
    ActionCommandInfo,
)
from ufo.agents.processors.strategies.app_agent_processing_strategy import (
    AppActionExecutionStrategy,
    AppLLMInteractionStrategy,
    AppMemoryUpdateStrategy,
)
from ufo.agents.processors.strategies.sentry_hard_guard import SentryHardGuard
from aip.messages import Command, Result, ResultStatus
from ufo import utils
from ufo.agents.processors.strategies.processing_strategy import BaseProcessingStrategy
from ufo.agents.processors.schemas.response_schema import AppAgentResponse
from ufo.llm import AgentType
from ufo.llm.llm_call import pop_last_finish_reason
from ufo.module.context import ContextNames
from ufo.agents.processors.schemas.sentry_schema import task_state

if TYPE_CHECKING:
    from ufo.agents.agent.customized_agent import LinuxAgent


async def collect_linux_observation(context, logger, *, cached=None, post_action=False):
    """Capture one batch or materialize the cached batch under the planning step's log names."""
    step = context.get("session_step", 0)
    try:
        if cached is not None:
            if not cached["clean_screenshot_url"]:
                return cached.copy()
            clean_url = cached["clean_screenshot_url"]
            annotated_url = cached["annotated_screenshot_url"]
            metadata = cached["desktop_observation"]
        else:
            results = await context.global_context.command_dispatcher.execute_commands([
                Command(tool_name="get_desktop_observation", parameters={}, tool_type="data_collection")
            ])
            if not results or results[0].status != ResultStatus.SUCCESS:
                raise RuntimeError(results[0].error if results else "No desktop observation returned")
            observation = results[0].result
            if not isinstance(observation, dict) or not observation.get("screenshot_url"):
                raise ValueError("Desktop observation has no screenshot")
            clean_url = observation["screenshot_url"]
            annotated_url = observation["annotated_screenshot_url"]
            metadata = {k: v for k, v in observation.items() if not k.endswith("screenshot_url")}
        directory = Path(context.get("log_path"))
        directory.mkdir(parents=True, exist_ok=True)
        suffix = "_post" if post_action else ""
        prefix = directory / f"action_step{step}{suffix}"
        clean_path, annotated_path = str(prefix) + ".png", str(prefix) + "_annotated.png"
        utils.save_image_string(clean_url, clean_path)
        utils.save_image_string(annotated_url, annotated_path)
        Path(str(prefix) + "_ui.json").write_text(
            json.dumps(metadata, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        return {"step_id": cached["step_id"] if cached is not None else step,
                "clean_screenshot_path": clean_path, "annotated_screenshot_path": annotated_path,
                "clean_screenshot_url": clean_url, "annotated_screenshot_url": annotated_url,
                "desktop_observation": metadata}
    except Exception as exc:
        logger.warning("Linux desktop observation failed: %s", exc)
        return {"step_id": step, "clean_screenshot_path": "", "annotated_screenshot_path": "",
                "clean_screenshot_url": None, "annotated_screenshot_url": None,
                "desktop_observation": {"ui_tree": [], "controls": [], "warnings": [str(exc)]}}


@depends_on("log_path", "session_step")
@provides("clean_screenshot_path", "annotated_screenshot_path", "clean_screenshot_url", "annotated_screenshot_url", "desktop_observation")
class LinuxDesktopCollectionStrategy(BaseProcessingStrategy):
    """Provide one consistent observation to the planner and its normal memory log."""

    def __init__(self, fail_fast=True, *, sentry_enabled=False):
        super().__init__(fail_fast=fail_fast)
        self.sentry_enabled = sentry_enabled

    async def execute(self, agent, context):
        state = task_state(context.global_context) if self.sentry_enabled else None
        cached = state["latest_observation"] if state is not None else None
        batch = await collect_linux_observation(context, self.logger, cached=cached)
        if state is not None and cached is None:
            state["latest_observation"] = batch
        return ProcessingResult(success=True, phase=ProcessingPhase.DATA_COLLECTION,
                                data={k: v for k, v in batch.items() if k != "step_id"})


@depends_on("request")
@provides(
    "parsed_response",
    "response_text",
    "llm_cost",
    "prompt_message",
    "action",
    "thought",
    "comment",
)
class LinuxLLMInteractionStrategy(AppLLMInteractionStrategy):
    """
    Strategy for LLM interaction with Linux Agent specific prompting.

    This strategy handles:
    - Context-aware prompt construction with app-specific data
    - Control information integration in prompts
    - LLM interaction with retry logic
    - Response parsing and validation
    """

    def __init__(self, fail_fast: bool = True, *, sentry_enabled: bool = False) -> None:
        """
        Initialize App Agent LLM interaction strategy.
        :param fail_fast: Whether to raise exceptions immediately on errors
        """
        super().__init__(fail_fast=fail_fast)
        self.sentry_enabled = sentry_enabled

    async def execute(
        self, agent: "LinuxAgent", context: ProcessingContext
    ) -> ProcessingResult:
        """
        Execute LLM interaction for Linux Agent.
        :param agent: The LinuxAgent instance
        :param context: Processing context with control and screenshot data
        :return: ProcessingResult with parsed response and cost
        """
        try:
            request = context.get("request")
            plan = self._get_prev_plan(agent)

            # Build comprehensive prompt
            self.logger.info("Building Linux Agent prompt")
            # Get blackboard context
            blackboard_prompt = []
            if not agent.blackboard.is_empty():
                blackboard_prompt = agent.blackboard.blackboard_to_prompt()

            state = task_state(context.global_context) if self.sentry_enabled else None
            guidance = state["pending_guidance"] if state is not None else None
            prompt_message = agent.message_constructor(
                dynamic_examples=[],
                dynamic_knowledge="",
                plan=plan,
                request=request,
                blackboard_prompt=blackboard_prompt,
                last_success_actions=self._get_last_success_actions(agent=agent),
                screenshot_url=context.get_local("clean_screenshot_url"),
                annotated_screenshot_url=context.get_local("annotated_screenshot_url"),
                desktop_observation=context.get_local("desktop_observation", {}),
                **({"sentry_guidance": guidance["text"]} if guidance else {}),
            )

            # Get LLM response
            self.logger.info("Getting LLM response for Linux Agent")
            if self.sentry_enabled:
                if guidance:
                    state["pending_guidance"] = None
                # The planner gets exactly one response per step. Keep returned cost even on parse errors.
                def _call_planner():
                    pop_last_finish_reason()
                    text, cost = agent.get_response(prompt_message, AgentType.APP, True)
                    return text, cost, pop_last_finish_reason()

                response_text, llm_cost, finish_reason = await asyncio.to_thread(_call_planner)
                parsed_response, error = SentryHardGuard.parse(
                    response_text, finish_reason=finish_reason
                )
                if error is not None:
                    return ProcessingResult(success=True, phase=ProcessingPhase.LLM_INTERACTION, data={
                        "response_text": response_text, "llm_cost": llm_cost, "prompt_message": prompt_message,
                        "parsed_response": None, "sentry_hard_failure": error,
                    })
                agent.print_response(parsed_response, print_action=False)
            else:
                response_text, llm_cost = await self._get_llm_response(agent, prompt_message)
                parsed_response = self._parse_app_response(agent, response_text)

            return ProcessingResult(
                success=True,
                data={
                    "parsed_response": parsed_response,
                    "response_text": response_text,
                    "llm_cost": llm_cost,
                    "prompt_message": prompt_message,
                    **parsed_response.model_dump(),
                },
                phase=ProcessingPhase.LLM_INTERACTION,
            )

        except Exception as e:
            error_msg = f"App LLM interaction failed: {str(e)}"
            self.logger.error(error_msg)
            return self.handle_error(e, ProcessingPhase.LLM_INTERACTION, context)


class LinuxActionExecutionStrategy(AppActionExecutionStrategy):
    """
    Strategy for executing actions in Linux Agent.

    This strategy handles:
    - Action execution based on parsed LLM response
    - Result capturing and error handling
    """

    def __init__(self, fail_fast: bool = True, *, sentry_enabled: bool = False) -> None:
        """
        Initialize Linux action execution strategy.
        :param fail_fast: Whether to raise exceptions immediately on errors
        """
        super().__init__(fail_fast=fail_fast)
        self.sentry_enabled = sentry_enabled

    async def execute(
        self, agent: "LinuxAgent", context: ProcessingContext
    ) -> ProcessingResult:
        """
        Execute Linux Agent actions.
        :param agent: The AppAgent instance
        :param context: Processing context with response and control data
        :return: ProcessingResult with execution results
        """
        try:
            # Step 1: Extract context variables
            parsed_response: AppAgentResponse = context.get_local("parsed_response")
            command_dispatcher = context.global_context.command_dispatcher
            guard = None
            if self.sentry_enabled:
                failure = context.get_local("sentry_hard_failure")
                if failure is not None:
                    return self._hard_failure_result(context, failure)
                guard = SentryHardGuard.for_context(agent, context)
                failure = guard.check_actions(parsed_response)
                if failure is not None:
                    proposed = parsed_response.action
                    withheld = proposed if isinstance(proposed, list) else [proposed]
                    for act in withheld:
                        act.result = Result(status=ResultStatus.SKIPPED, error="Action batch was not executed.")
                    return self._hard_failure_result(context, failure, ListActionCommandInfo(withheld))

            if not parsed_response:
                return ProcessingResult(
                    success=True,
                    data={"message": "No response available for action execution"},
                    phase=ProcessingPhase.ACTION_EXECUTION,
                )

            # Execute the action
            execution_results = await self._execute_app_action(
                command_dispatcher, parsed_response.action
            )

            # Create action info for memory
            actions = self._create_action_info(
                parsed_response.action,
                execution_results,
            )

            # Print action info
            action_info = ListActionCommandInfo(actions)
            action_info.color_print()
            if guard is not None:
                failure = guard.check_results(action_info)
                if failure is not None:
                    return self._hard_failure_result(context, failure, action_info, execution_results)

            # Create control log
            control_log = action_info.get_target_info()

            status = (
                parsed_response.action.status
                if isinstance(parsed_response.action, ActionCommandInfo)
                else action_info.status
            )
            if status != "FAIL" and any(a.result.status != ResultStatus.SUCCESS for a in actions):
                status = "CONTINUE"
            if guard is not None and status in ("FINISH", "FAIL") and not parsed_response.result:
                # A four-field terminal response supersedes any earlier provisional result.
                context.global_context.set(ContextNames.ROUND_RESULT, "")

            return ProcessingResult(
                success=True,
                data={
                    "execution_result": execution_results,
                    "action_info": action_info,
                    "control_log": control_log,
                    "status": status,
                },
                phase=ProcessingPhase.ACTION_EXECUTION,
            )

        except Exception as e:

            error_msg = f"App action execution failed: {str(traceback.format_exc())}"
            self.logger.error(error_msg)
            return self.handle_error(e, ProcessingPhase.ACTION_EXECUTION, context)

    @staticmethod
    def _hard_failure_result(context, failure, action_info=None, execution_results=None):
        parsed = context.get_local("parsed_response")
        context.global_context.set(ContextNames.ROUND_RESULT, "")
        return ProcessingResult(success=True, phase=ProcessingPhase.ACTION_EXECUTION, data={
            "sentry_hard_failure": failure, "status": "CONTINUE", "result": None,
            "parsed_response": parsed.model_copy(update={"result": None}) if parsed is not None else None,
            "execution_result": execution_results or [], "action_info": action_info,
            "control_log": action_info.get_target_info() if action_info else [],
        })

    def _create_action_info(
        self,
        actions: ActionCommandInfo | List[ActionCommandInfo],
        execution_results: List[Result],
    ) -> List[ActionCommandInfo]:
        """
        Create action information for memory tracking.
        :param control_info: List of filtered controls
        :param response: Parsed response
        :param execution_result: Execution results
        :return: ActionCommandInfo object
        """
        actions = [actions] if isinstance(actions, ActionCommandInfo) else (actions or [])
        results = iter(execution_results or [])
        for action in actions:
            if not action.function:
                action.result = Result(status=ResultStatus.SUCCESS, result="No action taken.")
                continue
            result = next(results, None)
            if result is None:
                result = Result(status=ResultStatus.FAILURE, error="Missing execution result")
            payload = result.result
            if isinstance(payload, dict) and (payload.get("success") is False or payload.get("exit_code", 0) not in (0, None)):
                result.status = ResultStatus.FAILURE
                result.error = str(payload.get("error") or payload.get("stderr") or f"Command exited with {payload.get('exit_code')}")
            action.result = result
        return actions


@depends_on("session_step")
@provides("additional_memory", "memory_item", "updated_blackboard")
class LinuxMemoryUpdateStrategy(AppMemoryUpdateStrategy):
    async def execute(self, agent, context):
        if context.get_local("parsed_response") is None:
            return ProcessingResult(success=True, phase=ProcessingPhase.MEMORY_UPDATE, data={
                "additional_memory": None, "memory_item": None, "updated_blackboard": False,
            })
        return await super().execute(agent, context)


class LinuxLoggingMiddleware(AppAgentLoggingMiddleware):
    """
    Specialized logging middleware for Linux Agent with enhanced contextual information.
    """

    async def on_error(self, processor, error):
        await super().on_error(processor, error)
        # The shared logger does not set a status. An empty Linux status maps to
        # a terminal None state, which otherwise looks like successful completion.
        context = processor.processing_context
        context.set_local("status", "FAIL")
        context.set_local("result", str(error))
        context.global_context.set(ContextNames.ROUND_RESULT, str(error))
        from config.config_loader import get_ufo_config
        if get_ufo_config().sentry_agent.enabled:
            from ufo.agents.processors.strategies.sentry_evaluation_strategy import mark_incomplete

            mark_incomplete(
                context.global_context,
                f"Task failed with error before recovery verification completed: {error}",
            )

    def starting_message(self, context: ProcessingContext) -> str:
        """
        Return the starting message of the agent.
        :param context: Processing context with round and step information
        :return: Starting message string
        """

        # Try both global and local context for request
        request = (
            context.get("request") or context.get_local("request") or "Unknown Request"
        )

        return (
            f"Completing the user request: [bold cyan]{request}[/bold cyan] on Linux."
        )
