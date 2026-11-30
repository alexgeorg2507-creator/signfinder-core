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


# ── Синтетические шаблоны не смешиваются с реальными (M1/Э4) ───────────────────

def _fp():
    return {"header_simhash": "100", "section_titles": ["Section 1", "Annex 1"], "chars_per_page": [1000.0, 500.0],
            "page_count": 2, "total_chars": 1500.0, "language": "en"}


def _doc():
    import io
    import fitz
    d = fitz.open()
    for _ in range(2):
        d.new_page().insert_text((50, 50), "Section 1. Annex 1.", fontsize=10)
    buf = io.BytesIO()
    d.save(buf)
    return fitz.open(stream=buf.getvalue(), filetype="pdf")


def _storage_with(tmp_path, template_id):
    from signfinder.storage import LocalFilesystemStorage
    from signfinder.templates.storage import new_template, save_template
    st = LocalFilesystemStorage(str(tmp_path))
    st.write_json("settings/traffic_light.json", {"green_threshold": 0.85, "synonym_match_required": False,
                                                   "collision_delta": 0.05})
    tpl = new_template("en", anchors=[], fingerprint=_fp(), synonyms_used={})
    tpl.template_id = template_id
    save_template(st, tpl)
    return st


@pytest.mark.parametrize("tpl_id,synthetic,expected", [
    ("tpl_real_1", False, "green"),       # реальный запрос видит реальный шаблон
    ("synt_probe_1", False, "yellow"),    # ...но не синтетический
    ("synt_probe_1", True, "green"),      # синтетический запрос видит синтетический шаблон
    ("tpl_real_1", True, "yellow"),       # ...но не реальный
])
def test_synthetic_templates_are_isolated_in_matcher(tmp_path, tpl_id, synthetic, expected):
    from signfinder.templates.matcher import find_matching_templates
    st = _storage_with(tmp_path, tpl_id)
    token = telemetry.set_synthetic(synthetic)
    try:
        doc = _doc()
        res = find_matching_templates(doc, "en", st, fingerprint=_fp())
        doc.close()
    finally:
        telemetry.reset_synthetic(token)
    assert res.traffic_light == expected
    assert telemetry.is_synthetic() is False


# ── Заглушка LLM (M1/Э5) ───────────────────────────────────────────────────────

def _contract_pdf(our="Synt Loadtest Ltd", signer="Sam Synthetic") -> bytes:
    import fitz
    d = fitz.open()
    p = d.new_page()
    y = 60
    for line in [
        "SERVICE AGREEMENT",
        "This Service Agreement is made between %s (the \"Customer\") and Acme Fictional GmbH (the \"Contractor\")." % our,
        "1. The Contractor shall provide the services and the Customer shall pay for them.",
        "SIGNATURES",
        "Customer: %s" % our,
        "By: ______________________   %s" % signer,
        "Contractor: Acme Fictional GmbH",
        "By: ______________________   Jane Placeholder",
    ]:
        p.insert_text((56, y), line, fontsize=11)
        y += 24
    return d.tobytes()


class _ExplodingLLM(LLMClient):
    """Реальный провайдер, который в тесте звать нельзя."""

    def complete(self, prompt, max_tokens=1000, model=None, temperature=0.0, reasoning=False):
        raise AssertionError("the real provider must not be called while the mock is active")

    @property
    def provider_name(self):
        return "deepseek"


def _sf_with_profile(tmp_path):
    from signfinder import SignFinder
    sf = SignFinder(storage_mode="local", storage_path=str(tmp_path), llm=_ExplodingLLM())
    sf.storage.write_json("signers/default/profile.json", {
        "id": "default", "display": "synthetic", "match_markers": ["Loadtest"],
        "company_aliases": [{"language": "en", "value": "Synt Loadtest Ltd, Synt Loadtest"}],
        "signer_aliases": [{"language": "en", "value": "Sam Synthetic, Synthetic"}],
    })
    return sf


def test_mock_llm_runs_the_whole_pipeline_without_the_real_provider(tmp_path, monkeypatch, events):
    monkeypatch.setenv("SF_MOCK_LLM_LATENCY_MS", "0")
    sf = _sf_with_profile(tmp_path)
    token = telemetry.set_mock_llm(True)
    try:
        res = sf.analyze(_contract_pdf(), language="en")
    finally:
        telemetry.reset_mock_llm(token)
    assert res.anchors, res.error
    assert res.pipeline_debug["level"] == "llm_pipeline"
    llm = [f for n, f in events if n == "llm_call"]
    assert len(llm) >= 2 and {f["provider"] for f in llm} == {"mock"}    # шаги 3 и 4, оба — заглушка


def test_mock_says_no_our_side_for_a_foreign_contract(tmp_path, monkeypatch):
    monkeypatch.setenv("SF_MOCK_LLM_LATENCY_MS", "0")
    sf = _sf_with_profile(tmp_path)
    token = telemetry.set_mock_llm(True)
    try:
        res = sf.analyze(_contract_pdf(our="Other Company Inc", signer="Pat Other"), language="en")
    finally:
        telemetry.reset_mock_llm(token)
    assert not res.anchors and "Шаг 3" in (res.error or "")
    assert res.pipeline_debug["level"] == "none"


def test_without_the_flag_the_real_provider_is_used(tmp_path):
    sf = _sf_with_profile(tmp_path)
    with pytest.raises(AssertionError):                   # заглушка не включена → зовётся «настоящий» провайдер
        sf.analyze(_contract_pdf(), language="en")
    assert telemetry.is_mock_llm() is False
