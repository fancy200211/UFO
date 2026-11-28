from copy import deepcopy
import json
from pathlib import Path

import pytest
import yaml

from aip.messages import MCPToolInfo, Result, ResultStatus
from config.config_loader import ConfigLoader
from ufo.agents.processors.schemas.actions import ListActionCommandInfo
from ufo.agents.processors.schemas.response_schema import AppAgentResponse
from ufo.module.context import Context, ContextNames
from conftest import ROOT, TOOLS, action, observation, plan, terminal


@pytest.mark.parametrize("layout", ["legacy", "absent", "override"])
def test_ut_1_1_01_configuration(tmp_path, monkeypatch, layout):
    app = {"API_TYPE": "aoai", "API_BASE": "https://example.invalid", "API_VERSION": "v1",
           "API_MODEL": "planner", "API_DEPLOYMENT_ID": "planner", "API_KEY": "fixture",
           "USE_RESPONSES": False}
    settings = {"APP_AGENT": app}
    directory = tmp_path / ("ufo/config" if layout == "legacy" else "config/ufo")
    directory.mkdir(parents=True)
    if layout == "override":
        settings["SENTRY_AGENT"] = {"ENABLED": True, "API_DEPLOYMENT_ID": "review",
                                    "PROMPT": "prompts/override.yaml", "PLAYBOOK_PATH": "state/custom.json",
                                    "PLAYBOOK_TOP_K": 2}
    (directory / "agents.yaml").write_text(yaml.safe_dump(settings))
    monkeypatch.chdir(tmp_path)
    cfg = ConfigLoader(str(tmp_path / "config")).load_ufo_config()
    sentry = cfg.sentry_agent
    deploy = "review" if layout == "override" else "planner"
    assert sentry.enabled is (layout == "override")
    assert sentry.api_key == "fixture" and sentry.api_model == deploy
    assert sentry.api_base == f"https://example.invalid/openai/deployments/{deploy}/chat/completions?api-version=v1"
    assert cfg.app_agent.api_model == "planner"
    assert sentry.playbook_top_k == (2 if layout == "override" else 3)
    expected = "state/custom.json" if layout == "override" else "data/sentry/playbook.json"
    assert Path(sentry.playbook_path) == ROOT / expected
    prompt = "prompts/override.yaml" if layout == "override" else "ufo/prompts/sentry.yaml"
    assert Path(sentry.prompt) == ROOT / prompt


@pytest.mark.parametrize(("key", "new"), [(ContextNames.ID, 2), (ContextNames.CURRENT_ROUND_ID, 9),
                                         (ContextNames.REQUEST, "A new request")])
def test_ut_1_1_02_task_state_and_reset(lab, key, new):
    from ufo.agents.processors.schemas.sentry_schema import task_state

    session, _ = lab.session()
    ctx, other = session.context, Context()
    assert ctx.get(ContextNames.SENTRY_STATE) == other.get(ContextNames.SENTRY_STATE) == {}
    state = task_state(ctx)
    state["recent_steps"].append({"step_id": 0})
    state["pending_guidance"] = {"kind": "hard", "text": "previous task"}
    assert other.get(ContextNames.SENTRY_STATE) == {}
    assert task_state(ctx) is state
    ctx.set(key, new)
    fresh = task_state(ctx)
    assert fresh is not state
    assert fresh["task_key"] == {"session_id": ctx.get(ContextNames.ID),
                                 "round_id": ctx.get(ContextNames.CURRENT_ROUND_ID),
                                 "request": ctx.get(ContextNames.REQUEST)}
    assert fresh["recent_steps"] == []
    assert all(fresh[k] is None for k in ("active_soft", "active_hard", "pending_guidance",
                                          "latest_observation", "last_verification"))
    lab.path.write_text('{"version":1,"entries":[]}')
    session.reset()
    assert ctx.get(ContextNames.SENTRY_STATE) == {}
    assert lab.path.read_text() == '{"version":1,"entries":[]}'


