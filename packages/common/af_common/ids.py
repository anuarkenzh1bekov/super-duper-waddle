"""Идентификаторы: uuid v7 (сортируются по времени), генерирует приложение, а не БД."""

from __future__ import annotations

import os
import time
import uuid


def new_id() -> uuid.UUID:
    """uuid v7. В Python 3.14+ берём из стандартной библиотеки, иначе собираем вручную."""
    native = getattr(uuid, "uuid7", None)
    if native is not None:
        return native()
    ts_ms = int(time.time() * 1000) & ((1 << 48) - 1)
    rand = int.from_bytes(os.urandom(10), "big")
    rand_a = (rand >> 62) & 0xFFF  # 12 бит
    rand_b = rand & ((1 << 62) - 1)  # 62 бита
    value = (ts_ms << 80) | (0x7 << 76) | (rand_a << 64) | (0b10 << 62) | rand_b
    return uuid.UUID(int=value)


def new_id_str() -> str:
    return str(new_id())
