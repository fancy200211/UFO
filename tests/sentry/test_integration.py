import base64
import json
from pathlib import Path

import pytest

from aip.messages import Result
from conftest import HARD, action, images_of, picture, plan, terminal, text_of
from ufo.module.context import ContextNames


@pytest.mark.parametrize("enabled", [False, True])
def test_it_1_1_01_real_processor_registration(lab, enabled):
    from ufo.agents.processors.customized.customized_agent_processor import LinuxAgentProcessor
    from ufo.agents.processors.context.processing_context import ProcessingPhase

    session, _ = lab.session(enabled=enabled)
    agent = session.create_new_round().agent
    processor = LinuxAgentProcessor(agent, session.context)
    phases = [phase.value for phase in ProcessingPhase if phase in processor.strategies]
    expected = ["data_collection", "llm_interaction", "action_execution"]
    if enabled:
        expected.append("sentry_evaluation")
    assert phases == [*expected, "memory_update"]
    assert not lab.provider.calls and not lab.path.exists()


@pytest.mark.asyncio
async def test_it_1_2_01_planning_and_post_action_logs(rounds):
    await rounds.run(plan())
    await rounds.run(plan(action("get_desktop_observation", {})))
    await rounds.run(plan())
    assert rounds.desktop.automatic == 4
    assert [name for name, _ in rounds.desktop.actions].count("get_desktop_observation") == 1
    requests = rounds.provider.requests("plan")
    assert len(requests) == 3
    for step, request in enumerate(requests):
        batch = step + 1
        assert images_of(request) == [picture(batch), picture(batch, True)]
        assert f"Window {batch}" in text_of(request)
        for suffix, annotated in [("", False), ("_annotated", True)]:
            for phase, number in [("", batch), ("_post", batch + 1)]:
                path = Path(rounds.session.log_path) / f"action_step{step}{phase}{suffix}.png"
                assert path.read_bytes() == base64.b64decode(picture(number, annotated).split(",")[1])
        for phase, number in [("", batch), ("_post", batch + 1)]:
            path = Path(rounds.session.log_path) / f"action_step{step}{phase}_ui.json"
            metadata = json.loads(path.read_text())
            assert metadata["controls"][0]["control_id"] == str(number)
            assert "screenshot_url" not in metadata
    assert [s["step_id"] for s in rounds.state()["recent_steps"]] == [0, 1, 2]
    assert "Window 4" in rounds.state()["recent_steps"][-1]["observation"]


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid_count", [1, 2])
async def test_it_1_3_01_malformed_response_recovery(rounds, invalid_count):
    raw = '{"action": {"status": "FINISH"}, "result": "FALSE"'
    rounds.context.set(ContextNames.ROUND_RESULT, "stale candidate")
    for i in range(invalid_count):
        ctx = await rounds.run(raw)
        assert not ctx.get_failed_phases()
        assert ctx.get_local("status") == "CONTINUE" and ctx.get_local("parsed_response") is None
        assert ctx.get_local("response_text") == raw and ctx.get_local("llm_cost") == 0.25
        assert not ctx.get_local("result") and not rounds.context.get(ContextNames.ROUND_RESULT)
        assert rounds.agent.memory.length == 0 and rounds.desktop.actions == []
        assert rounds.desktop.automatic == i + 2
        assert rounds.state()["active_hard"]["error_type"] == "invalid_json"
        assert rounds.state()["recent_steps"] == []
    await rounds.run(plan())
    assert rounds.state()["active_hard"] is None and rounds.state()["pending_guidance"] is None
    assert rounds.agent.memory.length == 1
    await rounds.run(terminal(result="Final result " * 300))
    requests = rounds.provider.requests("plan")
    assert [text_of(x).count(HARD) for x in requests] == [0] + [1] * invalid_count + [0]
    assert rounds.context.get(ContextNames.SESSION_COST) == (invalid_count + 2) * 0.25
    assert rounds.context.get(ContextNames.ROUND_RESULT) == "Final result " * 300
    assert [op for op, _ in rounds.provider.calls] == ["plan"] * (invalid_count + 2)
    assert HARD not in rounds.agent.memory.to_json()
    assert HARD not in str(rounds.agent.blackboard.blackboard_to_prompt())


