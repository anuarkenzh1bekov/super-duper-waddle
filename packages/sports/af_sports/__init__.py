"""Sport plugins (shared package for cv-pipeline and agent)."""

from af_sports.base import EventShare, EventTypeDef, MetricDef, SportManifest, ZoneDef
from af_sports.derived import event_metrics
from af_sports.registry import all_sports, get_sport, plugin_version, sport_version, sync_registry

__all__ = [
    "EventShare",
    "EventTypeDef",
    "MetricDef",
    "SportManifest",
    "ZoneDef",
    "all_sports",
    "event_metrics",
    "get_sport",
    "plugin_version",
    "sport_version",
    "sync_registry",
]
