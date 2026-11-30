"""signfinder.telemetry (M1/Э2): хуки наблюдаемости не ломают поток и считают правильно."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from signfinder import telemetry
from signfinder.llm.base import LLMClient, LLMError


@pytest.fixture()
def events():
    got: list[tuple[str, dict]] = []

    def obs(name, fields):
        got.append((name, fields))

    telemetry.add_observer(obs)
    yield got
    telemetry.remove_observer(obs)


class _OkClient(LLMClient):
    def complete(self, prompt, max_tokens=1000, model=None, temperature=0.0, reasoning=False):
        telemetry.note_usage(input_tokens=100, output_tokens=20, cached_tokens=40, model="m")
        return "ok"

    @property
    def provider_name(self):
        return "okprov"


class _FailClient(LLMClient):
    def complete(self, prompt, max_tokens=1000, model=None, temperature=0.0, reasoning=False):
        raise LLMError("401 invalid key")

    @property
    def provider_name(self):
        return "failprov"


def test_llm_call_ok_emits_event_with_usage(events):
    assert _OkClient().complete("secret contract text") == "ok"
    assert len(events) == 1
    name, f = events[0]
    assert name == "llm_call"
    assert f["provider"] == "okprov" and f["status"] == "ok"
    assert (f["input_tokens"], f["output_tokens"], f["cached_tokens"], f["model"]) == (100, 20, 40, "m")
    assert f["duration_s"] >= 0


def test_llm_call_error_emits_error_status_and_reraises(events):
    with pytest.raises(LLMError):
        _FailClient().complete("x")
    assert [(n, f["status"]) for n, f in events] == [("llm_call", "error")]


def test_nested_structured_call_counted_once(events):
    # базовый complete_structured() вызывает self.complete(): считаться должен один раз
    class _Json(LLMClient):
        def complete(self, prompt, max_tokens=1000, model=None, temperature=0.0, reasoning=False):
            return '{"a": 1}'

        def complete_structured(self, system, user, expected_json_schema, max_tokens=1024):
            return {"a": self.complete(system + user)}

        @property
        def provider_name(self):
            return "jsonprov"

    assert _Json().complete_structured("s", "u", {}) == {"a": '{"a": 1}'}
    assert [n for n, _ in events] == ["llm_call"]


def test_events_carry_no_prompt_text(events):
    _OkClient().complete("СЕКРЕТНЫЙ ТЕКСТ ДОГОВОРА")
    assert "СЕКРЕТНЫЙ" not in repr(events)


def test_broken_observer_does_not_break_call():
    def bad(name, fields):
        raise RuntimeError("boom")

    telemetry.add_observer(bad)
    try:
        assert _OkClient().complete("x") == "ok"
    finally:
        telemetry.remove_observer(bad)


def test_usage_does_not_leak_between_calls(events):
    _OkClient().complete("a")
    _FailClient_ok = type("_NoUsage", (LLMClient,), {
        "complete": lambda self, prompt, max_tokens=1000, model=None, temperature=0.0, reasoning=False: "x",
    })
    _FailClient_ok().complete("b")
    assert events[1][1]["input_tokens"] is None


@pytest.mark.parametrize(
    "anchors,path,expected",
    [
        ([], "template", "none"),
        ([], "pipeline", "none"),
        ([object()], "template", "template"),
        ([object()], "pipeline", "llm_pipeline"),
    ],
)
def test_cascade_level(anchors, path, expected):
    r = SimpleNamespace(anchors=anchors, pipeline_debug={"timings_ms": {"path": path}})
    assert telemetry.cascade_level(r) == expected
    assert expected in telemetry.CASCADE_LEVELS


def test_cascade_level_without_debug_is_none():
    assert telemetry.cascade_level(SimpleNamespace(anchors=[], pipeline_debug={})) == "none"
