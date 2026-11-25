"""Predefined PRD scenarios for the final four-step acceptance run."""

import asyncio
from copy import deepcopy
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from aip.messages import Result, TaskStatus
from conftest import HARD, SOFT, action, images_of, picture, plan, terminal, text_of
from ufo.module.context import ContextNames

NORMAL = {"failure_type": "no_failure", "labels": [], "diagnosis": "Work is progressing.",
          "evidence": [], "advice": []}
LABEL = "repetition_or_looping"


def fault(label=LABEL):
    return {"failure_type": "progress_failure", "labels": [label],
            "evidence": [{"step_id": 0, "detail": "The same candidates remain visible."}],
            "diagnosis": "Repeated inspection", "advice": ["Select a candidate."]}


def verification(step, resolved=True):
    return {"recovery_status": "resolved" if resolved else "unresolved",
            "evidence": [{"step_id": step, "detail": "Observed the resulting candidate list."}],
            "diagnosis": "Window inspected", "advice": [] if resolved else ["Inspect a different row."]}


def experience(label=LABEL, mark="Inspect candidate details"):
    return {"failure_type": "progress_failure", "labels": [label], "trigger_pattern": "Repeated searches",
            "applicability": "Several results are visible", "repair_principle": mark,
            "repair_steps": ["Open the matching row"], "success_check": "A distinct detail view appears",
            "evidence": {"step_ids": [1, 5], "observed_change": "Opened the details"}}


@pytest.fixture
def system(lab, monkeypatch):
    from ufo.agents.agent.customized_agent import LinuxAgent
    from ufo.server.services.session_manager import SessionManager

    history = []
    real_process = LinuxAgent.process
    async def record(agent, context):
        await real_process(agent, context)
        state = context.get(ContextNames.SENTRY_STATE)
        history.append(deepcopy(state))
    monkeypatch.setattr(LinuxAgent, "process", record)

    async def run(plans, *, detect=(), verify=(), summary=(), enabled=True, request="Inspect the file",
                  setup=None, cancel=False):
        session, desktop = lab.session(request, enabled)
        if setup:
            setup(session, desktop)
        for operation, script in (("plan", plans), ("detect", detect), ("verify", verify), ("summary", summary)):
            lab.provider.scripts[operation].extend(script)
        manager = SessionManager(platform_override="linux")
        session_id = str(session.id)
        manager.sessions[session_id] = session
        messages = []
        async def receive(_, message):
            messages.append(message)
        start, before = len(lab.provider.calls), len(history)
        task = asyncio.create_task(manager._run_session_background(session_id, session, receive))
        if cancel:
            manager._running_tasks[session_id] = task
            await asyncio.wait_for(desktop.waiting.wait(), 10)
            assert await manager.cancel_task(session_id, reason="device_disconnected")
        await task
        assert len(messages) == 1
        assert all(not queue for queue in lab.provider.scripts.values())
        calls = lab.provider.calls[start:]
        return SimpleNamespace(out=messages[0], desktop=desktop, session=session,
                               states=history[before:], ops=[op for op, _ in calls],
                               prompts=lambda op: [msg for name, msg in calls if op == name])
    return run


def completed(run, request="Inspect the file"):
    assert run.out.status == TaskStatus.COMPLETED
    assert run.out.result == [{"request": request, "result": ""}]
    assert "SENTRY_STATE" not in run.out.model_dump_json()


@pytest.mark.asyncio
async def test_st_01_normal_task(system, lab):
    run = await system([plan()] * 6 + [terminal()], detect=[NORMAL] * 6)
    completed(run)
    assert run.ops == ["plan", "detect"] * 6 + ["plan"]
    assert [len(s["recent_steps"]) for s in run.states] == [1, 2, 3, 4, 5, 5, 5]
    assert run.desktop.automatic == 8
    assert images_of(run.prompts("plan")[1]) == [picture(2), picture(2, True)]
    assert all(SOFT not in text_of(p) and HARD not in text_of(p) for p in run.prompts("plan"))
    assert run.session.cost == 13 * 0.25 and not lab.path.exists()


@pytest.mark.parametrize(("bad", "kind"), [
    ("broken", "invalid_json"), (plan([]), "invalid_response"),
    (plan(action("unknown", {})), "invalid_tool_call"),
    (plan(action("click_control", {"control_id": "absent"})), "invalid_target"), (plan(), None)])