def test_ut_1_2_01_compact_step_limits_and_evidence():
    from ufo.agents.processors.strategies.sentry_evaluation_strategy import make_compact_step

    raw = plan([action(arguments={"command": "echo " + "X" * 4000}),
                action("click_control", {"control_id": "1"})], thought="Start " + "a" * 1800 + " end")
    parsed = AppAgentResponse.model_validate(raw)
    parsed.action[0].result = Result(status="success", result={"stdout": "head" + "b" * 6000 + "tail",
                                                              "exit_code": 0})
    parsed.action[1].result = Result(status="failure", error="Missing target file",
                                     result={"stderr": "Read error", "exit_code": 17})
    ui = observation(1)
    ui["ui_tree"].append({"name": "PRIVATE-TREE", "children": ["c" * 9000]})
    original = deepcopy((parsed.model_dump(), ui))
    step = make_compact_step(7, parsed, ListActionCommandInfo(parsed.action), ui).model_dump()
    assert set(step) == {"step_id", "reasoning", "action", "observation"} and step["step_id"] == 7
    for value, limit in [(step["reasoning"], 600), (step["action"]["raw"], 1200),
                         (step["observation"], 2000)]:
        assert len(value) <= limit and "[truncated; original_chars=" in value
    assert step["reasoning"].startswith("Start ") and step["reasoning"].endswith(" end")
    for name in ("execute_command", "click_control"):
        assert name in step["action"]["raw"] and name in step["observation"]
    for token in ("success", "failure", "missing target file", "17", "window 1", "button 1"):
        assert token in step["observation"].lower()
    assert "Planner statement" not in step["observation"] and "PRIVATE-TREE" not in str(step)
    assert original == (parsed.model_dump(), ui)


@pytest.mark.asyncio
async def test_ut_1_2_02_cache_replaces_entire_batch(rounds):
    from ufo.agents.processors.strategies.sentry_evaluation_strategy import screenshot_ref

    normal = {"failure_type": "no_failure", "labels": [], "evidence": [], "diagnosis": "OK.", "advice": []}
    await rounds.run(plan(), detect=normal)
    cache = rounds.state()["latest_observation"]
    ref = screenshot_ref(cache)
    assert ref == {"step_id": 0, "path": cache["clean_screenshot_path"]}
    first_bytes = Path(ref["path"]).read_bytes()
    await rounds.run(plan(), detect=normal)
    second = rounds.state()["latest_observation"]
    assert second["step_id"] == 1 and second["desktop_observation"]["controls"][0]["control_id"] == "3"
    assert Path(second["clean_screenshot_path"]).read_bytes() != first_bytes
    rounds.desktop.missing_images.add(4)
    await rounds.run(plan(), detect=normal)
    blank = rounds.state()["latest_observation"]
    assert screenshot_ref(blank) is None
    assert blank["clean_screenshot_url"] is blank["annotated_screenshot_url"] is None
    assert blank["clean_screenshot_path"] == blank["annotated_screenshot_path"] == ""
    assert blank["desktop_observation"]["controls"] == [] and blank["desktop_observation"]["warnings"]
    assert ref["step_id"] == 0 and Path(ref["path"]).read_bytes() == first_bytes


