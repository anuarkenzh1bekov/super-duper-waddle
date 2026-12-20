"""Контракт спорт-плагина (минимальная версия каркаса).

Плагин описывает вид спорта: площадку, типы событий и их атрибуты, метрики, зоны. Детекторы
событий и тактика появятся вместе с реальными моделями; пока пайплайн использует манифест для
наполнения справочников БД, а mock-стадии генерируют события из этого словаря.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class EventTypeDef:
    code: str
    participant_roles: tuple[str, ...] = ()
    attrs_schema: dict[str, Any] = field(default_factory=dict)
    kind: str = "point"  # point | interval


@dataclass(frozen=True)
class MetricDef:
    name: str
    unit: str = ""
    scopes: tuple[str, ...] = ("match",)
    min_effect: float | None = None  # практически значимая разница (для вердикта агента)
    description_code: str | None = None


@dataclass(frozen=True)
class ZoneDef:
    """Зона в долях площадки в системе «команда атакует вправо» (x: 0 своя линия ворот → 1 чужая)."""

    code: str
    x: tuple[float, float]
    y: tuple[float, float]
    relative_to_attack: bool = True

    def polygon(self) -> dict[str, Any]:
        return {"type": "rect", "x": list(self.x), "y": list(self.y)}


@dataclass(frozen=True)
class SportManifest:
    code: str
    version: str
    pitch_length_cm: int
    pitch_width_cm: int
    n_periods: int
    period_kind: str  # half | set
    event_types: tuple[EventTypeDef, ...]
    metrics: tuple[MetricDef, ...]
    zones: tuple[ZoneDef, ...] = ()

    def event_type(self, code: str) -> EventTypeDef:
        for e in self.event_types:
            if e.code == code:
                return e
        raise KeyError(code)
