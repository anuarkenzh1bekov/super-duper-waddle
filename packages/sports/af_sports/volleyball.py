from __future__ import annotations

from af_sports.base import EventShare, EventTypeDef, MetricDef, SportManifest, ZoneDef

VOLLEYBALL = SportManifest(
    code="volleyball",
    version="0.1.0-skeleton",
    pitch_length_cm=1800,
    pitch_width_cm=900,
    n_periods=5,
    period_kind="set",
    event_types=(
        EventTypeDef("serve", participant_roles=("server",), attrs_schema={"in_play": {"type": "bool"}}),
        EventTypeDef("receive", participant_roles=("receiver",)),
        EventTypeDef("set", participant_roles=("setter",)),
        EventTypeDef("attack", participant_roles=("attacker",), attrs_schema={"kill": {"type": "bool"}}),
        EventTypeDef("block", participant_roles=("blocker",)),
        EventTypeDef("rally", kind="interval"),
    ),
    metrics=(
        MetricDef("attack_efficiency", unit="%", scopes=("team", "period"), min_effect=5.0,
                  share=EventShare("attack", attr="kill")),
        MetricDef("serve_in_rate", unit="%", scopes=("team", "period"), min_effect=5.0,
                  share=EventShare("serve", attr="in_play")),
    ),
    zones=(
        # x runs from the own end line (0) to the opponent's (1), so the net is at 0.5 and the attack line,
        # 3 m from the net on an 18 m court, is at 1/3
        ZoneDef("front_row", (1 / 3, 0.5), (0.0, 1.0)),
        ZoneDef("back_row", (0.0, 1 / 3), (0.0, 1.0)),
        ZoneDef("opponent_court", (0.5, 1.0), (0.0, 1.0)),
    ),
)
