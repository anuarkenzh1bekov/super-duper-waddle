"""Имена Celery-задач: общий контракт api ↔ cv-pipeline (api отправляет по имени, код не импортирует)."""

TASK_VALIDATE_VIDEO = "af.validate_video"
TASK_RUN_STAGE = "af.run_stage"
TASK_PROCESS_OUTBOX = "af.process_outbox"
QUEUE_CPU = "cpu"
QUEUE_GPU = "gpu"
