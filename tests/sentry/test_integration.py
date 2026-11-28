import base64
import json
from pathlib import Path

import pytest

from aip.messages import Result
from conftest import HARD, action, images_of, picture, plan, terminal, text_of
from ufo.module.context import ContextNames

_NORMAL_DETECT = {
    "failure_type": "no_failure", "labels": [], "evidence": [],
    "diagnosis": "Progressing normally.", "advice": [],
}
_SOFT_FAULT = {
    "failure_type": "progress_failure", "labels": ["repetition_or_looping"],
    "evidence": [{"step_id": 0, "detail": "Repeated action"}],
    "diagnosis": "Repeated inspection", "advice": ["Select a candidate."],
}


def _verify_resp(step_id, resolved=True):
    return {
        "recovery_status": "resolved" if resolved else "unresolved",
        "evidence": [{"step_id": step_id, "detail": "Observed state"}],
        "diagnosis": "Resolved" if resolved else "Still looping",
        "advice": [] if resolved else ["Try alternative path."],
    }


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
    await rounds.run(plan(), detect=_NORMAL_DETECT)
    await rounds.run(plan(action("get_desktop_observation", {})), detect=_NORMAL_DETECT)
    await rounds.run(plan(), detect=_NORMAL_DETECT)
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
    assert rounds.provider.requests("detect") == []
    await rounds.run(plan(), detect=_NORMAL_DETECT)
    assert rounds.state()["active_hard"] is None and rounds.state()["pending_guidance"] is None
    assert rounds.agent.memory.length == 1
    await rounds.run(terminal(result="Final result " * 300))
    requests = rounds.provider.requests("plan")
    assert [text_of(x).count(HARD) for x in requests] == [0] + [1] * invalid_count + [0]
    assert rounds.context.get(ContextNames.SESSION_COST) == (invalid_count + 3) * 0.25
    assert rounds.context.get(ContextNames.ROUND_RESULT) == "Final result " * 300
    assert [op for op, _ in rounds.provider.calls] == ["plan"] * invalid_count + ["plan", "detect", "plan"]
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
    await rounds.run(plan(action("click_control", {"control_id": "2"})), detect=_NORMAL_DETECT)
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
    ctx = await rounds.run(plan(action(status="FINISH"), result="Claimed complete"), detect=_NORMAL_DETECT)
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
    await rounds.run(plan(), detect=_NORMAL_DETECT)
    assert rounds.state()["active_hard"] is None and rounds.state()["pending_guidance"] is None
    second_request = text_of(rounds.provider.requests("plan")[1])
    assert "Output truncated at max_tokens (finish_reason=length)" in second_request


@pytest.mark.asyncio
async def test_it_2_1_01_sentry_agent_route_and_cost(lab, tmp_path):
    import base64
    from config.config_loader import get_ufo_config
    from ufo.agents.agent.sentry_agent import SentryAgent
    from ufo.llm import AgentType
    from ufo.llm.config_helper import get_agent_config
    from conftest import images_of, picture, text_of

    lab.configure(enabled=True)
    cfg = get_ufo_config()
    cfg.sentry_agent.api_model = "sentry-custom-model"
    assert get_agent_config(AgentType.SENTRY)["API_MODEL"] == "sentry-custom-model"

    # Construction must not issue any model request.
    sentry = SentryAgent()
    session, _ = lab.session(enabled=True)
    assert session._agent.sentry_agent is not None
    assert not lab.provider.calls

    lab.provider.scripts["detect"].extend([
        {"failure_type": "progress_failure", "labels": ["repetition_or_looping"],
         "evidence": [{"step_id": 0, "detail": "Repeated action"}],
         "diagnosis": "Loop detected", "advice": ["Switch strategy"]},
        "{invalid json",
        RuntimeError("provider offline"),
    ])
    steps = [{"step_id": 0, "reasoning": "Try again", "action": {"raw": "pwd"}, "observation": "same"}]
    detected, cost1 = await sentry.detect("Finish task", steps)
    assert detected is not None and detected.failure_type == "progress_failure" and cost1 == 0.25
    assert not images_of(lab.provider.requests("detect")[0])

    bad_detect, cost2 = await sentry.detect("Finish task", steps)
    assert bad_detect is None and cost2 == 0.25  # Cost preserved on parse failure.

    err_detect, cost3 = await sentry.detect("Finish task", steps)
    assert err_detect is None and cost3 is None  # No fabricated cost on call failure.

    img_path = tmp_path / "shot.png"
    img_path.write_bytes(base64.b64decode(picture(1).split(",")[1]))
    active_soft = {
        "event_id": "evt-1",
        "original_failure": {
            "failure_type": "progress_failure", "labels": ["repetition_or_looping"],
            "evidence": [{"step_id": 0, "detail": "Repeated"}], "diagnosis": "Loop detected",
        },
        "recovery_advice": ["Switch strategy"],
        "trigger_screenshot": {"step_id": 0, "path": str(img_path)},
    }
    lab.provider.scripts["verify"].append({
        "recovery_status": "resolved",
        "evidence": [{"step_id": 5, "detail": "New screen"}],
        "diagnosis": "Loop resolved",
        "advice": [],
    })
    verified, vcost = await sentry.verify(
        "Finish task", active_soft, steps, current_screenshot={"step_id": 5, "path": str(img_path)}
    )
    assert verified is not None and verified.recovery_status == "resolved" and vcost == 0.25
    verify_req = lab.provider.requests("verify")[0]
    assert len(images_of(verify_req)) == 2
    assert "EvaluationSubsore" not in text_of(verify_req)


