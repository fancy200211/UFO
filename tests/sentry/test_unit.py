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

    await rounds.run(plan())
    cache = rounds.state()["latest_observation"]
    ref = screenshot_ref(cache)
    assert ref == {"step_id": 0, "path": cache["clean_screenshot_path"]}
    first_bytes = Path(ref["path"]).read_bytes()
    await rounds.run(plan())
    second = rounds.state()["latest_observation"]
    assert second["step_id"] == 1 and second["desktop_observation"]["controls"][0]["control_id"] == "3"
    assert Path(second["clean_screenshot_path"]).read_bytes() != first_bytes
    rounds.desktop.missing_images.add(4)
    await rounds.run(plan())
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
