"""Offline Linux Sentry fixtures. Only the provider, tool environment and transport are scripted."""

import asyncio
import base64
from collections import defaultdict, deque
from copy import deepcopy
import io
import json
from pathlib import Path
import socket
from types import SimpleNamespace

import pytest
from PIL import Image

from aip.messages import Result, ResultStatus
from config.config_loader import get_galaxy_config, get_ufo_config
from config.config_schemas import UFOConfig
from ufo.llm.base import BaseService
from ufo.module.context import ContextNames

ROOT = Path(__file__).resolve().parents[2]
HARD = "[Sentry action-validity feedback]"
SOFT = "[Sentry recovery guidance]"


def action(function="execute_command", arguments=None, status="CONTINUE"):
    if arguments is None:
        arguments = {"command": "pwd"} if function == "execute_command" else {}
    return {"function": function, "arguments": arguments, "status": status}


def plan(actions=None, **overrides):
    return {"observation": "Planner statement", "thought": "Inspect the result.",
            "action": action() if actions is None else actions, "plan": [], **overrides}


def terminal(status="FINISH", **fields):
    return plan(action("", {}, status), **fields)


def tool(name, properties, required=()):
    schema = {"type": "object", "properties": properties, "required": list(required)}
    return {"tool_name": name, "tool_key": "action_" + name, "namespace": "linux",
            "tool_type": "action", "input_schema": schema}


TOOLS = [
    tool("execute_command", {"command": {"type": "string"}, "timeout": {"type": "integer"}},
         ["command"]),
    tool("click_control", {"control_id": {"type": "string"}}, ["control_id"]),
    tool("press_keys", {"keys": {"type": "array", "items": {"type": "string"}}}, ["keys"]),
    tool("get_desktop_observation", {}),
]


def picture(number, annotated=False):
    stream = io.BytesIO()
    Image.new("RGB", (5, 4), (number % 256, 128 if annotated else 0, 0)).save(stream, "PNG")
    return "data:image/png;base64," + base64.b64encode(stream.getvalue()).decode()


def observation(number):
    return {"screenshot_url": picture(number), "annotated_screenshot_url": picture(number, True),
            "active_window": {"title": f"Window {number}"},
            "controls": [{"control_id": str(number), "name": f"Button {number}", "role": "button",
                          "state": ["enabled"]}], "ui_tree": [{"name": f"Tree {number}"}], "warnings": []}


def text_of(messages):
    return "\n".join(block if isinstance(block, str) else block.get("text", "")
                     for msg in messages for block in
                     (msg["content"] if isinstance(msg["content"], list) else [msg["content"]]))


def images_of(messages):
    return [block["image_url"]["url"] for msg in messages if isinstance(msg["content"], list)
            for block in msg["content"] if block.get("type") == "image_url"]


class ScriptedProvider:
    def __init__(self):
        self.scripts = defaultdict(deque)
        self.calls = []
        self.unexpected = []

    def service(self, api_type, agent_type, model_name):
        route = getattr(agent_type, "value", agent_type)
        def complete(messages, n, stream=False):
            text = text_of(messages)
            if route == "APP_AGENT":
                operation = "plan"
            elif route == "SENTRY_AGENT" and "recovery-experience summarizer" in text:
                operation = "summary"
            elif route == "SENTRY_AGENT" and "recovery-verification agent" in text:
                operation = "verify"
            elif route == "SENTRY_AGENT" and "diagnostic agent" in text:
                operation = "detect"
            else:
                self.unexpected.append(route)
                pytest.fail(f"Unexpected provider route {route}")
            self.calls.append((operation, deepcopy(messages)))
            if not self.scripts[operation]:
                self.unexpected.append(operation)
                pytest.fail(f"No scripted {operation} response")
            value = self.scripts[operation].popleft()
            if isinstance(value, Exception):
                raise value
            raw = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
            return [raw], 0.25
        return SimpleNamespace(chat_completion=complete)

    def requests(self, operation):
        return [messages for op, messages in self.calls if op == operation]


