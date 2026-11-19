"""Current installed FSQ consumer proof; only public backend transport is synthetic."""
import asyncio
import json
from io import BytesIO
from types import SimpleNamespace as NS

import pytest

pytest.importorskip("fsq_agent")

from fsq_agent.adapters.coding_agent._harness_tools import HarnessToolAdapter
from fsq_agent.agent_engine import ToolCall
from fsq_agent.config import Settings
from fsq_agent.core import RuntimeSecretStore
from fsq_agent.drivers.android._appium_connect import AppiumConnectAndroidDriver

from fsq_androidworld_eval.fsq_native import NativeDispatchBudget, build_native_harness_factory


def test_current_public_factory_preserves_observation_budget_and_owned_close(tmp_path, monkeypatch):
    import fsq_agent.ai_services

    monkeypatch.setattr(fsq_agent.ai_services, "build_ai_assertion_evaluator", lambda _: None)
    from PIL import Image
    screenshot = BytesIO()
    Image.new("RGB", (2, 2)).save(screenshot, format="PNG")
    png = screenshot.getvalue()
    events = []
    value = lambda data: NS(state="value", value=data)
    tree = NS(roots=(NS(type=value("android.widget.EditText"), package=value("fixture.app"),
                       id=value("fixture.app:id/editor"), text=value("Actual backend text 中文"),
                       children=()),), viewport=NS(width=value(1080), height=value(1920)),
              complete_for_requested_scope=True, coverage="requested_scope")
    class Session:
        device = NS(activate_app=lambda app, **_: events.append(("launch", app)),
                    take_screenshot=lambda **_: png,
                    display_size=lambda **_: NS(width=1080, height=1920))
        def session_info(self):
            return NS(state="active", id="offline-session")
        def observe_tree(self, **kwargs):
            return tree
        def quit(self, **kwargs):
            events.append("session_quit")
    class ManagedScope:
        def __exit__(self, *args):
            events.append("managed_scope_exit")
    def session(self):
        if self._session is None:
            assert self.serial == "offline-only"
            events.append("session_created")
            self._session = Session()
            self._managed_scope = ManagedScope()
        return self._session
    monkeypatch.setattr(AppiumConnectAndroidDriver, "_ensure_session", session)
    settings = Settings()
    settings.harness.platform = "android"
    settings.harness.android.app_id = "fixture.app"
    settings.harness.android.serial = "offline-only"
    settings.output.runs_dir = tmp_path / "runs"
    budget = NativeDispatchBudget(1, 100, clock=lambda: 1, journal=tmp_path / "dispatch.jsonl")
    harness = build_native_harness_factory(settings, budget)("current-backend")
    assert events == []
    adapter = HarnessToolAdapter(harness, run_id="current-backend",
        runtime_secret_store=RuntimeSecretStore.from_settings(settings.runtime_secrets))
    tools = {binding.name: binding for binding in adapter.build_tools()}
    async def invoke(name, params):
        return json.loads(await tools[name].invoke(ToolCall(name, params, name)))
    try:
        observation = asyncio.run(invoke("ui_snapshot", {}))
        assert observation["status"] == "passed", observation
        assert "Actual backend text 中文" in observation["result"]["output"]["xml"]
        assert budget.snapshot()["admitted"] == 0
        launch = asyncio.run(invoke("launch_app", {}))
        assert launch["status"] == "passed", launch
        assert events.count(("launch", "fixture.app")) == 1
        assert budget.snapshot()["admitted"] == budget.snapshot()["succeeded"] == 1
    finally:
        harness.close()
    assert events[-2:] == ["session_quit", "managed_scope_exit"]
    assert budget.snapshot()["events"][-1]["event"] == "close_succeeded"


