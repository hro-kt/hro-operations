"""本番の判断を、今のデータで計算し直して突き合わせる(ロジックの監査)。

★バックテストの成績が本番に当てはまるのは、**本番が判断の瞬間に見ていたデータ**と
  **バックテストが後から見るデータ**が同じときだけ。次のどれかがあると食い違う:
    - 収集の書き込みが判断の読み出しに間に合っていない(後から見ると在るが、当時は無かった)
    - Windows(判断する機)と VM(収集する機)の時計のずれ
    - 収集の遅れで、決定時点のスナップが想定より古い
  推測せず、bet_decision_logs に残した「当時の値」と、同じ関数(flow_scores)での
  再計算を1頭ずつ比べる。

★もう一つ、負けが運の範囲かを見る。単勝オッズから市場が見込む的中確率(≒0.8/オッズ)で
  「この買い目で的中がこれ以下になる確率」を出す。エッジがあるなら実際はこれより当たるはず。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .flow_signal import FlowConfig, eligible, flow_scores

TAKEOUT_KEEP = 0.80          # 単勝の払戻率(控除率20%)

_SQL_LOGS = """
SELECT budget_key, race_id, selection_id, decision, constraints
  FROM bet_decision_logs
 WHERE budget_key BETWEEN %(d0)s AND %(d1)s
   AND bet_type = 'win' AND selection_id ~ '^[0-9]+$'
 ORDER BY budget_key, race_id, selection_id
"""

# レースごと見送った理由(selection_id='*' の行)。バックテストには無い規則で
# 本番だけ見送っていないかを見る。
_SQL_SKIPS = """
SELECT reason, count(DISTINCT race_id) AS races
  FROM bet_decision_logs
 WHERE budget_key BETWEEN %(d0)s AND %(d1)s AND bet_type = 'win' AND selection_id = '*'
 GROUP BY 1 ORDER BY 2 DESC
"""

_SQL_PAY = """
SELECT year||month_day||jyo_cd||kaiji||nichiji||race_num AS rid,
       regexp_replace(kumi,'[^0-9]','','g') AS umaban, pay
  FROM nl_hr
 WHERE bet_type = 'tan' AND jyo_cd BETWEEN '01' AND '10'
   AND year||month_day BETWEEN %(d0)s AND %(d1)s
"""

_SQL_BOUGHT = """
SELECT race_id, selection_id, status
  FROM bet_results
 WHERE budget_key BETWEEN %(d0)s AND %(d1)s AND bet_type = 'win' AND mode = 'live'