@pytest.mark.asyncio
async def test_st_02_hard_and_ordinary_failures(system, lab, bad, kind):
    def setup(_, desktop):
        if kind is None:
            desktop.results.append(Result(status="failure", error="Original tool error"))
    run = await system([bad, plan(), terminal()], detect=[NORMAL] * (1 if kind else 2), setup=setup)
    completed(run)
    assert run.states[0]["recent_steps"] == [] if kind else len(run.states[0]["recent_steps"]) == 1
    assert len(run.desktop.actions) == (1 if kind else 2)
    prompts = [text_of(p) for p in run.prompts("plan")]
    assert [HARD in p for p in prompts] == [False, bool(kind), False]
    assert (kind or "Original tool error") in prompts[1]
    assert not lab.path.exists()


@pytest.mark.asyncio
async def test_st_03_verified_repair_with_hard_interruption(system, lab):
    run = await system([plan()] * 3 + ["broken"] + [plan()] * 3 + [terminal()],
                       detect=[fault()], verify=[verification(6)], summary=[experience()])
    completed(run)
    assert run.ops == ["plan", "detect", "plan", "plan", "plan", "plan", "plan",
                       "plan", "verify", "summary", "plan"]
    assert run.states[3]["active_soft"]["status"] == "pending"
    assert run.states[3]["active_soft"]["recovery_count"] == 2
    assert [s["step_id"] for s in run.states[6]["recent_steps"]] == [1, 2, 4, 5, 6]
    assert run.states[6]["active_soft"] is None
    prompts = [text_of(p) for p in run.prompts("plan")]
    assert [i for i, p in enumerate(prompts) if SOFT in p] == [1]
    assert [i for i, p in enumerate(prompts) if HARD in p] == [4]
    entries = json.loads(lab.path.read_text())["entries"]
    assert len(entries) == 1 and entries[0]["labels"] == [LABEL]
    assert not ({"recent_steps", "trigger_screenshot"} & entries[0].keys())
    assert not images_of(run.prompts("detect")[0]) and not images_of(run.prompts("summary")[0])


@pytest.mark.parametrize("image_count", [0, 1, 2])
@pytest.mark.parametrize("failure", [RuntimeError("verification unavailable"), "{broken"])
@pytest.mark.asyncio
async def test_st_04_consecutive_windows(system, lab, image_count, failure):
    def images(_, desktop):
        if image_count < 2:
            desktop.missing_images.add(2)  # Trigger post-observation.
        if image_count == 0:
            desktop.missing_images.update([7, 12, 17])
    run = await system([plan()] * 16 + [terminal()], detect=[fault()],
                       verify=[verification(5, False), failure, verification(15)], summary=[experience()],
                       setup=images)
    completed(run)
    assert [run.states[i]["last_verification"]["status"] for i in (5, 10, 15)] == [
        "unresolved", "unverified", "resolved"]
    original = run.states[0]["active_soft"]
    for i in (5, 10):
        active = run.states[i]["active_soft"]
        assert active["recovery_count"] == 0 and active["original_failure"] == original["original_failure"]
        assert active["trigger_screenshot"] == original["trigger_screenshot"]
    assert [len(images_of(p)) for p in run.prompts("verify")] == [image_count] * 3
    assert [i for i, p in enumerate(run.prompts("plan")) if SOFT in text_of(p)] == [1, 6]
    assert len(run.prompts("summary")) == len(json.loads(lab.path.read_text())["entries"]) == 1


@pytest.mark.parametrize("recovery_steps", [None, 2, 4, "pseudo"])
@pytest.mark.asyncio
async def test_st_05_finish_priority(system, lab, recovery_steps):
    if recovery_steps == "pseudo":
        run = await system([terminal(plan="invalid"), terminal()])
        assert HARD in text_of(run.prompts("plan")[1]) and run.states[0]["active_hard"]
    elif recovery_steps is None:
        run = await system([terminal()])
        assert run.ops == ["plan"]
    else:
        run = await system([plan()] * (recovery_steps + 1) + [terminal()], detect=[fault()])
        assert run.states[-1]["last_verification"]["status"] == "incomplete"
    completed(run)
    assert "verify" not in run.ops and "summary" not in run.ops and not lab.path.exists()