@pytest.mark.parametrize(("value", "expected"), [
    ("not JSON", "invalid_json"), ("{}\nextra", "invalid_json"),
    ("[]", "invalid_response"), ({"action": action()}, "invalid_response"),
    ({k: v for k, v in plan().items() if k != "plan"}, "invalid_response"),
    (plan(plan=[3]), "invalid_response"), (plan([]), "invalid_response"),
    (plan({"function": "execute_command", "status": "CONTINUE"}), "invalid_response"),
    (plan(action(status="PENDING")), "invalid_response"), (terminal(result=42), "invalid_response"),
    (plan(action("unknown", {})), "invalid_tool_call"), (plan(action(arguments={})), "invalid_tool_call"),
    (plan(action(arguments={"command": "pwd", "timeout": True})), "invalid_tool_call"),
    (plan(action("press_keys", {"keys": [7]})), "invalid_tool_call"),
    (plan(action("click_control", {"control_id": "99"})), "invalid_target"),
    (terminal(), None), (terminal("FAIL"), None), (terminal("FAIL", result="  "), None),
    (terminal("FAIL", result="Cannot open file"), None),
    (plan([action(), action("", {}, "FINISH")]), None),
])
def test_ut_1_3_01_four_hard_errors(value, expected):
    from ufo.agents.processors.strategies.sentry_hard_guard import SentryHardGuard
    from ufo.prompter.sentry_prompter import SentryPrompter

    tools = [MCPToolInfo(**item) for item in TOOLS]
    guard = SentryHardGuard(tools, observation(1))
    raw = value if isinstance(value, str) else json.dumps(value)
    parsed, failure = guard.parse(raw)
    if failure is None:
        failure = guard.check_actions(parsed)
    if expected is None:
        assert failure is None
        return
    assert failure.error_type == expected and failure.error_detail and failure.invalid_excerpt
    guidance = SentryPrompter(str(ROOT / "ufo/prompts/sentry.yaml")).hard_guidance(failure, guard.required_format(parsed))
    for part in (expected, failure.error_detail, failure.invalid_excerpt, "observation", "thought",
                 "function", "arguments", "plan", "FINISH"):
        assert part in guidance
    if expected == "invalid_tool_call" and "unknown" not in raw:
        assert "properties" in guidance


def test_ut_1_3_01_prompt_example_and_repair_schema_agree():
    from ufo.agents.processors.strategies.sentry_hard_guard import SentryHardGuard

    examples = yaml.safe_load((ROOT / "ufo/prompts/third_party/linux_agent_example.yaml").read_text())
    response = examples["example5"]["Response"]
    guard = SentryHardGuard([], {})
    assert response["action"]["status"] == "FINISH" and "result" not in response
    parsed, error = guard.parse(json.dumps(response))
    assert error is None and parsed.result is None and guard.check_actions(parsed) is None
    for candidate in (None, parsed):
        schema = json.loads(guard.required_format(candidate))["response"]
        assert set(schema["properties"]) == set(schema["required"]) == set(response)


@pytest.mark.parametrize("actual", [
    Result(status="success", result={"success": False, "error": "File missing"}),
    Result(status="failure", result={"exit_code": 1, "stderr": "Missing file"}),
    Result(status="failure", error="Connection refused"),
    Result(status="failure", result={"exit_code": 1, "stderr": "Unknown control 1; collect a fresh desktop observation"}),
])
def test_ut_1_3_02_model_facing_schema_and_ordinary_failure(actual):
    from ufo.agents.processors.strategies.sentry_hard_guard import SentryHardGuard

    # Computer.register_one_mcp_server removes client-injected api_key before publishing TOOLS.
    guard = SentryHardGuard([MCPToolInfo(**item) for item in TOOLS], observation(1))
    parsed, error = guard.parse(json.dumps(plan()))
    assert error is None and guard.check_actions(parsed) is None
    parsed.action.result = actual
    assert guard.check_results(ListActionCommandInfo([parsed.action])) is None