@pytest.mark.parametrize(("bad", "kind", "environment"), [
    (plan(action(status="UNKNOWN"), result="false"), "invalid_response", None),
    (plan([action(), action("unknown", {})], result="false"), "invalid_tool_call", None),
    (plan(action("click_control", {"control_id": "absent"})), "invalid_target", None),
    (plan(action("click_control", {"control_id": "1"})), "invalid_target",
     Result(status="failure", error="Error calling tool 'click_control': Unknown control 1; collect a fresh desktop observation")),
    (plan(), "invalid_target", Result(status="success", result={"success": False,
     "error": "Command blocked by security policy. Only allow-listed commands may be executed."})),
    (plan(action(arguments={"command": "pwd | sort"})), "invalid_target",
     Result(status="success", result={"success": False, "error": "Command blocked by UFO security policy"})),
    (plan(action("click_control", {"control_id": "1"})), "invalid_target",
     Result(status="failure", error="Error calling tool 'click_control': ValueError: Unknown control; collect a fresh desktop observation")),
])
@pytest.mark.asyncio
async def test_it_1_3_02_guard_then_corrected_action(rounds, bad, kind, environment):
    if environment is not None:
        rounds.desktop.results.append(environment)
    ctx = await rounds.run(bad)
    assert not ctx.get_failed_phases() and ctx.get_local("status") == "CONTINUE"
    assert not ctx.get_local("result") and not rounds.context.get(ContextNames.ROUND_RESULT)
    assert rounds.state()["active_hard"]["error_type"] == kind
    assert rounds.state()["recent_steps"] == []
    assert len(rounds.desktop.actions) == (1 if environment is not None else 0)
    assert len(rounds.provider.calls) == 1
    await rounds.run(plan(action("click_control", {"control_id": "2"})))
    assert rounds.state()["active_hard"] is None
    assert rounds.desktop.actions[-1] == ("click_control", {"control_id": "2"})
    assert [s["step_id"] for s in rounds.state()["recent_steps"]] == [1]
    assert kind in text_of(rounds.provider.requests("plan")[1])


@pytest.mark.parametrize("status", ["FINISH", "FAIL"])
@pytest.mark.asyncio
async def test_it_1_3_01_recover_directly_to_terminal_without_result(rounds, status):
    await rounds.run("invalid JSON")
    ctx = await rounds.run(terminal(status))
    assert not ctx.get_failed_phases() and ctx.get_local("status") == status
    assert ctx.get_local("parsed_response").result is None
    assert rounds.context.get(ContextNames.ROUND_RESULT) == ""
    assert rounds.state()["active_hard"] is None and rounds.state()["pending_guidance"] is None
    assert rounds.desktop.actions == [] and rounds.desktop.automatic == 3
    requests = rounds.provider.requests("plan")
    assert len(rounds.provider.calls) == len(requests) == 2
    repair = text_of(requests[1]).split(HARD)[1]
    assert '"result"' not in repair and '"plan"' in repair


@pytest.mark.asyncio
async def test_it_1_3_03_ordinary_failure_visible_next_round(rounds):
    rounds.desktop.results.append(Result(status="success", result={"success": False, "exit_code": 2,
                                                                    "stderr": "No such file: invoice"}))
    ctx = await rounds.run(plan(action(status="FINISH"), result="Claimed complete"))
    assert ctx.get_local("status") == "CONTINUE"
    assert rounds.state()["active_hard"] is None and rounds.state()["pending_guidance"] is None
    summary = rounds.state()["recent_steps"][0]["observation"]
    assert "No such file: invoice" in summary and "failure" in summary.lower() and "2" in summary
    await rounds.run(terminal())
    assert rounds.context.get(ContextNames.ROUND_RESULT) == ""
    request = text_of(rounds.provider.requests("plan")[1])
    assert HARD not in request and "No such file: invoice" in request


@pytest.mark.asyncio
async def test_it_1_3_04_max_tokens_truncation_guidance_and_recovery(rounds, monkeypatch):
    from types import SimpleNamespace
    from ufo.llm.base import BaseService
    from ufo.llm.llm_call import set_last_finish_reason

    original_service = rounds.provider.service

    def wrapped_service(api_type, agent_type, model_name):
        svc = original_service(api_type, agent_type, model_name)

        def complete(messages, n, stream=False):
            result = svc.chat_completion(messages, n, stream=stream)
            if len(rounds.provider.calls) == 1:
                set_last_finish_reason("length")
            return result

        return SimpleNamespace(chat_completion=complete)

    monkeypatch.setattr(BaseService, "get_service", staticmethod(wrapped_service))
    ctx = await rounds.run('{"observation": "long output cut off')
    assert not ctx.get_failed_phases() and ctx.get_local("status") == "CONTINUE"
    active = rounds.state()["active_hard"]
    assert active["error_type"] == "invalid_json"
    assert "Output truncated at max_tokens (finish_reason=length)" in active["error_detail"]
    await rounds.run(plan())
    assert rounds.state()["active_hard"] is None and rounds.state()["pending_guidance"] is None
    second_request = text_of(rounds.provider.requests("plan")[1])
    assert "Output truncated at max_tokens (finish_reason=length)" in second_request