"""


def race_tuple(rid: str) -> tuple[str, ...]:
    return (rid[0:4], rid[4:8], rid[8:10], rid[10:12], rid[12:14], rid[14:16])


def config_from_payload(p: dict) -> tuple[FlowConfig, float | None]:
    """判断記録に残した設定から FlowConfig を組み直す。閾値は当時使った値。"""
    c = p.get("config") or {}
    thr = (p.get("threshold") or {}).get("value")
    cfg = FlowConfig(
        lead_seconds=int(c.get("lead_sec") or 60), flow_minutes=int(c.get("flow_minutes") or 6),
        threshold=float(thr or 0.0), source=c.get("source") or "netkeiba",
        normalize=bool(c.get("normalize")), bet_type="tan",
        min_ninki=int(c.get("min_ninki") or 0), max_ninki=int(c.get("max_ninki") or 0),
        min_tan_odds=float(c.get("min_tan_odds") or 0.0),
        max_tan_odds=float(c.get("max_tan_odds") or 0.0),
        min_horses=int(c.get("min_horses") or 0))
    return cfg, thr


@dataclass
class RaceDiff:
    rid: str
    live_lead: int | None = None        # 本番が使った決定時点スナップ(発走の何秒前)
    replay_lead: int | None = None      # 今計算し直すと使われるスナップ
    live_picks: set = field(default_factory=set)
    replay_picks: set = field(default_factory=set)
    live_tan: dict = field(default_factory=dict)      # 馬番 -> 当時の単勝オッズ
    replay_tan: dict = field(default_factory=dict)
    max_score_gap: float = 0.0          # 同じ馬のスコア差の最大(絶対値)
    replay_empty: bool = False

    @property
    def snapshot_differs(self) -> bool:
        return (self.live_lead is not None and self.replay_lead is not None
                and self.live_lead != self.replay_lead)


def compare_race(rid: str, live_rows: list[dict], replay_sc: dict, cfg: FlowConfig,
                 thr: float | None) -> RaceDiff:
    """1レースぶんの突き合わせ。live_rows は bet_decision_logs の行(馬ごと)。"""
    d = RaceDiff(rid=rid)
    live_score: dict[str, float] = {}
    for r in live_rows:
        p = r["constraints"] or {}
        sig, mkt = p.get("signal") or {}, p.get("market") or {}
        um = r["selection_id"]
        if sig.get("lead_late_sec") is not None:
            d.live_lead = int(sig["lead_late_sec"])
        if sig.get("score") is not None:
            live_score[um] = float(sig["score"])
        if mkt.get("tan_odds") is not None:
            d.live_tan[um] = float(mkt["tan_odds"])
        if r["decision"] == "accepted":
            d.live_picks.add(um)
    if not replay_sc:
        d.replay_empty = True
        return d
    d.replay_lead = next(iter(replay_sc.values())).get("lead_late")
    d.replay_tan = {um: x["tan_odds"] for um, x in replay_sc.items()}
    # ★本番と同じ「実効窓」の規則を当てる(flow_orders と同じ式)。
    first = next(iter(replay_sc.values()))
    want, got = cfg.flow_minutes * 60 - cfg.lead_seconds, first.get("window_sec")
    window_ok = got is None or abs(got - want) <= cfg.window_tolerance_sec
    if thr is not None and window_ok:
        d.replay_picks = {um for um, x in eligible(cfg, replay_sc).items()
                          if x["score"] >= thr}
    gaps = [abs(live_score[um] - x["score"]) for um, x in replay_sc.items()
            if um in live_score]
    d.max_score_gap = max(gaps) if gaps else 0.0
    return d


def prob_hits_at_most(ps: list[float], k: int) -> float:
    """独立な的中確率 ps のとき、的中が k 本以下になる確率(厳密な畳み込み)。"""
    dist = [1.0]
    for p in ps:
        nxt = [0.0] * (len(dist) + 1)
        for i, q in enumerate(dist):
            nxt[i] += q * (1.0 - p)
            nxt[i + 1] += q * p
        dist = nxt
    return sum(dist[:k + 1])


def summarize(picks: list[tuple[str, str, float]], pay: dict, settled: set) -> dict:
    """picks = [(rid, 馬番, 単勝オッズ)]。払戻の確定したレースだけで集計する。"""
    rows = [(rid, um, tan) for rid, um, tan in picks if rid in settled]
    n = len(rows)
    payout = sum(int(pay.get((rid, um)) or 0) for rid, um, _ in rows)
    hits = sum(1 for rid, um, _ in rows if pay.get((rid, um)))
    ps = [min(1.0, TAKEOUT_KEEP / tan) for _, _, tan in rows if tan and tan > 0]
    return {"n": n, "unsettled": len(picks) - n, "hits": hits,
            "roi": (payout / (n * 100.0)) if n else None,
            "expected_hits_market": sum(ps),
            "p_hits_le_observed": prob_hits_at_most(ps, hits) if ps else None}


def audit(db, d_from: str, d_to: str) -> dict:
    logs = db.query(_SQL_LOGS, {"d0": d_from, "d1": d_to})
    by_race: dict[str, list[dict]] = {}
    day_of: dict[str, str] = {}
    for r in logs:
        by_race.setdefault(r["race_id"], []).append(r)
        day_of[r["race_id"]] = r["budget_key"]
    pay_rows = db.query(_SQL_PAY, {"d0": d_from, "d1": d_to})
    pay = {(r["rid"], r["umaban"]): r["pay"] for r in pay_rows}
    settled = {r["rid"] for r in pay_rows}
    bought = {(r["race_id"], r["selection_id"]): r["status"]
              for r in db.query(_SQL_BOUGHT, {"d0": d_from, "d1": d_to})}

    diffs: list[RaceDiff] = []
    for rid, rows in by_race.items():
        payload = next((r["constraints"] for r in rows if r["constraints"]), None)
        if not payload:
            continue
        cfg, thr = config_from_payload(payload)
        sc = flow_scores(db, race_tuple(rid), cfg)
        diffs.append(compare_race(rid, rows, sc, cfg, thr))

    live = [(d.rid, um, d.live_tan.get(um) or 0.0) for d in diffs for um in d.live_picks]
    replay = [(d.rid, um, d.replay_tan.get(um) or 0.0) for d in diffs for um in d.replay_picks]
    submitted = [(rid, um, tan) for rid, um, tan in live
                 if bought.get((rid, um)) == "submitted"]
    days: dict[str, dict] = {}
    for rid, um, _ in live:
        x = days.setdefault(day_of[rid], {"n": 0, "hits": 0, "payout": 0, "unsettled": 0})
        if rid not in settled:
            x["unsettled"] += 1
            continue
        x["n"] += 1
        x["hits"] += 1 if pay.get((rid, um)) else 0
        x["payout"] += int(pay.get((rid, um)) or 0)
    skips = [(r["reason"], r["races"]) for r in db.query(_SQL_SKIPS, {"d0": d_from, "d1": d_to})]
    return {"diffs": diffs, "days": days, "skips": skips,
            "live": summarize(live, pay, settled),
            "submitted": summarize(submitted, pay, settled),
            "replay": summarize(replay, pay, settled)}
