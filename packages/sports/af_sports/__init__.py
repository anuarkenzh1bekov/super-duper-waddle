"""Sport plugins (shared package for cv-pipeline and agent)."""

from af_sports.base import EventTypeDef, MetricDef, SportManifest, ZoneDef
from af_sports.registry import all_sports, get_sport, plugin_version, sync_registry

__all__ = [
    "EventTypeDef",
    "MetricDef",
    "SportManifest",
    "ZoneDef",
    "all_sports",
    "get_sport",
    "plugin_version",
    "sync_registry",
]