@pytest.mark.parametrize(("raw", "finish_reason", "expected_phrase"), [
    ("", "length", "Output truncated at max_tokens (finish_reason=length)"),
    (None, "length", "Output truncated at max_tokens (finish_reason=length)"),
    ('{"observation": "cut off', "length", "Output truncated at max_tokens (finish_reason=length)"),
    ("   ", None, "Empty response. Return one valid JSON object."),
    ("", "content_filter", "Empty response (finish_reason=content_filter)."),
    ('```json\n{"observation": "x"}\n```', "stop", "Markdown fence or extra prose detected."),
    ('Sure, here is the response:\n{"observation": "x"}', "stop", "Markdown fence or extra prose detected."),
    ('{"a": 1}{"b": 2}', "stop", "Multiple JSON objects or trailing text"),
    ('{"observation": "bad \\escape"}', "stop", "Malformed JSON syntax"),
])
def test_ut_1_3_01_invalid_json_error_detail_branches(raw, finish_reason, expected_phrase):
    from ufo.agents.processors.strategies.sentry_hard_guard import SentryHardGuard
    from ufo.prompter.sentry_prompter import SentryPrompter

    parsed, failure = SentryHardGuard.parse(raw, finish_reason=finish_reason)
    assert parsed is None and failure is not None
    assert failure.error_type == "invalid_json"
    assert expected_phrase in failure.error_detail
    guidance = SentryPrompter(str(ROOT / "ufo/prompts/sentry.yaml")).hard_guidance(
        failure, SentryHardGuard([], {}).required_format(None)
    )
    assert expected_phrase in guidance


@pytest.mark.parametrize(("kind", "payload", "valid"), [
    ("detect", {"failure_type": "no_failure", "labels": [], "evidence": [], "diagnosis": "Making progress.", "advice": []}, True),
    ("detect", {"failure_type": "progress_failure", "labels": ["repetition_or_looping"],
                "evidence": [{"step_id": 2, "detail": "Repeated identical click."}],
                "diagnosis": "Stuck clicking same button.", "advice": ["Try keyboard shortcut."]}, True),
    ("detect", {"failure_type": "reasoning_grounding_failure", "labels": ["hallucination", "objective_drift"],
                "evidence": [{"step_id": 4, "detail": "Claimed file saved despite error."}],
                "diagnosis": "Ignored tool error.", "advice": ["Inspect actual stderr."]}, True),
    ("detect", {"failure_type": "no_failure", "labels": ["repetition_or_looping"], "evidence": [], "diagnosis": "ok", "advice": []}, False),
    ("detect", {"failure_type": "no_failure", "labels": [], "evidence": [{"step_id": 0, "detail": "x"}], "diagnosis": "ok", "advice": []}, False),
    ("detect", {"failure_type": "no_failure", "labels": [], "evidence": [], "diagnosis": "ok", "advice": ["do x"]}, False),
    ("detect", {"failure_type": "action_validity_failure", "labels": ["invalid_json"], "evidence": [], "diagnosis": "bad", "advice": ["fix"]}, False),
    ("detect", {"failure_type": "progress_failure", "labels": ["hallucination"],
                "evidence": [{"step_id": 1, "detail": "x"}], "diagnosis": "wrong label", "advice": ["fix"]}, False),
    ("detect", {"failure_type": "progress_failure", "labels": ["unknown_label"],
                "evidence": [{"step_id": 1, "detail": "x"}], "diagnosis": "bad label", "advice": ["fix"]}, False),
    ("detect", {"failure_type": "progress_failure", "labels": [],
                "evidence": [{"step_id": 1, "detail": "x"}], "diagnosis": "missing label", "advice": ["fix"]}, False),
    ("detect", {"failure_type": "progress_failure", "labels": ["planning_stall"],
                "evidence": [{"step_id": 1, "detail": "x"}], "diagnosis": "stalled", "advice": []}, False),
    ("verify", {"recovery_status": "resolved", "evidence": [{"step_id": 6, "detail": "New view opened."}],
                "diagnosis": "Loop ended.", "advice": []}, True),
    ("verify", {"recovery_status": "unresolved", "evidence": [{"step_id": 6, "detail": "Still repeating."}],
                "diagnosis": "Still looping.", "advice": ["Use menu instead."]}, True),
    ("verify", {"recovery_status": "resolved", "evidence": [{"step_id": 6, "detail": "ok"}],
                "diagnosis": "Done.", "advice": ["Extra advice forbidden"]}, False),
    ("verify", {"recovery_status": "unresolved", "evidence": [{"step_id": 6, "detail": "still bad"}],
                "diagnosis": "Still failing.", "advice": []}, False),
    ("verify", {"recovery_status": "unverified", "evidence": [], "diagnosis": "err", "advice": []}, False),
    ("verify", {"recovery_status": "incomplete", "evidence": [], "diagnosis": "stopped", "advice": []}, False),
    ("verify", {"recovery_status": "resolved", "evidence": [{"step_id": "6", "detail": "wrong type"}],
                "diagnosis": "Done.", "advice": []}, False),
])
def test_ut_2_1_01_detection_and_verification_schemas(kind, payload, valid):
    from pydantic import ValidationError
    from ufo.agents.processors.schemas.sentry_schema import DetectionResult, VerificationResult

    model = DetectionResult if kind == "detect" else VerificationResult
    if valid:
        parsed = model.model_validate(payload, strict=True)
        assert parsed.model_dump() == payload
    else:
        with pytest.raises(ValidationError):
            model.model_validate(payload, strict=True)