@pytest.fixture(autouse=True)
def provider(monkeypatch):
    scripted = ScriptedProvider()
    monkeypatch.setattr(BaseService, "get_service", staticmethod(scripted.service))
    original_connect = socket.socket.connect
    def offline(sock, address):
        if sock.family in (socket.AF_INET, socket.AF_INET6):
            pytest.fail("External network connection in an offline Sentry test")
        return original_connect(sock, address)
    monkeypatch.setattr(socket.socket, "connect", offline)
    yield scripted
    assert not scripted.unexpected


class Desktop:
    def __init__(self):
        self.automatic = 0
        self.actions = []
        self.results = deque()
        self.missing_images = set()
        self.block_action = None
        self.waiting = asyncio.Event()

    async def execute_commands(self, commands):
        results = []
        for command in commands:
            if command.tool_name == "list_tools":
                value = TOOLS
            elif command.tool_name == "get_desktop_observation" and command.tool_type == "data_collection":
                self.automatic += 1
                if self.automatic in self.missing_images:
                    results.append(Result(status=ResultStatus.FAILURE, error="No display"))
                    continue
                value = observation(self.automatic)
            elif command.tool_type == "action":
                self.actions.append((command.tool_name, deepcopy(command.parameters)))
                if len(self.actions) == self.block_action:
                    self.waiting.set()
                    await asyncio.Event().wait()
                if self.results:
                    response = self.results.popleft()
                    if isinstance(response, Exception):
                        raise response
                    results.append(response)
                    continue
                value = (observation(99) if command.tool_name == "get_desktop_observation"
                         else {"success": True, "exit_code": 0, "stdout": "Actual output"})
            else:
                pytest.fail(f"Unexpected tool {command.tool_name}")
            results.append(Result(status=ResultStatus.SUCCESS, result=value))
        return results


@pytest.fixture
def lab(monkeypatch, tmp_path, provider):
    # Import with the provider and network guards already installed.
    from ufo.module.sessions.linux_session import LinuxSession

    cfg = get_ufo_config()
    get_galaxy_config()  # Context imports the Galaxy weaving-mode enum on first use.
    path = tmp_path / "playbook.json"
    for name in ("offline_docs", "online_search", "experience", "demonstration"):
        monkeypatch.setattr(cfg.rag, name, False)
    for name, value in {"max_round": 1, "max_step": 40, "sleep_time": 0, "eva_round": False,
                        "eva_session": False, "log_to_markdown": False}.items():
        monkeypatch.setattr(cfg.system, name, value)
    prompts = cfg.system.third_party_agent_config["LinuxAgent"]
    for key in ("APPAGENT_PROMPT", "APPAGENT_EXAMPLE_PROMPT"):
        monkeypatch.setitem(prompts, key, str(ROOT / prompts[key]))
    monkeypatch.chdir(tmp_path)

    def configure(enabled=True):
        typed = UFOConfig.from_dict({"SENTRY_AGENT": {"ENABLED": enabled, "PLAYBOOK_PATH": str(path)}})
        # A pre-feature checkout can still run the original Processor for a baseline.
        if hasattr(typed, "sentry_agent"):
            monkeypatch.setattr(cfg, "sentry_agent", typed.sentry_agent)
            monkeypatch.setitem(cfg._raw, "SENTRY_AGENT", typed.sentry_agent.to_dict())

    def session(request="Inspect the file", enabled=True):
        configure(enabled)
        instance = LinuxSession("offline-task", False, 1, request)
        desktop = Desktop()
        instance.context.attach_command_dispatcher(desktop)
        return instance, desktop

    return SimpleNamespace(configure=configure, session=session, provider=provider, path=path)


@pytest.fixture
def rounds(lab):
    session, desktop = lab.session()
    current = session.create_new_round()
    agent = current.agent
    async def run(response, *, detect=None, verify=None):
        lab.provider.scripts["plan"].append(response)
        if detect is not None:
            lab.provider.scripts["detect"].append(detect)
        if verify is not None:
            lab.provider.scripts["verify"].append(verify)
        await agent.process(session.context)
        return agent.processor.processing_context
    return SimpleNamespace(run=run, agent=agent, session=session, context=session.context,
                           desktop=desktop, provider=lab.provider,
                           state=lambda: session.context.get(ContextNames.SENTRY_STATE))