@pytest.mark.parametrize("matches", [True, False])
@pytest.mark.asyncio
async def test_st_06_cross_task_experiences(system, lab, matches):
    # Build the library through four real recoveries. Newest matching three should be exposed.
    for i in range(4):
        run = await system([plan()] * 6 + [terminal()], request=f"Build {i}", detect=[fault()],
                           verify=[verification(5)], summary=[experience(mark=f"Repair method {i}")])
        completed(run, f"Build {i}")
    assert len(json.loads(lab.path.read_text())["entries"]) == 4
    label = LABEL if matches else "planning_stall"
    run = await system([plan()] * 6 + [terminal()], request="New request", detect=[fault(label)],
                       verify=[verification(5)], summary=[experience(label)])
    completed(run, "New request")
    assert run.states[0]["task_key"]["request"] == "New request"
    assert len(run.states[0]["recent_steps"]) == 1 and run.desktop.automatic == 8
    prompts = [text_of(p) for p in run.prompts("plan")]
    guidance = prompts[1].split(SOFT)[1]
    assert "Repair method 0" not in guidance
    if matches:
        assert guidance.index("Repair method 3") < guidance.index("Repair method 2") < guidance.index("Repair method 1")
    else:
        assert "Repair method" not in guidance
    assert [i for i, p in enumerate(prompts) if SOFT in p] == [1]
    assert len(run.prompts("verify")) == 1


@pytest.mark.parametrize("problem", ["detect_call", "detect_parse", "summary_call", "summary_parse",
                                      "retrieve", "append"])
@pytest.mark.asyncio
async def test_st_07_auxiliary_failures(system, lab, monkeypatch, problem):
    if problem.startswith("detect"):
        bad = RuntimeError("offline") if problem.endswith("call") else "not json"
        run = await system([plan(), terminal()], detect=[bad])
        assert run.states[0]["active_soft"] is None
        assert run.ops == ["plan", "detect", "plan"]
    else:
        old_file = None
        if problem == "retrieve":
            old_file = b"damaged JSON"
        elif problem == "append":
            old_file = b'{"version":1,"entries":[]}'
            replace = os.replace
            def refuse(src, dst):
                if Path(dst) == lab.path:
                    raise OSError("Read-only target")
                return replace(src, dst)
            monkeypatch.setattr(os, "replace", refuse)
        if old_file:
            lab.path.write_bytes(old_file)
        response = {"summary_call": RuntimeError("offline"), "summary_parse": "not json"}.get(problem, experience())
        run = await system([plan()] * 6 + [terminal()], detect=[fault()], verify=[verification(5)], summary=[response])
        assert SOFT in text_of(run.prompts("plan")[1])
        assert run.states[5]["last_verification"]["status"] == "resolved"
        assert len(run.prompts("summary")) == 1
        if old_file:
            assert lab.path.read_bytes() == old_file
        else:
            assert not lab.path.exists()
    completed(run)
    assert run.session.cost == (len(run.ops) - int(problem.endswith("call"))) * 0.25


@pytest.mark.parametrize("ending", ["disabled", "fail", "step_limit", "cancel"])
@pytest.mark.asyncio
async def test_st_08_original_termination_paths(system, lab, monkeypatch, ending):
    from config.config_loader import get_ufo_config

    if ending == "disabled":
        run = await system([plan(), terminal()], enabled=False)
        completed(run)
        assert run.ops == ["plan", "plan"] and run.desktop.automatic == 2
    elif ending == "fail":
        run = await system([plan(), terminal("FAIL", result="Failed normally")], detect=[fault()])
        assert run.out.status == TaskStatus.FAILED and run.out.result[0]["result"] == "Failed normally"
    elif ending == "step_limit":
        monkeypatch.setattr(get_ufo_config().system, "max_step", 2)
        run = await system([plan(), plan()], detect=[fault()])
        assert run.out.status == TaskStatus.FAILED
    else:
        run = await system([plan(), plan()], detect=[fault()], cancel=True,
                           setup=lambda _, desktop: setattr(desktop, "block_action", 2))
        assert run.out.status == TaskStatus.FAILED and "cancel" in run.out.error.lower()
    assert "summary" not in run.ops and not lab.path.exists()