@pytest.mark.asyncio
async def test_it_2_2_01_soft_recovery_with_hard_interruption(rounds):
    from conftest import SOFT

    # Step 0: soft trigger.
    ctx0 = await rounds.run(plan(), detect=_SOFT_FAULT)
    assert ctx0.get_local("verified_recovery") is None
    assert rounds.state()["active_soft"]["recovery_count"] == 0

    # Steps 1, 2: valid recovery steps #1, #2 (no detect called).
    await rounds.run(plan())
    await rounds.run(plan())
    assert rounds.state()["active_soft"]["recovery_count"] == 2

    # Step 3: hard failure suspends active_soft without resetting count.
    await rounds.run("{broken json")
    assert rounds.state()["active_soft"]["status"] == "pending"
    assert rounds.state()["active_soft"]["recovery_count"] == 2

    # Step 4 (#3), Step 5 (#4), Step 6 (#5 -> verify -> resolved).
    await rounds.run(plan())
    assert rounds.state()["active_soft"]["status"] == "recovering"
    assert rounds.state()["active_soft"]["recovery_count"] == 3
    await rounds.run(plan())
    ctx6 = await rounds.run(plan(), verify=_verify_resp(6, resolved=True))
    snapshot = ctx6.get_local("verified_recovery")
    assert snapshot is not None and snapshot["verification"]["recovery_status"] == "resolved"
    assert [s["step_id"] for s in snapshot["recent_steps"]] == [1, 2, 4, 5, 6]
    assert rounds.state()["active_soft"] is None
    assert rounds.state()["last_verification"]["status"] == "resolved"

    # Subsequent round must not regenerate verified_recovery from last_verification.
    ctx7 = await rounds.run(plan(), detect=_NORMAL_DETECT)
    assert ctx7.get_local("verified_recovery") is None

    plan_reqs = [text_of(r) for r in rounds.provider.requests("plan")]
    assert [i for i, t in enumerate(plan_reqs) if SOFT in t] == [1]
    assert [i for i, t in enumerate(plan_reqs) if HARD in t] == [4]
    assert len(rounds.provider.requests("detect")) == 2  # trigger + step 7 after cleared
    assert len(rounds.provider.requests("verify")) == 1
    # 8 plan + 2 detect + 1 verify = 11 calls * 0.25
    assert rounds.context.get(ContextNames.SESSION_COST) == 11 * 0.25