@pytest.mark.parametrize("image_mode", ["none", "trigger_only", "current_only", "both", "missing_file"])
def test_ut_2_1_02_sentry_templates_braces_and_verify_images(tmp_path, image_mode):
    import base64
    from ufo.agents.processors.schemas.sentry_schema import HardFailure
    from ufo.prompter.sentry_prompter import SentryPrompter
    from conftest import HARD, SOFT, images_of, picture, text_of

    prompter = SentryPrompter(str(ROOT / "ufo/prompts/sentry.yaml"))
    request = 'Edit {"path": "{output_schema}", "note": "保留中文 {recent_steps}"}'
    steps = [{"step_id": 3, "reasoning": "Check {x}", "action": {"raw": '{"fn":"pwd"}'}, "observation": "stdout={ok}"}]

    detect_msgs = prompter.detect_messages(request, steps)
    detect_text = text_of(detect_msgs)
    assert not images_of(detect_msgs)
    assert "diagnostic agent" in detect_text
    assert request in detect_text and "stdout={ok}" in detect_text
    assert "repetition_or_looping" in detect_text and "action_validity_failure" not in detect_text
    assert "{output_schema}" in detect_text and "no_failure" in detect_text
    assert "SENTRY_STATE" not in detect_text

    trig_path = tmp_path / "trig.png"
    curr_path = tmp_path / "curr.png"
    trig_bytes = base64.b64decode(picture(1).split(",")[1])
    curr_bytes = base64.b64decode(picture(2).split(",")[1])
    trig_path.write_bytes(trig_bytes)
    curr_path.write_bytes(curr_bytes)

    trigger_ref = {"step_id": 1, "path": str(trig_path)} if image_mode in ("trigger_only", "both") else None
    current_ref = {"step_id": 6, "path": str(curr_path)} if image_mode in ("current_only", "both") else None
    if image_mode == "missing_file":
        trigger_ref = {"step_id": 1, "path": str(tmp_path / "absent.png")}
        current_ref = {"step_id": 6, "path": str(curr_path)}

    orig = {"failure_type": "progress_failure", "labels": ["repetition_or_looping"],
            "evidence": [{"step_id": 1, "detail": "Repeated {click}"}], "diagnosis": "Looping"}
    verify_msgs = prompter.verify_messages(
        request, orig, ["Click {menu} instead."], steps,
        trigger_screenshot=trigger_ref, current_screenshot=current_ref,
    )
    verify_text = text_of(verify_msgs)
    verify_imgs = images_of(verify_msgs)
    assert "recovery-verification agent" in verify_text
    assert request in verify_text and "Repeated {click}" in verify_text
    assert "repetition_or_looping" in verify_text
    expected_count = {"none": 0, "trigger_only": 1, "current_only": 1, "both": 2, "missing_file": 1}[image_mode]
    assert len(verify_imgs) == expected_count
    assert ("Failure trigger screenshot, step_id=1" in verify_text) is (image_mode in ("trigger_only", "both"))
    assert ("Current screenshot, step_id=6" in verify_text) is (image_mode in ("current_only", "both", "missing_file"))

    hard_text = prompter.hard_guidance(
        HardFailure(error_type="invalid_json", error_detail="Bad {json}", invalid_excerpt="{bad"),
        '{"response":{"type":"object"}}',
    )
    assert HARD in hard_text and "Bad {json}" in hard_text

    soft_text = prompter.soft_guidance(
        failure_type="progress_failure", labels=["repetition_or_looping"],
        evidence=[{"step_id": 1, "detail": "Saw {same}"}], diagnosis="Stuck {here}",
        advice=["Try {other}"], retrieved_experiences=[],
    )
    assert SOFT in soft_text and "Saw {same}" in soft_text and "Try {other}" in soft_text
    assert "Relevant verified recovery experiences" not in soft_text


