"""Детерминированная заглушка LLM для нагрузочных тестов (M1 / Э5).

Зачем: 200 документов × реальный DeepSeek сжигают бюджет на каждом прогоне, а мерить нужно пайплайн, а не чужой API.
Заглушка отвечает готовым JSON, который ЗАВИСИТ ТОЛЬКО ОТ ПРОМПТА (никакой сети, никакого случайного):
  * шаг 3 («найди нашу сторону»): берёт алиасы компании/подписанта из промпта и ищет первый алиас компании в шапке;
    нашёл — our_side_index=0 с синонимами, иначе our_side_index=null (как настоящий LLM на чужом договоре);
  * шаг 4 («regex-паттерны»): набор универсальных паттернов линии подписи;
  * остальное — пустой JSON-объект.
Задержка имитирует быстрый LLM: SF_MOCK_LLM_LATENCY_MS (по умолчанию 400 мс, 0 — без задержки). Она входит в измеренные
латентности — результаты нагрузки с mock нужно читать как «пайплайн + 400 мс на вызов LLM».

Включается ЯВНО и только для синтетического трафика: API ставит signfinder.telemetry.set_mock_llm(True) по заголовку
X-SF-LLM: mock, если на сервисе задано SF_ALLOW_MOCK_LLM=1 (на prod не задано — заглушка недоступна).
"""
from __future__ import annotations

import json
import os
import re
import time
from typing import Optional

from signfinder.llm.base import LLMClient


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", s or "").strip().lower()


def _line_after(prompt: str, label: str) -> str:
    m = re.search(re.escape(label) + r"\s*(.*)", prompt)
    return m.group(1).strip() if m else ""


def _step3(prompt: str) -> str:
    head = ""
    m = re.search(r"Шапка договора:\s*(.*?)\s*Язык договора:", prompt, re.S)
    if m:
        head = m.group(1)
    companies = [a.strip() for a in _line_after(prompt, "Компания (алиасы):").split(",") if a.strip()]
    signers = [a.strip() for a in _line_after(prompt, "Подписант (алиасы):").split(",") if a.strip()]
    head_n = _norm(head)
    found: Optional[str] = next((c for c in companies if _norm(c) and _norm(c) in head_n), None)
    if found is None:
        return json.dumps({"all_parties": [], "our_side_index": None, "our_side_synonyms": None, "confidence": 0.0,
                           "match_reason": "none", "evidence": "mock: no alias found in header"}, ensure_ascii=False)
    role_m = re.search(re.escape(found) + r".{0,80}?[«\"]([^»\"]{3,20})[»\"]", head, re.S)
    role = role_m.group(1) if role_m else "Customer"
    signer = signers[0] if signers else ""
    return json.dumps({
        "all_parties": [{"legal_entity": found, "role": role, "signer": signer}, {"legal_entity": "Counterparty", "role": "Contractor", "signer": ""}],
        "our_side_index": 0,
        "our_side_synonyms": {"legal_entity": found, "roles": [role], "signer": signer},
        "confidence": 0.9, "match_reason": "company match", "evidence": "mock: alias found in header",
    }, ensure_ascii=False)


def _step4(_prompt: str) -> str:
    return json.dumps({"patterns": [{"pattern": r"_{3,}"}, {"pattern": r"\.{5,}"}]}, ensure_ascii=False)


class MockLLMClient(LLMClient):
    """См. docstring модуля."""

    _is_mock = True

    def complete(self, prompt: str, max_tokens: int = 1000, model: Optional[str] = None,
                 temperature: float = 0.0, reasoning: bool = False) -> str:
        delay = float(os.environ.get("SF_MOCK_LLM_LATENCY_MS", "400")) / 1000.0
        if delay > 0:
            time.sleep(delay)
        if "our_side_index" in prompt and "Шапка договора" in prompt:
            return _step3(prompt)
        if "паттерн" in prompt.lower() or "regex" in prompt.lower():
            return _step4(prompt)
        return "{}"

    @property
    def provider_name(self) -> str:
        return "mock"