@pytest.mark.parametrize("provider_available", [None, False])
@pytest.mark.parametrize("keyword_wrapper", [False, True])
def test_controlled_visual_assertion_reaches_evaluator_without_spending_write_budget(tmp_path, monkeypatch, provider_available, keyword_wrapper):
    import fsq_agent.ai_services
    import fsq_agent.core
    import fsq_agent.models
    from PIL import Image

    if not hasattr(fsq_agent.models, "AndroidVisualAssertionPolicy"):
        pytest.skip("Requires FSQ Phase B1 visual assertion policy")
    stream = BytesIO()
    Image.new("RGB", (8, 6), (0, 120, 240)).save(stream, format="PNG")
    png = stream.getvalue()
    requests = []
    events = []

    class Evaluator:
        def evaluate(self, request, *, cancellation_check=None):
            requests.append(request)
            with Image.open(request.run_dir / request.screenshot_artifact_ref.path) as image:
                assert image.size == (8, 6)
                assert image.getpixel((0, 0)) == (0, 120, 240)
            return fsq_agent.models.AIAssertionResult(status="passed", outcome="passed", explanation="The captured fixture is blue.", capture=request.capture)
        def close(self):
            events.append("evaluator_closed")

    class Session:
        device = NS(activate_app=lambda *_args, **_kwargs: events.append("launched"),
                    take_screenshot=lambda **_: png,
                    display_size=lambda **_: NS(width=8, height=6))
        def session_info(self):
            return NS(state="active", id="offline-visual-session")
        def observe_tree(self, **kwargs):
            return NS(roots=(), complete_for_requested_scope=True, coverage="requested_scope")
        def quit(self, **kwargs):
            events.append("session_quit")

    def session(self):
        if self._session is None:
            self._session = Session()
        return self._session

    monkeypatch.setattr(AppiumConnectAndroidDriver, "_ensure_session", session)
    monkeypatch.setattr(fsq_agent.ai_services, "build_ai_assertion_evaluator", lambda _: Evaluator())
    if keyword_wrapper:
        factory_type = fsq_agent.core.HarnessFactory
        class KeywordFactory:
            def create_harness(self, **kwargs):
                return factory_type().create_harness(**kwargs)
        monkeypatch.setattr(fsq_agent.core, "HarnessFactory", KeywordFactory)
    settings = Settings()
    settings.harness.platform = "android"
    settings.harness.android.app_id = "fixture.app"
    settings.harness.android.serial = "offline-only"
    settings.output.runs_dir = tmp_path / "runs"
    original = fsq_agent.models.AndroidVisualAssertionPolicy(
        provider_available=provider_available, budget=fsq_agent.models.AssertionBudget(timeout_seconds=7.0))
    settings.harness.android.visual_assertion_policy = original
    budget = NativeDispatchBudget(1, 100, clock=lambda: 1)
    harness = build_native_harness_factory(settings, budget)("authorized-visual")
    adapter = HarnessToolAdapter(harness, run_id="authorized-visual",
        runtime_secret_store=RuntimeSecretStore.from_settings(settings.runtime_secrets))
    tools = {binding.name: binding for binding in adapter.build_tools()}
    async def invoke(name, params):
        return json.loads(await tools[name].invoke(ToolCall(name, params, name)))
    try:
        launch = asyncio.run(invoke("launch_app", {}))
        assert launch["status"] == "passed", launch
        visual = asyncio.run(invoke("assert_with_ai", {
            "assertion": "The displayed image is blue.", "surface": "image_content",
            "full_screen_reason": "The synthetic fixture occupies the complete display.",
        }))
        if provider_available is False:
            assert visual["status"] == "incomplete", visual
            assert visual["result"]["output"]["error_code"] == "provider_unavailable"
            assert requests == []
        else:
            assert visual["status"] == "passed", visual
            assert visual["result"]["output"]["outcome"] == "passed"
            assert len(requests) == 1
            assert requests[0].capture.run_id == "authorized-visual"
            assert requests[0].budget.timeout_seconds == 7.0
        assert budget.snapshot()["admitted"] == 1
        assert settings.harness.android.visual_assertion_policy == original
        assert original.allow_provider_upload is False
        assert original.frame_sensitivity == "unknown"
    finally:
        harness.close()
    assert "session_quit" in events
    assert "evaluator_closed" in events
