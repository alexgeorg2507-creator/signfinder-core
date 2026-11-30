"""Опциональные хуки наблюдаемости (M1 / Э2).

Core НЕ зависит от OpenTelemetry и не знает про Cloud Monitoring: он только
сообщает о событиях тем, кто подписался (`add_observer`). API-слой подписывается
и превращает события в метрики. Если наблюдателей нет — вызовы почти бесплатны.

События (имя, поля):
  analyze   traffic_light, anchors, level, duration_s, error
  llm_call  provider, status ("ok"|"error"), duration_s, model,
            input_tokens, output_tokens, cached_tokens   (токены — только если
            провайдер их отдаёт, иначе None)

Поля событий — только закрытые перечисления и числа. Тексты договоров, имена
файлов, идентификаторы в события НЕ кладутся (кардинальность и ADR-007).
"""
from __future__ import annotations

import contextvars
import functools
import logging
import time
from typing import Any, Callable, Optional

Observer = Callable[[str, dict], None]

_observers: list[Observer] = []
_log = logging.getLogger(__name__)

# usage, который провайдер сообщил внутри текущего вызова complete()/complete_structured()
_usage_var: contextvars.ContextVar[Optional[dict]] = contextvars.ContextVar("sf_llm_usage", default=None)
# защита от двойного счёта: complete_structured() → self.complete()
_depth_var: contextvars.ContextVar[int] = contextvars.ContextVar("sf_llm_depth", default=0)

# Синтетический трафик (probe, нагрузка; M1/Э4): API выставляет по заголовку X-SF-Source.
# Шаблоны с префиксом SYNTHETIC_PREFIX видны только синтетическим запросам, и наоборот —
# реальный matcher их не видит (templates/matcher.py).
SYNTHETIC_PREFIX = "synt_"
_synthetic_var: contextvars.ContextVar[bool] = contextvars.ContextVar("sf_synthetic", default=False)


def set_synthetic(value: bool) -> contextvars.Token:
    return _synthetic_var.set(bool(value))


def reset_synthetic(token: contextvars.Token) -> None:
    _synthetic_var.reset(token)


def is_synthetic() -> bool:
    return _synthetic_var.get()


# Заглушка LLM (M1/Э5): API включает её на время запроса, если запрос синтетический, явно просит заглушку
# и сервис её разрешил (SF_ALLOW_MOCK_LLM=1). Тогда вызовы complete()/complete_structured() любого провайдера
# идут в signfinder.llm.mock_client.MockLLMClient, а в метриках provider="mock".
_mock_llm_var: contextvars.ContextVar[bool] = contextvars.ContextVar("sf_mock_llm", default=False)
_mock_instance: list = []


def set_mock_llm(value: bool) -> contextvars.Token:
    return _mock_llm_var.set(bool(value))


def reset_mock_llm(token: contextvars.Token) -> None:
    _mock_llm_var.reset(token)


def is_mock_llm() -> bool:
    return _mock_llm_var.get()


def _mock_client():
    if not _mock_instance:
        from signfinder.llm.mock_client import MockLLMClient   # ленивый импорт: избегаем цикла llm.base -> telemetry
        _mock_instance.append(MockLLMClient())
    return _mock_instance[0]


def add_observer(fn: Observer) -> None:
    """Подписаться на события. Повторная подписка той же функции игнорируется."""
    if fn not in _observers:
        _observers.append(fn)


def remove_observer(fn: Observer) -> None:
    if fn in _observers:
        _observers.remove(fn)


def emit(event: str, **fields: Any) -> None:
    """Разослать событие. Ошибка наблюдателя НИКОГДА не ломает основной поток."""
    for fn in list(_observers):
        try:
            fn(event, fields)
        except Exception:  # noqa: BLE001 — наблюдатель не должен валить пайплайн
            _log.debug("telemetry observer failed for %s", event, exc_info=True)


def note_usage(
    input_tokens: Optional[int] = None,
    output_tokens: Optional[int] = None,
    cached_tokens: Optional[int] = None,
    model: Optional[str] = None,
) -> None:
    """Провайдер сообщает расход токенов текущего вызова (для расчётной стоимости)."""
    _usage_var.set({
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cached_tokens": cached_tokens,
        "model": model,
    })


def instrument_llm_method(method: Callable) -> Callable:
    """Обёртка complete()/complete_structured(): время, статус, токены → событие llm_call."""
    if getattr(method, "_sf_instrumented", False):
        return method

    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        if _depth_var.get():              # вложенный вызов — считает внешний
            return method(self, *args, **kwargs)
        mock = is_mock_llm()
        depth_token = _depth_var.set(1)
        _usage_var.set(None)
        t0 = time.perf_counter()
        status = "ok"
        try:
            if mock:   # явная заглушка вместо реального провайдера (только синтетический трафик)
                return getattr(_mock_client(), method.__name__)(*args, **kwargs)
            return method(self, *args, **kwargs)
        except BaseException:
            status = "error"
            raise
        finally:
            _depth_var.reset(depth_token)
            usage = _usage_var.get() or {}
            try:
                provider = "mock" if mock else self.provider_name
            except Exception:  # noqa: BLE001
                provider = "unknown"
            emit(
                "llm_call",
                provider=provider,
                status=status,
                duration_s=time.perf_counter() - t0,
                model=usage.get("model"),
                input_tokens=usage.get("input_tokens"),
                output_tokens=usage.get("output_tokens"),
                cached_tokens=usage.get("cached_tokens"),
            )

    wrapper._sf_instrumented = True  # type: ignore[attr-defined]
    return wrapper


# Уровень каскада — по реальным веткам кода (см. SignFinder.analyze), не по ожиданиям документов:
#   template      — fingerprint совпал с сохранённым шаблоном, LLM не вызывался (green)
#   llm_pipeline  — полный пайплайн (шаги 3→5, LLM) нашёл якоря
#   none          — якорей нет: ни шаблона, ни результата пайплайна (в т.ч. LLM недоступен)
CASCADE_LEVELS = ("template", "llm_pipeline", "none")


def cascade_level(result: Any) -> str:
    """Какой уровень каскада дал результат (значение из CASCADE_LEVELS)."""
    anchors = getattr(result, "anchors", None) or []
    path = ((getattr(result, "pipeline_debug", None) or {}).get("timings_ms") or {}).get("path")
    if not anchors:
        return "none"
    return "template" if path == "template" else "llm_pipeline"
