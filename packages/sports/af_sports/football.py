from __future__ import annotations

from af_sports.base import EventShare, EventTypeDef, MetricDef, SportManifest, ZoneDef

FOOTBALL = SportManifest(
    code="football",
    version="0.1.0-skeleton",
    pitch_length_cm=10500,
    pitch_width_cm=6800,
    n_periods=2,
    period_kind="half",
    event_types=(
        EventTypeDef(
            "pass",
            participant_roles=("passer", "receiver"),
            attrs_schema={
                "pass_length_cm": {"type": "int", "min": 0},
                "restart_kind": {
                    "type": "enum",
                    "values": ["open_play", "goal_kick", "free_kick", "throw_in", "corner"],
                },
            },
        ),
        EventTypeDef(
            "shot",
            participant_roles=("shooter",),
            attrs_schema={"on_target": {"type": "bool"}},
        ),
        EventTypeDef("possession_loss", participant_roles=("player",)),
        EventTypeDef("ball_recovery", participant_roles=("player",)),
        EventTypeDef(
            "set_piece",
            participant_roles=("taker",),
            attrs_schema={"kind": {"type": "enum", "values": ["free_kick", "corner", "throw_in"]}},
        ),
    ),
    metrics=(
        MetricDef("possession_share", unit="%", scopes=("team", "period"), min_effect=5.0),
        MetricDef("pass_accuracy", unit="%", scopes=("team", "period"), min_effect=5.0,
                  share=EventShare("pass", outcome="success")),
        MetricDef("compactness_hull_m2", unit="m2", scopes=("team", "period"), min_effect=100.0),
        MetricDef("distance_m", unit="m", scopes=("player_track",), min_effect=300.0),
    ),
    zones=(
        ZoneDef("own_third", (0.0, 1 / 3), (0.0, 1.0)),
        ZoneDef("middle_third", (1 / 3, 2 / 3), (0.0, 1.0)),
        ZoneDef("final_third", (2 / 3, 1.0), (0.0, 1.0)),
        ZoneDef("central_corridor", (0.0, 1.0), (1 / 3, 2 / 3)),
    ),
)
