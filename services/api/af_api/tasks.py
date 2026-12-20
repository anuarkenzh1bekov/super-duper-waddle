"""Send tasks to the pipeline by name (the api code does not import pipeline code)."""

from __future__ import annotations

from typing import Protocol

from af_contracts import QUEUE_CPU, TASK_VALIDATE_VIDEO


class TaskSender(Protocol):
    def validate_video(self, asset_id: str) -> None: ...


class CeleryTaskSender:
    def __init__(self, redis_url: str) -> None:
        from celery import Celery

        self._app = Celery("af_api", broker=redis_url)

    def validate_video(self, asset_id: str) -> None:
        self._app.send_task(TASK_VALIDATE_VIDEO, args=[asset_id], queue=QUEUE_CPU)
