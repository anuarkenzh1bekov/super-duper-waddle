"""Celery task names: shared contract between api and cv-pipeline (api sends by name, code does not import)."""

TASK_VALIDATE_VIDEO = "af.validate_video"
TASK_RUN_STAGE = "af.run_stage"
TASK_PROCESS_OUTBOX = "af.process_outbox"
QUEUE_CPU = "cpu"
QUEUE_GPU = "gpu"
