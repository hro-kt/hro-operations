from hro_operations.flow_signal import FlowConfig
from hro_operations.live_audit import (compare_race, config_from_payload,
                                       prob_hits_at_most, race_tuple, summarize)


def _row(um, decision, score, lead, tan):
    return {"selection_id": um, "decision": decision,
            "constraints": {"signal": {"score": score, "lead_late_sec": lead},
                            "market": {"tan_odds": tan}}}


def _sc(um, score, lead, tan, ninki):
    return um, {"score": score, "lead_late": lead, "tan_odds": tan, "ninki": ninki}


def test_identical_data_gives_no_difference():
    cfg = FlowConfig(min_ninki=7, bet_type="tan")
    live = [_row("01", "accepted", 0.05, 95, 30.0), _row("02", "rejected", 0.01, 95, 40.0)]
    sc = dict([_sc("01", 0.05, 95, 30.0, 8), _sc("02", 0.01, 95, 40.0, 9)])
    d = compare_race("r", live, sc, cfg, 0.04)
    assert not d.snapshot_differs and d.live_picks == d.replay_picks == {"01"}
    assert d.max_score_gap == 0.0


def test_a_newer_snapshot_in_replay_is_flagged():
    """★後から見ると当時より新しいスナップが在る = 当時は間に合っていなかった。"""
    cfg = FlowConfig(min_ninki=7, bet_type="tan")
    live = [_row("01", "rejected", 0.01, 112, 30.0)]
    sc = dict([_sc("01", 0.06, 81, 28.0, 8)])
    d = compare_race("r", live, sc, cfg, 0.04)
    assert d.snapshot_differs and d.live_lead == 112 and d.replay_lead == 81
    assert d.replay_picks == {"01"} and d.live_picks == set()


def test_replay_applies_the_same_ninki_band():
    cfg = FlowConfig(min_ninki=7, bet_type="tan")
    sc = dict([_sc("01", 0.9, 81, 3.0, 2)])            # 人気2番 → 帯の外
    d = compare_race("r", [_row("01", "rejected", 0.9, 81, 3.0)], sc, cfg, 0.04)
    assert d.replay_picks == set()


def test_prob_hits_at_most():
    assert abs(prob_hits_at_most([0.5, 0.5], 0) - 0.25) < 1e-12
    assert abs(prob_hits_at_most([0.5, 0.5], 1) - 0.75) < 1e-12
    assert prob_hits_at_most([0.1] * 5, 5) == 1.0 or abs(prob_hits_at_most([0.1] * 5, 5) - 1) < 1e-12


def test_summarize_skips_unsettled_and_uses_market_prob():
    picks = [("a", "01", 40.0), ("b", "02", 20.0), ("c", "03", 10.0)]
    pay = {("b", "02"): 2000}
    s = summarize(picks, pay, settled={"a", "b"})
    assert s["n"] == 2 and s["unsettled"] == 1 and s["hits"] == 1
    assert s["roi"] == 10.0
    assert abs(s["expected_hits_market"] - (0.8 / 40 + 0.8 / 20)) < 1e-12


def test_config_and_race_tuple():
    cfg, thr = config_from_payload({"config": {"source": "netkeiba", "lead_sec": 80,
                                               "flow_minutes": 6, "min_ninki": 7},
                                    "threshold": {"value": 0.0402}})
    assert (cfg.source, cfg.lead_seconds, cfg.min_ninki, thr) == ("netkeiba", 80, 7, 0.0402)
    assert race_tuple("2026112108050712") == ("2026", "1121", "08", "05", "07", "12")