@pytest.mark.parametrize("image_count", [0, 1, 2])
@pytest.mark.asyncio
async def test_it_2_2_02_consecutive_windows_and_missing_images(rounds, image_count):
    from conftest import SOFT

    if image_count < 2:
        rounds.desktop.missing_images.add(2)  # Trigger post-observation.
    if image_count == 0:
        rounds.desktop.missing_images.update([7, 12, 17])

    await rounds.run(plan(), detect=_SOFT_FAULT)
    original_failure = rounds.state()["active_soft"]["original_failure"]
    original_shot = rounds.state()["active_soft"]["trigger_screenshot"]

    # Window 1 (steps 1..5): unresolved -> new guidance queued once.
    for _ in range(4):
        await rounds.run(plan())
    ctx5 = await rounds.run(plan(), verify=_verify_resp(5, resolved=False))
    assert ctx5.get_local("verified_recovery") is None
    assert rounds.state()["last_verification"]["status"] == "unresolved"
    assert rounds.state()["active_soft"]["recovery_count"] == 0
    assert rounds.state()["active_soft"]["original_failure"] == original_failure
    assert rounds.state()["active_soft"]["trigger_screenshot"] == original_shot

    # Window 2 (steps 6..10): verify raises exception -> unverified, no guidance replay.
    for _ in range(4):
        await rounds.run(plan())
    ctx10 = await rounds.run(plan(), verify=RuntimeError("verify offline"))
    assert ctx10.get_local("verified_recovery") is None
    assert rounds.state()["last_verification"]["status"] == "unverified"
    assert rounds.state()["active_soft"]["recovery_count"] == 0
    assert rounds.state()["pending_guidance"] is None

    # Window 3 (steps 11..15): resolved.
    for _ in range(4):
        await rounds.run(plan())
    ctx15 = await rounds.run(plan(), verify=_verify_resp(15, resolved=True))
    assert ctx15.get_local("verified_recovery") is not None
    assert rounds.state()["active_soft"] is None

    verify_reqs = rounds.provider.requests("verify")
    assert len(verify_reqs) == 3
    assert [len(images_of(req)) for req in verify_reqs] == [image_count] * 3
    plan_reqs = [text_of(r) for r in rounds.provider.requests("plan")]
    assert [i for i, t in enumerate(plan_reqs) if SOFT in t] == [1, 6]


@pytest.mark.parametrize("mode", ["no_soft", "mid_window", "fifth_step", "pseudo_finish"])
@pytest.mark.asyncio
async def test_it_2_2_03_finish_priority_and_pseudo_finish(rounds, mode):
    if mode == "no_soft":
        ctx = await rounds.run(terminal())
        assert ctx.get_local("status") == "FINISH"
        assert ctx.get_local("verified_recovery") is None
        assert not rounds.provider.requests("detect") and not rounds.provider.requests("verify")
    elif mode in ("mid_window", "fifth_step"):
        await rounds.run(plan(), detect=_SOFT_FAULT)
        extra = 2 if mode == "mid_window" else 4
        for _ in range(extra):
            await rounds.run(plan())
        ctx = await rounds.run(terminal())
        assert ctx.get_local("status") == "FINISH"
        assert ctx.get_local("verified_recovery") is None
        assert rounds.state()["active_soft"] is None
        assert rounds.state()["last_verification"]["status"] == "incomplete"
        assert not rounds.provider.requests("verify")
    else:
        ctx_bad = await rounds.run(terminal(plan="not-a-list"))
        assert ctx_bad.get_local("status") == "CONTINUE"
        assert rounds.state()["active_hard"]["error_type"] == "invalid_response"
        ctx_ok = await rounds.run(terminal())
        assert ctx_ok.get_local("status") == "FINISH"
        assert not rounds.provider.requests("detect") and not rounds.provider.requests("verify")


@pytest.mark.parametrize("detect_outcome", [_NORMAL_DETECT, RuntimeError("detect offline"), "{bad json"])
@pytest.mark.asyncio
async def test_it_2_2_04_detection_no_failure_and_error_isolation(rounds, detect_outcome):
    ctx = await rounds.run(plan(), detect=detect_outcome)
    assert not ctx.get_failed_phases()
    assert ctx.get_local("status") == "CONTINUE"
    assert rounds.state()["active_soft"] is None
    assert rounds.state()["pending_guidance"] is None
    assert rounds.state()["last_verification"] is None
    expected_cost = 0.25 if isinstance(detect_outcome, Exception) else 0.50
    assert rounds.context.get(ContextNames.SESSION_COST) == expected_cost


@pytest.mark.parametrize("ending", ["fail", "step_limit", "cancel"])
@pytest.mark.asyncio
async def test_it_2_2_05_termination_cleanup_incomplete(rounds, monkeypatch, ending):
    import asyncio
    from config.config_loader import get_ufo_config

    if ending == "step_limit":
        monkeypatch.setattr(get_ufo_config().system, "max_step", 2)

    await rounds.run(plan(), detect=_SOFT_FAULT)
    assert rounds.state()["active_soft"] is not None

    if ending == "fail":
        ctx = await rounds.run(terminal("FAIL", result="Cannot continue"))
        assert ctx.get_local("status") == "FAIL"
    elif ending == "step_limit":
        await rounds.run(plan())
    else:
        rounds.desktop.block_action = 2
        task = asyncio.create_task(rounds.run(plan()))
        await asyncio.wait_for(rounds.desktop.waiting.wait(), 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert rounds.state()["active_soft"] is None
    assert rounds.state()["pending_guidance"] is None
    assert rounds.state()["last_verification"]["status"] == "incomplete"
    assert not rounds.provider.requests("verify")