def test_ut_2_2_01_window_and_hard_interruption_counting():
    from ufo.agents.processors.schemas.sentry_schema import ActiveSoft, CompactAction, CompactStep, HardFailure, SoftFailure
    from ufo.agents.processors.strategies.sentry_evaluation_strategy import (
        advance_recovery_window,
        record_hard_failure_in_state,
    )

    def make_step(step_id):
        return CompactStep(step_id=step_id, reasoning=f"Step {step_id}",
                           action=CompactAction(raw="pwd"), observation=f"obs {step_id}").model_dump()

    trig = make_step(12)
    state = {
        "recent_steps": [trig],
        "active_hard": None,
        "active_soft": ActiveSoft(
            event_id="evt-12",
            original_failure=SoftFailure(
                failure_type="progress_failure", labels=["repetition_or_looping"],
                evidence=[{"step_id": 12, "detail": "Repeated action"}], diagnosis="Loop",
            ),
            recovery_advice=["Try a different tool."],
            status="recovering",
            recovery_count=0,
            trigger_step=CompactStep.model_validate(trig),
            trigger_screenshot={"step_id": 12, "path": "/tmp/step12.png"},
        ).model_dump(),
        "pending_guidance": None,
        "last_verification": None,
    }
    assert state["active_soft"]["recovery_count"] == 0

    # Steps 13 and 14: valid recovery steps #1 and #2.
    assert advance_recovery_window(state, make_step(13)) is False
    assert advance_recovery_window(state, make_step(14)) is False
    assert state["active_soft"]["recovery_count"] == 2
    assert [s["step_id"] for s in state["recent_steps"]] == [12, 13, 14]

    # Step 15 and duplicate step 15b: hard failures suspend without sliding or resetting count.
    hf = HardFailure(error_type="invalid_json", error_detail="Bad JSON", invalid_excerpt="{bad")
    record_hard_failure_in_state(state, hf, "fix json 1")
    record_hard_failure_in_state(state, hf, "fix json 2")
    assert state["active_soft"]["status"] == "pending"
    assert state["active_soft"]["recovery_count"] == 2
    assert [s["step_id"] for s in state["recent_steps"]] == [12, 13, 14]
    assert state["pending_guidance"] == {"kind": "hard", "text": "fix json 2"}

    # Step 16 (corrected): resumes recovering and becomes recovery step #3.
    assert advance_recovery_window(state, make_step(16)) is False
    assert state["active_soft"]["status"] == "recovering"
    assert state["active_soft"]["recovery_count"] == 3

    # Step 17 (#4), Step 18 (#5 -> ready to verify).
    assert advance_recovery_window(state, make_step(17)) is False
    assert advance_recovery_window(state, make_step(18)) is True
    assert state["active_soft"]["recovery_count"] == 5
    assert [s["step_id"] for s in state["recent_steps"]] == [13, 14, 16, 17, 18]


@pytest.mark.parametrize("outcome", ["resolved", "unresolved", "unverified"])
def test_ut_2_2_02_verification_outcomes_and_snapshot_isolation(outcome):
    from ufo.agents.processors.schemas.sentry_schema import (
        ActiveSoft, CompactAction, CompactStep, SoftFailure, VerificationResult,
    )
    from ufo.agents.processors.strategies.sentry_evaluation_strategy import apply_verification_outcome
    from ufo.prompter.sentry_prompter import SentryPrompter
    from conftest import SOFT

    prompter = SentryPrompter(str(ROOT / "ufo/prompts/sentry.yaml"))
    steps = [
        CompactStep(step_id=i, reasoning=f"r{i}", action=CompactAction(raw="pwd"), observation=f"o{i}").model_dump()
        for i in range(1, 6)
    ]
    trig = CompactStep(step_id=0, reasoning="r0", action=CompactAction(raw="pwd"), observation="o0")
    active_obj = ActiveSoft(
        event_id="evt-99",
        original_failure=SoftFailure(
            failure_type="progress_failure", labels=["repetition_or_looping"],
            evidence=[{"step_id": 0, "detail": "Repeated"}], diagnosis="Looping",
        ),
        recovery_advice=["Initial advice"],
        retrieved_experiences=[{"trigger_pattern": "old hint"}],
        status="recovering",
        recovery_count=5,
        trigger_step=trig,
        trigger_screenshot={"step_id": 0, "path": "/tmp/step0.png"},
    ).model_dump()
    state = {"recent_steps": steps, "active_soft": active_obj, "pending_guidance": None, "last_verification": None}

    if outcome == "resolved":
        result = VerificationResult(
            recovery_status="resolved",
            evidence=[{"step_id": 5, "detail": "Loop stopped."}],
            diagnosis="Recovered cleanly.",
            advice=[],
        )
    elif outcome == "unresolved":
        result = VerificationResult(
            recovery_status="unresolved",
            evidence=[{"step_id": 5, "detail": "Still looping."}],
            diagnosis="Still repeating.",
            advice=["Use shortcut instead."],
        )
    else:
        result = None

    snapshot = apply_verification_outcome(state, "Inspect file", result, prompter)
    assert state["last_verification"]["status"] == outcome

    if outcome == "resolved":
        assert snapshot is not None and state["active_soft"] is None and state["pending_guidance"] is None
        # Mutating the original dict or state must not leak into the deep-copied snapshot.
        active_obj["original_failure"]["labels"].append("mutated")
        state["recent_steps"].clear()
        assert snapshot["event_id"] == "evt-99"
        assert snapshot["original_failure"]["labels"] == ["repetition_or_looping"]
        assert [s["step_id"] for s in snapshot["recent_steps"]] == [1, 2, 3, 4, 5]
        assert snapshot["verification"]["recovery_status"] == "resolved"
    elif outcome == "unresolved":
        assert snapshot is None
        active = state["active_soft"]
        assert active["recovery_count"] == 0
        assert active["original_failure"]["diagnosis"] == "Looping"
        assert active["trigger_screenshot"] == {"step_id": 0, "path": "/tmp/step0.png"}
        assert active["recovery_advice"] == ["Use shortcut instead."]
        assert state["pending_guidance"]["kind"] == "soft"
        assert SOFT in state["pending_guidance"]["text"]
        assert "Use shortcut instead." in state["pending_guidance"]["text"]
        assert "Relevant verified recovery experiences" not in state["pending_guidance"]["text"]
    else:
        assert snapshot is None
        active = state["active_soft"]
        assert active["recovery_count"] == 0
        assert active["original_failure"]["diagnosis"] == "Looping"
        assert active["trigger_screenshot"] == {"step_id": 0, "path": "/tmp/step0.png"}
        assert active["recovery_advice"] == ["Initial advice"]
        assert state["pending_guidance"] is None
