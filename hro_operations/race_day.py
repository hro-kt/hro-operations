"""開催日ランナー(Linux 側)。

当日の JRA レースを nl_ra から取得し、各レースの発走時刻 − lead 秒(既定 T-30s)に
    build_race_features → 能力値(win/place) → PL 候補 → フラット¥100 選別 (hro-backtest.harness)
    → paper 購入(hro-buyer: 締切/発売可否/実行直前ガード)
を実行して結果 JSONL に追記する。**実投票はしない(paper)**。

検証済みのフラット複勝戦略(min_er>=1.3 & min_prob>=0.15, ¥100)をそのまま前向きに回すのが目的。
モデルは学習時と同じ特徴スキーマ(例: HRO_ABLATE_SED=1 の no-SED 279)である必要がある
(harness.load_models が schema hash 不一致なら fail-fast)。
"""

from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import dataclass, field, replace
from datetime import datetime

from hro_features.config import load_config as load_features_config
from hro_features.db import FeatureDB
from hro_optimizer.config import BettingConfig, KellyConfig, SimConfig
from hro_optimizer.db import connect as opt_connect
from hro_moneymanager.config import MoneyManagerConfig

# ★hro_backtest は LightGBM(hro-predictor)を引き込む重い依存。flow 戦略はモデルを
#   一切使わないので、モジュール冒頭で読むとモデル用の一式が無い機械(IPAT を叩く
#   Windows 等)で ImportError になり、model-free のはずの戦略が動かせない。
#   実際に使うモデル分岐の中で遅延 import する。

from hro_buyer.config import BuyerConfig
from hro_buyer.models import COMMITTED_STATUSES, MODE_LIVE, MODE_PAPER
from hro_buyer.postgres import (
    JST,
    PostgresConfig,
    PostgresDeadlineProvider,
    PostgresResultSink,
    PostgresSaleProvider,
    deadline_from,
)
from hro_buyer.service import BuyerService
from hro_buyer.sinks import JsonlResultSink
from hro_buyer.sources import InMemoryOrderSource

log = logging.getLogger("hro_operations")

_JRA_JYO = ("01", "02", "03", "04", "05", "06", "07", "08", "09", "10")


@dataclass
class DayConfig:
    """開催日ランナーの設定。"""

    date: str  # YYYYMMDD (JST)
    win_model: str
    place_model: str
    results_path: str
    min_er: float = 1.3
    min_prob: float = 0.15
    flat_amount: int = 100
    max_odds_age: float = 60.0  # live 鮮度上限(秒)。poll-odds は10s周期なので余裕
    lead_seconds: int = 30  # 発走時刻 − これ秒 に発注(T-30s)
    grace_seconds: int = 180  # 締切をこれ秒超過していたら見送り(遅延起動の取りこぼし防止)
    # ★発売締切は発走時刻ちょうどではない。IPAT の画面実測では **発走の1分前**
    #   (中山10R 発走15:05 / 締切15:04、阪神10R 発走14:50 / 締切14:49)。
    #   ここを0にすると「まだ買える」と誤判定して締切後に投票しようとする。
    deadline_lead_seconds: int = 60
    # 判断の何秒前に画面をレース/式別まで進めておくか(preselect)。締切直前に残す
    # 作業を馬番と金額だけにするための前倒し。live 以外では何も起きない。
    preselect_lead_seconds: int = 120
    mode: str = MODE_PAPER
    bet_types: tuple[str, ...] = ("place",)
    source: str = "live"  # live=ts_sokuho(本番) / confirmed=nl_o*(過去レースでの検証用)
    max_odds: float = 50.0  # オッズ上限。★trioは配当が数十〜数千倍なので 50 だと全弾き→trioは2000等に上げる
    # --- trio運用(er_cal帯選別・較正・分数Kelly) ---
    max_er: float | None = None       # 期待値の上限(帯選別)。trioは [min_er, max_er)=例[1.7,2.0)
    calib_path: str | None = None     # trio較正JSON(fit-trio-calib出力)。EV計算前に組合せ確率へ適用
    simultaneous: bool = False        # True=レース内joint Kelly(trioは脚が相関するので推奨)
    bankroll: int = 0                 # >0 で分数Kelly(0=flat_amountのまま)
    kelly_fraction: float = 0.25      # フラクショナルケリー係数(裾が重いので保守的に1/4)
    daily_budget: int = 20_000        # 1日購入上限(Kelly時)
    race_max_amount: int = 10_000     # 1レース購入上限(Kelly時)
    ticket_min_amount: int = 100      # 1点最低額
    ticket_max_amount: int = 5_000    # 1点最大額
    max_tickets_per_race: int = 3     # 1レース最大点数
    ev_lcb_z: float = 0.0             # EV下側信頼限界のz(0=従来)。MC二項SEでpを保守化=勝者の呪い対策
    # flow シグナル運用(モデル非使用)。strategy="flow" で有効化。
    strategy: str = "model"          # model | flow
    # ★この開催日の購入指示が依拠する戦略の版(strategy_versions.id)。
    #   run_day が起動時に解決して入れる。設定ではなく実行時の結果。
    strategy_version_id: int | None = None
    flow_threshold: float = 0.0                          # fit 期間の分位から決めた絶対閾値
    # ★リード別の閾値。配信遅れで決定時点がレースごとに変わる(2026-09-21 実測:
    #   T-120s が41%、残りは T-180s)。スコアの尺度もリードで変わるので、単一の閾値だと
    #   片方でほぼ0件になる。指定すると実測リードに対応する値で判定する。
    flow_thresholds: dict[int, float] | None = None
    # ★買う券種。単勝×人気7+×上位5% が OOS 1.6690(P=0.007)で複勝(1.0768)を大きく
    #   上回ったため可変にした。既定は従来どおり複勝。単勝に変えるなら IPAT の
    #   画面遷移を dry-vote で再検証すること(レシピは複勝で検証済み)。
    flow_bet_type: str = "fuku"      # fuku | tan | umatan
    flow_partners: int = 3           # 馬単の相手に使う人気上位の頭数
    flow_min_ninki: int = 0
    flow_max_ninki: int = 0
    # ★決定時点の単勝オッズ帯。人気帯と近いが**頭数で正規化されていない**ので別物。
    #   2026-11-02 の2窓OOS(単勝/人気7+/ts@T-60s/上位5%):
    #     全帯          窓1 1.4583(774本) / 窓2 1.5772(690本)
    #     20倍以上      窓1 1.4980(710本) / 窓2 **1.9069**(641本) P=0.000
    #   外れる 7-20倍 だけを取り出すと 窓1 1.31 / 窓2 0.90 で、
    #   «負ける帯» ではなく **«当てにならない帯»**。3期間の過去記録
    #   (4.0-20倍「前後で入れ替わり一貫性なし」)と5窓ぶん一致した。
    flow_min_tan_odds: float = 0.0
    flow_max_tan_odds: float = 0.0
    # ★複勝は出走8頭以上で3着まで、5〜7頭は2着まで、4頭以下は発売なし。
    #   複勝を買うなら 8 を指定して条件を揃える。
    flow_min_horses: int = 0
    # ★1レースで買う上限(0=無制限)。順次処理では2件目以降が締切を超える
    flow_max_per_race: int = 0
    flow_lead_seconds: int = 60      # 決定時点 = 発走 − これ秒(0B41 の格子は T−60s)
    flow_minutes: int = 6            # フロー起点 = 発走 − これ分
    # ts(公式時系列 0B41) | sokuho(自前ポーリング 0B30) | netkeiba(実時刻・秒単位)
    # ★netkeiba だけ時間軸が分格子でなく実時刻なので、flow_lead_seconds を秒で細かく
    #   指定できる(例 75)。JV-Link は配信遅れで T-120s が限界。
    flow_source: str = "ts"
    # --- live(IPAT 実投票)。mode="live" のとき有効。多重ゲート: confirm_live + 1件/1日上限 + レシピ verified ---
    confirm_live: bool = False
    ipat_recipe: str | None = None      # レシピ JSON(hro-buyer ipat show-recipe の雛形を実画面で調整)
    ipat_headless: bool = True
    # ★1レースの全券種(単勝+馬単１着ながし)を購入予定リストにまとめ、確認・送信を1回にする。
    #   既定 False。hro-buyer `ipat dry-vote --race-orders` で実画面を確かめてから有効にする。
    ipat_combine_race: bool = False
    ipat_screenshot_dir: str | None = None
    manual_confirm: bool = False        # 確認画面ごとに端末で y を求める(半自動)
    max_amount_per_order: int = 0       # live 必須(>0)
    max_amount_per_day: int = 0         # live 必須(>0)
    max_amount_per_race: int = 0
    # 券種別プラン(併用運用)。各 dict: {bet_types, min_er, max_er, min_prob, max_odds}。
    # 空なら従来の単一設定(min_er/max_er/min_prob/bet_types)。例: trio帯[1.7,2.0] と wide er>=1.7&prob>=0.10 同時。
    plans: tuple = ()

    def __post_init__(self) -> None:
        # ★`~` を必ず展開する。Windows の PowerShell は**外部コマンドの引数の `~` を
        #   展開しない**ので、`--ipat-recipe ~/ipat_recipe.json` がリテラルのまま届く
        #   (2026-10-03 に show-recipe --out で実害)。これまで check_recipe_verified は
        #   展開した path で見るのに build_day_executor は生のまま渡しており、
        #   「起動検査は通るのに実行時にレシピが読めない」がありえた。
        if self.ipat_recipe:
            self.ipat_recipe = os.path.expanduser(self.ipat_recipe)


def _betting(cfg: DayConfig) -> BettingConfig:
    # confirmed/replay は鮮度概念なし=無制限。live は max_odds_age で締める。
    age = float("inf") if cfg.source in ("confirmed", "replay") else cfg.max_odds_age
    return BettingConfig(
        min_expected_return=cfg.min_er,
        max_expected_return=cfg.max_er,     # er_cal帯の上限(None=無し)
        min_probability=cfg.min_prob,
        max_odds=cfg.max_odds,              # ★trioは既定50だと全弾き。cfg(preset trio=2000)を反映
        max_odds_age_seconds=age,
        allowed_bet_types=tuple(cfg.bet_types),
        ev_lcb_z=cfg.ev_lcb_z,
    )


def _betting_plans(cfg: DayConfig) -> list:
    """券種別プラン(cfg.plans)を BettingConfig のリストに。空なら単一設定を1件だけ。"""
    if not cfg.plans:
        return [_betting(cfg)]
    age = float("inf") if cfg.source in ("confirmed", "replay") else cfg.max_odds_age
    out = []
    for p in cfg.plans:
        out.append(BettingConfig(
            min_expected_return=p.get("min_er", cfg.min_er),
            max_expected_return=p.get("max_er", cfg.max_er),
            min_probability=p.get("min_prob", cfg.min_prob),
            max_odds=p.get("max_odds", cfg.max_odds),
            max_odds_age_seconds=age,
            allowed_bet_types=tuple(p["bet_types"]),
            ev_lcb_z=p.get("ev_lcb_z", cfg.ev_lcb_z),
        ))
    return out


def _money(cfg: DayConfig) -> MoneyManagerConfig:
    """bankroll>0 なら分数Kelly、そうでなければ従来のフラット固定額。"""
    if cfg.bankroll > 0:
        # 分数Kelly: 金額 = kelly_fraction × fractional_kelly_multiplier × bankroll、券/レース/日で上限。
        return MoneyManagerConfig(
            flat_amount=0,                                  # 0=Kelly経路
            bankroll=cfg.bankroll,
            fractional_kelly_multiplier=cfg.kelly_fraction,
            ticket_min_amount=cfg.ticket_min_amount,
            ticket_max_amount=cfg.ticket_max_amount,
            max_tickets_per_race=cfg.max_tickets_per_race,
            daily_budget=cfg.daily_budget,
            race_max_amount=cfg.race_max_amount,
        )
    a = cfg.flat_amount                                     # フラット(検証と同一土俵)
    return MoneyManagerConfig(
        flat_amount=a, ticket_min_amount=a, ticket_max_amount=a,
        max_tickets_per_race=999, daily_budget=10 ** 9, race_max_amount=10 ** 9,
    )


def day_races(db: FeatureDB, date: str) -> list[tuple[tuple[str, ...], str]]:
    """当日の JRA レース [(race_key6, hasso_time"HHMM")] を発走時刻順で返す(nl_ra)。

    未来の開催日は feat_labels(結果)にはまだ無いので、レース master の nl_ra から引く。
    synchronizer が当日の RA を同期していないと空になる。
    """
    y, md = date[:4], date[4:]
    rows = db.query(
        "SELECT DISTINCT year, month_day, jyo_cd, kaiji, nichiji, race_num, hasso_time "
        "FROM nl_ra "
        "WHERE year = %(y)s AND month_day = %(md)s "
        "  AND jyo_cd IN ('01','02','03','04','05','06','07','08','09','10') "
        "  AND hasso_time IS NOT NULL AND hasso_time <> ''",
        {"y": y, "md": md},
    )
    seen: dict[tuple[str, ...], str] = {}
    for r in rows:
        key = (r["year"], r["month_day"], r["jyo_cd"],
               r["kaiji"], r["nichiji"], r["race_num"])
        seen.setdefault(key, str(r["hasso_time"]))  # 複数版があれば最初を採用
    items = list(seen.items())
    items.sort(key=lambda kh: (kh[1], kh[0][2], kh[0][5]))  # hasso_time, jyo, race
    return items


_CALIB_CACHE: dict = {}


def _calibrators(path: str | None) -> dict | None:
    """trio較正JSON(fit-trio-calib出力)をパスでキャッシュして読む。None=較正なし。"""
    if not path:
        return None
    if path not in _CALIB_CACHE:
        from hro_optimizer.calibration import load_calibrators
        _CALIB_CACHE[path] = load_calibrators(path)
    return _CALIB_CACHE[path]


def bet_plan(cfg: "DayConfig") -> list[tuple[str, int]]:
    """買う券種と1点の金額。`flow_bet_type` はカンマ区切りで複数指定できる。

    ★券種ごとに金額を変えられる(例 "tan:1000,umatan:100")。馬単は的中率1.2%・
      平均配当約190倍で谷が深いので、単勝と同額にすると資金曲線が持たない。
      省略時は flat_amount を使う。
    ★並び順がそのまま購入順になる。締切に間に合わない可能性があるなら、
      期待利益の大きい方を先に書くこと。
    """
    out: list[tuple[str, int]] = []
    for part in str(cfg.flow_bet_type or "fuku").split(","):
        part = part.strip()
        if not part:
            continue
        bt, _, amt = part.partition(":")
        out.append((bt.strip(), int(amt) if amt.strip().isdigit() else cfg.flat_amount))
    return out or [("fuku", cfg.flat_amount)]


def first_shikibetsu(cfg: "DayConfig") -> str:
    """最初に買う式別(hro_buyer の語)。preselect はこれを先に選んでおく。

    ★ここを間違えると preselect が**効かない**。画面は式別まで進めるので、
      違う式別を選んでおくと submit 時にキャッシュ(レース,式別)が一致せず、
      締切直前の窓で画面移動をやり直すことになる。
    ★flow の券種は cfg.flow_bet_type(tan/fuku/umatan)に入る。
      cfg.bet_types は**モデル戦略**の券種(既定 place)で、別物。
      2026-10-24 はこちらを渡していたため、flow で単勝を買う日に
      複勝を先に選んでいた。毎レース preselect が無駄になっていた。
    ★語も変換が要る。IPAT 側(SHIKIBETSU_CODE)の鍵は win/place/umatan で、
      設定の tan/fuku ではない。変換を忘れると preselect は黙って何もしない。
    """
    if cfg.strategy == "flow":
        from .flow_signal import BET_TYPE_CANON
        plan = bet_plan(cfg)            # 並び順 = 購入順
        if plan:
            return BET_TYPE_CANON.get(plan[0][0], plan[0][0])
    return cfg.bet_types[0] if cfg.bet_types else "place"


def flow_config(cfg: "DayConfig"):
    """DayConfig から FlowConfig を組む。**ここが唯一の組み立て場所**。

    ★戦略の版(strategy_versions)はこの結果をハッシュして作る。組み立てを2か所に
      書くと、片方に足した設定が版に入らず、**別の戦略が同じ版に見える**。
      税務の記録としては致命的なので、判断に使う物と記録する物を同じ関数から出す。
    """
    from .flow_signal import FlowConfig
    return FlowConfig(
        lead_seconds=cfg.flow_lead_seconds, flow_minutes=cfg.flow_minutes,
        threshold=cfg.flow_threshold, source=cfg.flow_source,
        thresholds=cfg.flow_thresholds,
        bet_type=bet_plan(cfg)[0][0],
        partners=cfg.flow_partners,
        min_ninki=cfg.flow_min_ninki, max_ninki=cfg.flow_max_ninki,
        min_tan_odds=cfg.flow_min_tan_odds, max_tan_odds=cfg.flow_max_tan_odds,
        min_horses=cfg.flow_min_horses,
        max_per_race=cfg.flow_max_per_race,
        max_odds=cfg.max_odds or 0.0)


def decide_orders(cfg: DayConfig, win_b, place_b, race: tuple[str, ...],
                  logs: list | None = None) -> tuple[dict | None, list]:
    """1レースの発注候補を live オッズで判断(較正→er_cal帯選別→分数Kelly)。
    戻り (abilities_dict|None, orders)。abilities は監視用 prediction_log 記録に使う。

    strategy="flow" のときはモデルを使わず、締切直前の単勝プール資金移動で選ぶ。
    ★検証(2026-09-25, ts_o1 13か月3,555レース, T-60s, 起点6分前, 上側5%):
      全期間 2,449件 ROI 1.0768 CI[1.005,1.158] P(<=1)=0.017
      OOS(閾値 202509-202602 → 検証 202603-202609) 1,584件 ROI 1.0941 P(<=1)=0.025
      ただし**13か月中5か月がマイナス**(0.91-1.37)。薄いエッジなので1日の結果では判断しない。
      T-60s は締切ちょうどで JV-Link では買えない。執行は netkeiba で T-75s に寄せる。
    abilities は None を返す(確率を推定しないので prediction_log には残らない)。
    """
    if cfg.strategy == "flow":
        from .flow_signal import flow_orders
        db = FeatureDB(load_features_config())
        try:
            fc = flow_config(cfg)
            # ★実際に使った閾値を記録に残す。thresholds を使うと flow_threshold は 0.0 の
            #   ままなので、単一値だけ書くと「どの閾値で買ったのか」が後から分からない。
            thr_note = (",".join(f"{k}:{v:+.4f}" for k, v in sorted(fc.thresholds.items()))
                        if fc.thresholds else f"{cfg.flow_threshold:+.4f}")
            mv = f"flow@{cfg.flow_source}:T-{cfg.flow_lead_seconds}s:{thr_note}"
            # ★券種は複数指定できる(例 "tan,umatan")。軸も閾値も同じで、同じ馬を
            #   別の券種でも買うだけなので、信号を2回計算する必要はない……が、
            #   flow_orders は券種ごとに組の作り方が違う(馬単は軸×相手)。
            #   素直に券種ごとに呼ぶ。1レース2回のDB往復は preselect より手前で済む。
            orders = []
            for bt, amount in bet_plan(cfg):
                orders += flow_orders(db, race, replace(fc, bet_type=bt), amount, mv,
                                      logs=logs)
            return None, orders
        finally:
            db.close()
    from hro_backtest import harness          # モデル戦略のみ(LightGBM を引き込む)

    db = FeatureDB(load_features_config())
    conn = opt_connect()
    try:
        abilities, orders = harness.orders_for_race_multi(
            db, conn, win_b, place_b, race,
            bettings=_betting_plans(cfg), money=_money(cfg),
            sim=SimConfig(), kelly=KellyConfig(),
            source=cfg.source, simultaneous=cfg.simultaneous,
            prob_calibrators=_calibrators(cfg.calib_path),
        )
        return abilities, orders
    finally:
        conn.close()
        db.close()


class _MultiResultSink:
    """複数の ResultSink に emit を配る(結果を JSONL=決済用 と DB=admin表示用 の両方へ)。"""

    def __init__(self, sinks: list) -> None:
        self._sinks = sinks

    def emit(self, results: list) -> None:
        for s in self._sinks:
            s.emit(results)


# 再実行で消す代わりに退避する表(29_tax_record.sql)
_ARCHIVED = (("bet_orders", "bet_orders_archive"),
             ("bet_decision_logs", "bet_decision_logs_archive"))


def _clear_race(cfg: DayConfig, race_id: str, *, reason: str = "run-day 再実行") -> None:
    """当該レース×budget_key の記録を**退避してから**入れ替える(冪等)。

    ★以前は DELETE していた。再実行のたびに記録が消えるので、証憑としては
      最も弱い形(後から書き換えられる記録に見える)になる。消す代わりに
      *_archive へ移し、「何をいつ訂正したか」を残す。
    ★退避先が無い環境(スキーマ未適用)でも開催日を止めない。退避できなければ
      警告を出して従来どおり入れ替える。**発注を止める理由にはしない**。
    """
    import psycopg
    pg = PostgresConfig.from_env()
    with psycopg.connect(pg.conninfo) as conn, conn.cursor() as cur:
        for src, dst in _ARCHIVED:
            try:
                cur.execute(
                    f"INSERT INTO {dst} SELECT s.*, now(), %s FROM {src} s "
                    "WHERE s.race_id=%s AND s.budget_key=%s",
                    (reason, race_id, cfg.date))
            except Exception as e:   # noqa: BLE001 - スキーマ未適用等
                conn.rollback()
                log.warning("%s への退避に失敗(入れ替えは続行): %s: %s",
                            dst, type(e).__name__, e)
        cur.execute("DELETE FROM bet_orders   WHERE race_id=%s AND budget_key=%s",
                    (race_id, cfg.date))
        # ★判断の記録も入れ替える。残すと再実行のたびに同じレースの却下理由が
        #   積み上がり、「人気帯で落ちた頭数」のような集計が壊れる。退避済み。
        cur.execute("DELETE FROM bet_decision_logs WHERE race_id=%s AND budget_key=%s",
                    (race_id, cfg.date))
        # live で成立(submitted/unknown)した行は監査記録なので絶対に消さない
        # (再起動時の preload の元でもある)。それ以外(paper/dry_run/skipped/failed)は消して再記録。
        cur.execute("DELETE FROM bet_results  WHERE race_id=%s AND budget_key=%s "
                    "AND NOT (mode=%s AND status = ANY(%s))",
                    (race_id, cfg.date, MODE_LIVE, sorted(COMMITTED_STATUSES)))
        conn.commit()


def _persist_orders(cfg: DayConfig, orders: list, logs: list | None = None, *,
                    decided_at: datetime | None = None) -> None:
    """発注候補を bet_orders へ、判断の根拠を bet_decision_logs へ記録する。

    ★以前は decision_logs を空で渡していた。「どのロジックでこう判断した」が
      bet_orders.reason の**文字列**にしか無く、後から機械的に切れなかった。
      flow は評価した全頭ぶん(却下も)を constraints に構造化して積む。
    ★**2回に分けて書く**。PostgresOrderSink.emit は orders と logs を同一
      トランザクションで入れるので、根拠の書き込みが失敗すると**購入指示まで
      巻き戻る**。根拠は後から読む資料で、購入指示は発注と突合の土台なので、
      前者の失敗で後者を落としてはいけない。根拠は警告だけ出して先へ進む。
    """
    from hro_moneymanager.postgres import PostgresOrderSink
    # ★購入の後に記録するので、記録した時刻ではなく**判断した時刻**を残す。
    now = decided_at or datetime.now(JST)
    sink = PostgresOrderSink(PostgresConfig.from_env(), budget_key=cfg.date,
                             decided_at=now)
    try:
        if orders:
            try:
                sink.emit(orders, [])
            except Exception as e:
                # ★ここで落ちると process_race が中断し、**購入まで到達しない**。
                #   例外を握りつぶす _run_races のログに紛れると気づけないので、
                #   何が起きているかを1行で名指しする。
                log.error("★購入指示を記録できないため、このレースは買いません: "
                          "%s: %s", type(e).__name__, str(e)[:200])
                raise
        if logs:
            # ★DecisionLog は frozen。代入すると FrozenInstanceError で例外が抜け、
            #   process_race が中断して **execute_orders に到達しない**
            #   = 全レースで1件も買わない(2026-10-11 に実害)。replace で作り直す。
            # ★スタンプ付けも含めて try の中に置く。購入指示を記録した**後**の処理が
            #   購入を止められる経路を残してはいけない。根拠は後から読む資料で、
            #   購入はその日しかできない。
            try:
                stamped = [lg if getattr(lg, "decided_at", None) is not None
                           else replace(lg, decided_at=now) for lg in logs]
                sink.emit([], stamped)
            except Exception as e:   # noqa: BLE001 - 根拠が残らなくても発注は続ける
                log.warning("判断の記録に失敗(購入指示は記録済み。購入は続けます): "
                            "%s: %s", type(e).__name__, e)
    finally:
        close = getattr(sink, "close", None)
        if callable(close):
            close()


def _buyer_config(cfg: DayConfig) -> BuyerConfig:
    return BuyerConfig(
        mode=cfg.mode,
        # ★bet_unit は「馬券の最小単位」= 100円。**1点の金額ではない**。
        #   flat_amount(1000)を入れていたため、券種ごとに金額を変えられるように
        #   した途端、馬単(100円)が `not a multiple of bet_unit 1000` で全件
        #   skipped になった(2026-10-10 に実害。購入指示は出ているのに買われない)。
        #   金額の上限は max_amount_per_order が別に持っている。
        bet_unit=(cfg.ticket_min_amount if cfg.bankroll > 0 else 100),
        require_deadline=True,
        confirm_live=cfg.confirm_live,
        max_amount_per_order=cfg.max_amount_per_order,
        max_amount_per_day=cfg.max_amount_per_day,
        max_amount_per_race=cfg.max_amount_per_race,
    )



def check_recipe_verified(cfg: DayConfig) -> None:
    """live の前に IPAT レシピが検証済みかを確かめる。

    ★verified の判定は**最終送信の直前**で行われる。そこで落ちると、ログイン・画面遷移・
      確認まで済ませた末に送信だけ拒否され、しかも**その時点では締切を過ぎている**ので
      その場で直しても間に合わない。2026-09-27 に開催中の全件がこれで失敗した。
      走り出す前に落とす(check_timing と同じ考え方)。
    """
    path = os.path.expanduser(cfg.ipat_recipe or "")
    if not path:
        raise TimingError("live には --ipat-recipe が必要です")
    if not os.path.exists(path):
        raise TimingError(f"IPAT レシピがありません: {path}")
    try:
        with open(path, encoding="utf-8") as fh:
            recipe = json.load(fh)
    except Exception as e:  # noqa: BLE001 - 読めない時点で live は始められない
        raise TimingError(f"IPAT レシピを読めません: {path} ({e})") from e
    # ★verified は**版に紐づける**。組み込みレシピが更新されたのにファイルが古いままだと、
    #   画面と手順が食い違ったまま「検証済み」として送信してしまう。
    #   版が上がったら検証をやり直す(お金が動くので摩擦は正しい)。
    try:
        from hro_buyer.ipat import RECIPE_VERSION
    except ModuleNotFoundError:
        RECIPE_VERSION = None
    ver = recipe.get("version")
    if RECIPE_VERSION is not None and ver != RECIPE_VERSION:
        raise TimingError(
            f"IPAT レシピが古い版です(ファイル {ver} / 組み込み {RECIPE_VERSION}): {path}\n"
            "  `hro-buyer ipat show-recipe --out <path>` で作り直し、"
            "`dry-vote --set-verified` で確認し直してください。")
    if not recipe.get("verified"):
        raise TimingError(
            f"IPAT レシピが未検証です(verified=false): {path}\n"
            "  `hro-buyer ipat dry-vote` で確認画面が意図どおりか確かめ、"
            "そのファイルの \"verified\" を true にしてください。\n"
            "  ★このまま走ると、確認画面まで進んだ末に**送信だけ拒否**され、"
            "締切を過ぎてから気付くことになります。")

    # ★止めはしないが、朝のうちに言う。
    warn_click_cache_cold()


def warn_click_cache_cold() -> bool:
    """クリック候補の学習がまだなら、朝のうちに言う。戻りは「冷えている」か。

    ★止めない。学習が無くても買えるが、**1レース目に約9秒を払う**
      (当たらない候補が per_click のタイムアウトを消化する。2026-10-18 実測)。
      判断から受付までの予算は29秒なので、1レース目だけ締切に間に合わない
      ことが起こりうる。100円の live-test で温めておけば避けられる。
    """
    try:
        from hro_buyer.ipat import CLICK_CACHE_DEFAULT, load_click_cache
        if load_click_cache(CLICK_CACHE_DEFAULT):
            return False
    except Exception as e:  # noqa: BLE001 - 助言のための処理。開催日を止めない
        log.debug("クリック候補の学習を確認できません: %s", e)
        return False
    log.warning(
        "クリック候補の学習がまだありません(%s)。1レース目に約9秒を余計に使います。"
        "開催前に `hro-buyer ipat live-test --confirm-live --amount 100 …` を"
        "1回通しておくと避けられます", CLICK_CACHE_DEFAULT)
    return True


def build_day_executor(cfg: DayConfig):
    """開催日を通して使う executor を作る(live のみ。paper/dry_run は None=レース毎に自動構築)。

    live は 1 日 1 つの executor を共有する: IPAT セッション(ログイン)を維持し、1日上限・冪等を
    レース跨ぎで数える。起動時に DB の当日成立分(submitted/unknown)を preload するので、
    途中で落ちて再起動しても同じ買い目を二度買わない。
    """
    if cfg.mode != MODE_LIVE:
        return None
    check_recipe_verified(cfg)
    from hro_buyer.__main__ import build_live_executor
    pg = PostgresConfig.from_env()
    return build_live_executor(
        _buyer_config(cfg),
        deadline_provider=PostgresDeadlineProvider(pg, lead_seconds=cfg.deadline_lead_seconds),
        sale_provider=PostgresSaleProvider(pg),
        recipe_path=cfg.ipat_recipe, headless=cfg.ipat_headless,
        screenshot_dir=cfg.ipat_screenshot_dir, manual_confirm=cfg.manual_confirm,
        preload_budget_key=cfg.date, combine_race=cfg.ipat_combine_race,
    )


def execute_orders(cfg: DayConfig, orders: list, executor=None):
    """発注候補を実行(締切/発売可否/実行直前ガード → paper は記録のみ / live は IPAT 投票)し、
    結果を JSONL(決済用) と bet_results(admin表示用) の両方へ記録。"""
    if cfg.mode == MODE_LIVE and executor is None:
        raise ValueError("live には build_day_executor で作った executor が必要です")
    pg = PostgresConfig.from_env()
    db_sink = PostgresResultSink(pg, budget_key=cfg.date)
    try:
        svc = BuyerService(
            InMemoryOrderSource(orders),
            config=_buyer_config(cfg),
            executor=executor,
            result_sink=_MultiResultSink([JsonlResultSink(cfg.results_path), db_sink]),
            deadline_provider=PostgresDeadlineProvider(pg, lead_seconds=cfg.deadline_lead_seconds),
            sale_provider=PostgresSaleProvider(pg),
        )
        return svc.run()
    finally:
        db_sink.close()


paper_buy = execute_orders   # 後方互換(旧名)


def _persist_predictions(cfg: DayConfig, race: tuple[str, ...], win_b, abilities: dict) -> None:
    """全馬の p_win/p_place を prediction_log へ記録(MLOps監視の土台)。ベストエフォート
    (失敗しても発注は止めない)。source は cfg.source(live/replay/confirmed)を採用。"""
    if not abilities or not abilities.get("runners"):
        return
    try:
        import psycopg
        from hro_backtest.predlog import build_pred_rows, upsert_predictions, model_version_of
        rows = build_pred_rows(race, abilities, model_version_of(win_b.meta),
                               cfg.source, datetime.now(JST))
        pg = PostgresConfig.from_env()
        with psycopg.connect(pg.conninfo) as conn:
            upsert_predictions(conn, rows, commit=True)
    except Exception as e:  # 監視ログの失敗は運用を止めない
        log.warning("%s: prediction_log 記録に失敗(監視のみ影響): %s", "".join(race), e)


# --------------------------------------------------------------------------- #
# 購入指示・判断の控え(結果整合)。DB への記録を購入の後に回すための安全網。
# --------------------------------------------------------------------------- #

def _pending_dir(cfg: DayConfig) -> str:
    base = os.path.dirname(os.path.abspath(cfg.results_path))
    return os.path.join(base, "pending_records")


def _write_pending(cfg: DayConfig, race_id: str, orders: list, logs: list,
                   decided_at: datetime) -> str | None:
    """判断の瞬間に手元へ控えを書く(fsync まで)。書けなければ None。

    ★数ms。DB 往復(Windows→VM)を締切前の窓から外すための代わり。
    """
    import pickle
    try:
        d = _pending_dir(cfg)
        os.makedirs(d, exist_ok=True)
        path = os.path.join(d, f"{cfg.date}_{race_id}.pkl")
        tmp = path + ".tmp"
        with open(tmp, "wb") as f:
            pickle.dump({"date": cfg.date, "race_id": race_id, "orders": orders,
                         "logs": logs, "decided_at": decided_at}, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        return path
    except Exception as e:   # noqa: BLE001 - 控えが書けないなら従来どおり先に DB へ
        log.warning("%s: 判断の控えを書けません(先に DB へ記録してから買います): %s: %s",
                    race_id, type(e).__name__, e)
        return None


def _flush_pending(cfg: DayConfig, path: str, orders: list, logs: list,
                   decided_at: datetime) -> bool:
    """控えの内容を DB に入れ、入ったら控えを消す。失敗しても例外にしない(控えが残る)。"""
    try:
        _persist_orders(cfg, orders, logs, decided_at=decided_at)
    except Exception as e:   # noqa: BLE001 - 控えが残るので次の起動で入れ直す
        log.error("★購入指示の記録に失敗(控え %s が残っています。次の run-day 起動時に"
                  "入れ直します): %s: %s", path, type(e).__name__, e)
        return False
    try:
        os.remove(path)
    except OSError:
        pass
    return True


def _replay_pending(cfg: DayConfig) -> int:
    """前回落ちたときに残った控えを DB へ入れ直す(run_day の最初)。

    ★先にそのレースの bet_orders / bet_decision_logs を消してから入れる
      (記録の途中で落ちていたら二重になるため)。bet_results には触らない
      (購入の結果は購入の時点で記録済み)。
    """
    import glob
    import pickle

    import psycopg
    n = 0
    for path in sorted(glob.glob(os.path.join(_pending_dir(cfg), "*.pkl"))):
        try:
            with open(path, "rb") as f:
                rec = pickle.load(f)
            with psycopg.connect(PostgresConfig.from_env().conninfo) as conn:
                conn.execute("DELETE FROM bet_orders WHERE race_id=%s AND budget_key=%s",
                             (rec["race_id"], rec["date"]))
                conn.execute("DELETE FROM bet_decision_logs WHERE race_id=%s AND budget_key=%s",
                             (rec["race_id"], rec["date"]))
                conn.commit()
            day_cfg = replace(cfg, date=rec["date"])
            if _flush_pending(day_cfg, path, rec["orders"], rec["logs"], rec["decided_at"]):
                n += 1
                log.warning("前回の控えを記録しました: %s %s(判断 %s)",
                            rec["date"], rec["race_id"], rec["decided_at"])
        except Exception as e:   # noqa: BLE001 - 入れ直せなくても開催日は止めない
            log.error("★控え %s を記録できません: %s: %s", path, type(e).__name__, e)
    return n


def prepare_race(cfg: DayConfig, race_id: str) -> bool:
    """判断の前(preselect と同じ時刻)に済ませられる DB 仕事。成功したら True。

    ★古い記録の退避は判断に依らない。締切前の窓から外す。
    """
    try:
        _clear_race(cfg, race_id)
        return True
    except Exception as e:   # noqa: BLE001 - 失敗したら process_race が自分でやる
        log.warning("%s: 事前の記録整理に失敗(判断の後にやり直します): %s: %s",
                    race_id, type(e).__name__, e)
        return False


def process_race(cfg: DayConfig, win_b, place_b, race: tuple[str, ...], executor=None,
                 *, prepared: bool = False) -> None:
    """1レース: 判断 → (手元の控え) → 購入実行 → 購入指示・判断の記録(DB) → 予測ログ。
    executor は live のとき build_day_executor で作った日次共有 executor(paper は None)。

    ★締切までの持ち時間に乗るのは «判断 → 購入» だけにする(70秒前判断に向けて)。
      - 古い記録の退避(_clear_race)は判断の**前**(prepare_race、preselect と同じ時刻)。
        prepared=False(no_wait / verify)のときだけここで行う。
      - 購入指示と判断の記録(DB)は購入の**後**。結果整合: 判断の瞬間に手元へ控え
        (pickle + fsync、数ms)を書き、DB に入ったら消す。プロセスが落ちても次の
        run_day 起動時に控えから DB へ入れ直す(_replay_pending)。
        decided_at は**判断の時刻**のまま残す(記録した時刻ではない)。
      - 控えが書けないとき(ディスク異常)だけ、従来どおり DB に入れてから買う。
    """
    race_id = "".join(race)
    logs: list = []
    t0 = time.monotonic()
    abilities, orders = decide_orders(cfg, win_b, place_b, race, logs=logs)
    decided_at = datetime.now(JST)
    t_decide = time.monotonic()
    # ★購入指示1件ごとに「どの戦略の版に基づくか」を持たせる。これが税務上の
    #   「この馬券はこの戦略に基づく」の実体になる。
    #   BetOrder は frozen なので replace で入れ替える(代入すると例外で開催日が止まる)。
    if cfg.strategy_version_id is not None:
        orders = [replace(o, strategy_version_id=cfg.strategy_version_id) for o in orders]
    if not prepared:
        _clear_race(cfg, race_id)  # 再実行/古い残骸を除去してから記録(冪等)
    if not orders:
        log.info("%s: 発注なし(live odds未取得 or 条件を満たす候補なし)", race_id)
        # ★買わなかったレースこそ理由を残す。「なぜ今日は3件しか買っていないのか」は
        #   却下の記録が無いと答えられない(2026-10-04 の『全然ダメそう』がその形)。
        try:
            _persist_orders(cfg, [], logs, decided_at=decided_at)
        finally:
            if abilities is not None:
                _persist_predictions(cfg, race, win_b, abilities)
        return
    pending = _write_pending(cfg, race_id, orders, logs, decided_at)
    if pending is None:
        # 控えが無いまま買うと、落ちたときに購入指示が残らない。従来どおり先に DB へ。
        _persist_orders(cfg, orders, logs, decided_at=decided_at)
    # ★判断から発注までの内訳。exec-timing がこの行で「投票開始→馬番入力」を測る。
    log.info("%s: 発注へ(判断 %dms / 記録 %dms)", race_id,
             int((t_decide - t0) * 1000), int((time.monotonic() - t_decide) * 1000))
    try:
        res = execute_orders(cfg, orders, executor)   # 実行 → JSONL + bet_results
    finally:
        # ★購入で例外が出ても記録は残す(買ったかどうかに関わらず「こう判断した」の証拠)。
        if pending is not None:
            _flush_pending(cfg, pending, orders, logs, decided_at)
        # 監視用の全馬予測は締切に関係ない。最後に回す。
        if abilities is not None:
            _persist_predictions(cfg, race, win_b, abilities)
    # ★相対パスのままログに出すと「どこにあるの」になる(2026-10-17 に実際に聞かれた)。
    #   cwd はジョブの起動元によって変わるので、絶対パスで出す。
    log.info("%s: %d件発注 -> %s (intended=%d円) DB+追記=%s",
             race_id, len(orders), res.count_by_status(), res.total_amount,
             os.path.abspath(cfg.results_path))
    _log_skips(race_id, res)
    for r in res.results:
        if r.status == "unknown":
            log.error("%s: ★受付確認不能(unknown) %s/%s %d円 → IPAT 投票履歴で手動照合。再送はしない",
                      race_id, r.bet_type, r.selection_id, r.amount)


def skip_reason(message: str) -> str:
    """見送りの理由だけを取り出す(まとめるためのキー)。

    '[LIVE] skipped: duplicate order (idempotency_key=…)' → 'duplicate order'
    ★鍵や金額が入ったままだと1件ごとに別グループになり、まとめる意味がなくなる。
    """
    m = (message or "").strip()
    for pre in ("[LIVE] skipped:", "[PAPER] skipped:", "[DRY-RUN] skipped:"):
        if m.startswith(pre):
            m = m[len(pre):].strip()
            break
    return m.split(" (")[0].strip() or "(理由なし)"


def _log_skips(race_id: str, res) -> None:
    """見送りの**理由**を出す。

    ★件数だけでは何も分からない。2026-10-17: 「4件発注 -> {'skipped': 4}」としか
      出ず、「指示は出たのに買われない」を調べるのに JSONL を開く必要があった。
      理由は executor が message に入れているので、その場に出すだけでよい。
    """
    skipped = [r for r in getattr(res, "results", []) if r.status == "skipped"]
    if not skipped:
        return
    groups: dict[str, list] = {}
    for r in skipped:
        groups.setdefault(skip_reason(r.message), []).append(r)
    all_skipped = len(skipped) == len(res.results)
    emit = log.warning if all_skipped else log.info
    if all_skipped:
        emit("%s: ★発注指示は出たが**1件も買っていません**(%d件すべて見送り)",
             race_id, len(skipped))
    for reason, rs in sorted(groups.items(), key=lambda kv: -len(kv[1])):
        ex = rs[0]
        emit("%s:   見送り %d件 — %s  (例 %s/%s %d円)",
             race_id, len(rs), reason, ex.bet_type, ex.selection_id, ex.amount)


class TimingError(ValueError):
    """発注時刻と締切の関係が破綻している(1件も通らない設定)。"""


def check_timing(cfg: DayConfig) -> None:
    """発注時刻が締切より後になっていないかを**開始前に**弾く。

    ★これを黙って通すと最悪の壊れ方をする: run-day は T-lead_seconds まで待って発注するが、
    ガード(_GuardedExecutor._deadline_reason)は T-deadline_lead_seconds を過ぎた発注を
    past voting deadline で捨てる。つまり「正常に1日走りきって、1件も買えていない」に
    なる。開催日は取り返しがつかないので、走り出す前に落とす。
    """
    if cfg.source in ("confirmed", "replay"):
        return                                  # 過去日の配管検証。締切は無関係
    if cfg.lead_seconds <= cfg.deadline_lead_seconds:
        raise TimingError(
            f"発注時刻 T-{cfg.lead_seconds}s が締切 T-{cfg.deadline_lead_seconds}s 以降です。"
            f"この設定では全件が past voting deadline で捨てられ、1件も投票できません。"
            f"--lead-seconds を {cfg.deadline_lead_seconds} より大きくしてください"
            f"(例 {cfg.deadline_lead_seconds + 30})。"
        )
    # ★リードは「発走の何秒前か」なので **大きいほど早い時刻**。
    #   発走-120s(スナップ) → 発走-70s(投票開始) → 発走-60s(締切) の順に起きるので、
    #   正しい関係は flow_lead > lead > deadline_lead。
    #   以前ここを >= で書いており、**正しい設定のほうを弾いていた**(2026-09-22 実害)。
    # ★閾値が決定時点に対応していないと、全レースで「閾値未設定のため見送り」になり
    #   **1日走りきって1件も買えない**。走り出す前に落とす(check_timing の存在理由と同じ)。
    if cfg.strategy == "flow" and cfg.flow_thresholds:
        want = (int(cfg.flow_lead_seconds) if cfg.flow_source == "netkeiba"
                else int(round(cfg.flow_lead_seconds / 60.0)) * 60)
        if want not in cfg.flow_thresholds:
            raise TimingError(
                f"決定時点 T-{cfg.flow_lead_seconds}s に対応する閾値がありません"
                f"(--flow-thresholds のキー: {sorted(cfg.flow_thresholds)})。"
                f"このままでは全レースが見送りになり、1日走って1件も買えません。"
                f"キー {want} を追加するか --flow-lead-seconds を合わせてください。"
                + ("" if cfg.flow_source == "netkeiba" else
                   " ※netkeiba 以外は発表時刻が分格子なので60秒に丸めたキーで引きます。"))
    if cfg.strategy == "flow" and cfg.flow_lead_seconds <= cfg.lead_seconds:
        raise TimingError(
            f"判断に使うスナップショット T-{cfg.flow_lead_seconds}s は、発注時刻 "
            f"T-{cfg.lead_seconds}s にはまだ存在しません(スナップの方が後の時刻)。"
            f"--flow-lead-seconds を --lead-seconds より大きくしてください"
            f"(締切 T-{cfg.deadline_lead_seconds}s も跨げないので、"
            f"flow-lead > lead > {cfg.deadline_lead_seconds} が必要)。"
        )


def _resolve_strategy_version(cfg: DayConfig) -> int | None:
    """この開催日に使う戦略の版を確定させる(無ければ起こす)。

    ★**開催日の最初に1回だけ**。レースごとに引くと、同じ日に版が増えかねない。
    ★失敗しても開催日は止めない。版が無くても発注はできるし、記録が1日欠けるより
      その日を落とす方が損が大きい。警告を出して None で進む。
    """
    import psycopg

    from .strategy import canonical_params, describe, resolve_version
    try:
        params = canonical_params(cfg)
    except Exception as e:   # noqa: BLE001 - 設定の形が想定外でも発注は続ける
        log.warning("戦略の版を組めません(記録なしで続行): %s: %s", type(e).__name__, e)
        return None
    try:
        with psycopg.connect(PostgresConfig.from_env().conninfo, autocommit=True) as conn:
            vid = resolve_version(conn, params, date=cfg.date)
    except Exception as e:   # noqa: BLE001 - スキーマ未適用/接続断
        log.warning("戦略の版を記録できません(記録なしで続行): %s: %s",
                    type(e).__name__, e)
        return None
    log.info("戦略の版 #%d: %s", vid, describe(params))
    return vid


class SchemaError(RuntimeError):
    """記録に要るスキーマが足りない(走っても1件も買えない)。"""


# 記録に要る列と表。足りないと **1レース目で初めて分かる** ことになる。
_REQUIRED_SCHEMA = (
    ("bet_orders", "strategy_version_id", "hro-db/schema/29_tax_record.sql"),
)
_REQUIRED_TABLES = (
    ("bet_orders_archive", "hro-db/schema/29_tax_record.sql"),
    ("bet_decision_logs_archive", "hro-db/schema/29_tax_record.sql"),
)


def check_schema(cfg: DayConfig) -> None:
    """記録に要るスキーマが揃っているかを**開催日の最初に**確かめる。

    ★揃っていないと _persist_orders が例外を投げる。process_race は1レースの
      失敗で日全体を止めない作りなので、**全レースでログに traceback を吐き
      ながら1件も買わない**という最悪の壊れ方をする(2026-10-11 に実害)。
      1レースを落とすのと36レース黙って落とすのでは被害が違う。走り出す前に落とす。
    ★不足している表/列と、適用するファイルまで名指しする。列名だけ出しても
      次の手が分からない。
    """
    import psycopg
    missing: list[str] = []
    with psycopg.connect(PostgresConfig.from_env().conninfo) as conn:
        for table, col, src in _REQUIRED_SCHEMA:
            row = conn.execute(
                "SELECT 1 FROM information_schema.columns"
                " WHERE table_name=%s AND column_name=%s", (table, col)).fetchone()
            if not row:
                missing.append(f"{table}.{col} がありません → {src}")
        for table, src in _REQUIRED_TABLES:
            row = conn.execute(
                "SELECT 1 FROM information_schema.tables WHERE table_name=%s",
                (table,)).fetchone()
            if not row:
                missing.append(f"{table} がありません → {src}")
    if missing:
        raise SchemaError(
            "DB のスキーマが足りません。このまま走ると**1件も買えません**:\n  "
            + "\n  ".join(missing)
            + "\n適用: for f in hro-db/schema/*.sql; do "
              'psql "$CONN" -v ON_ERROR_STOP=1 -f "$f"; done')


def run_day(cfg: DayConfig, *, no_wait: bool = False) -> int:
    """開催日を通す。no_wait=True なら待機せず全レースを即処理(当日途中起動/検証用)。"""
    check_timing(cfg)
    # ★記録に要るスキーマを**先に**確かめる。足りないと全レースで例外を吐きながら
    #   1件も買わない(process_race は1レースの失敗で日を止めない作りのため)。
    check_schema(cfg)
    # ★前回落ちて DB に入らなかった購入指示・判断の控えがあれば、先に入れ直す。
    _replay_pending(cfg)
    # ★この日の購入指示が依拠する戦略の版。稼働した設定そのものから起こす
    #   (手で書いた宣言は後から書いたのではと疑われる余地が残る)。
    cfg.strategy_version_id = _resolve_strategy_version(cfg)
    win_b = place_b = None
    if cfg.strategy != "flow":        # flow はモデルを使わない
        from hro_backtest import harness      # モデル戦略のみ(LightGBM を引き込む)
        win_b, place_b = harness.load_models(cfg.win_model, cfg.place_model)
    db = FeatureDB(load_features_config())
    try:
        races = day_races(db, cfg.date)
    finally:
        db.close()
    if not races:
        log.warning("%s: 対象レースなし。nl_ra に当日 JRA レースが無い"
                    "(synchronizer の当日同期を確認)", cfg.date)
        return 0
    if cfg.strategy == "flow":
        # ★サマリは**実際に使う値**を出す。以前は券種が "place" 固定、金額が
        #   flat_amount 固定、閾値が flow_threshold 固定だった。券種ごとの金額と
        #   リード別閾値を入れた後も直しておらず、「閾値+0.2802」と出ているのに
        #   実際は +0.0345 で動く、という読み違えを招いた(2026-10-12)。
        plan = " + ".join(f"{bt} ¥{amt:,}" for bt, amt in bet_plan(cfg))
        thr = (" ".join(f"T-{k}s:{v:+.4f}" for k, v in sorted(cfg.flow_thresholds.items()))
               if cfg.flow_thresholds else f"{cfg.flow_threshold:+.4f}")
        log.info("%s: %d レース | %s | 閾値 %s | 決定T-%ds 起点T-%dm src=%s | mode=%s",
                 cfg.date, len(races), plan, thr,
                 cfg.flow_lead_seconds, cfg.flow_minutes, cfg.flow_source, cfg.mode)
    else:
        log.info("%s: %d レース | flat¥%d place | min_er>=%.2f min_prob>=%.2f | T-%ds | mode=%s",
                 cfg.date, len(races), cfg.flat_amount, cfg.min_er, cfg.min_prob,
                 cfg.lead_seconds, cfg.mode)

    # confirmed/replay は過去日の配管検証用: 締切/鮮度は無関係なので全レースを即処理する。
    verify = cfg.source in ("confirmed", "replay")
    if verify:
        log.info("%s: 検証モード(source=%s) 締切を無視して全レース即処理", cfg.date, cfg.source)

    executor = build_day_executor(cfg)   # live のみ(IPAT ログイン + 当日成立分 preload)
    if executor is not None:
        log.warning("%s: ★★ LIVE(実弾) mode: 1件上限%d円 / 1日上限%d円 / 手動確認=%s / recipe=%s",
                    cfg.date, cfg.max_amount_per_order, cfg.max_amount_per_day,
                    cfg.manual_confirm, cfg.ipat_recipe or "(既定=未検証)")
    processed = 0
    try:
        processed = _run_races(cfg, races, win_b, place_b, executor, verify=verify, no_wait=no_wait)
    finally:
        if executor is not None:
            try:
                executor.client.logout()
            except Exception as e:  # ログアウト失敗は集計を妨げない
                log.warning("IPAT logout failed: %s", e)
    log.info("%s: 完了 (%d/%d レース処理)", cfg.date, processed, len(races))
    return processed


def _refresh_hasso(cfg: DayConfig, race: tuple[str, ...], fallback: str) -> str:
    """そのレースの発走時刻を**直前に読み直す**。

    ★起動時の一覧をそのまま使うと、途中の**発走時刻変更**に追随できない
      (2026-10-03 に実害)。変更(TC)は受信していないので、唯一の経路は
      RACE 再同期後の nl_ra。読み直さないと、遅延したレースでは古い時刻で起きて
      窓がずれ、繰り上がったレースでは締切後に投票しに行く。
    ★読めなければ起動時の値を使う(ここで落とすと以降のレースも止まる)。
    """
    db = FeatureDB(load_features_config())
    try:
        for r, h in day_races(db, cfg.date):
            if r == race:
                return h
    except Exception as e:  # noqa: BLE001 - 1レースのために1日を止めない
        log.warning("%s: 発走時刻の読み直しに失敗(起動時の値を使う): %s",
                    "".join(race), e)
    finally:
        db.close()
    return fallback


# 開催中に投票履歴を取り込む最短間隔(秒)と、次の締切に要る余裕(秒)
_VH_INTERVAL_SEC = 900.0
_VH_NEED_SLACK_SEC = 240.0
_vh_last: list[float] = []


def refresh_vote_history(cfg: DayConfig, executor, slack_sec: float) -> bool:
    """レース間の空き時間に IPAT の投票履歴を取り込む(当日のリターンを見るため)。

    ★**なぜここでやるか**: IPAT は同時セッションを嫌う。別ジョブでログインしに
      行くと投票側のセッションを奪いかねない。セッションを既に握っているのは
      この executor なので、握っている側が片手間に取る(run_odds の中で RACE を
      取り直すのと同じ理屈)。
    ★払戻は IPAT の受付明細にその日のうちに載る。bet_settlements は払戻データ
      (nl_hr)待ちで**開催の3〜5日後**にしか埋まらないので、開催中のリターンは
      これでしか分からない。
    ★締切前には絶対にやらない。画面を投票履歴へ移すので、戻る前に締切が来たら
      そのレースを落とす。余裕(次の締切まで)が足りなければ黙って見送る。
    ★失敗しても開催日は止めない。表示のための処理であって、購入ではない。
    """
    if executor is None or cfg.mode != MODE_LIVE:
        return False
    if slack_sec < _VH_NEED_SLACK_SEC:
        return False
    now = time.monotonic()
    if _vh_last and now - _vh_last[0] < _VH_INTERVAL_SEC:
        return False
    client = getattr(executor, "client", None)
    if client is None:
        return False
    _vh_last[:] = [now]
    try:
        from hro_buyer.__main__ import _cmd_ipat_detail_all
        if not client.open_vote_history():
            log.info("投票履歴を開けませんでした(当日のリターンの取り込みは見送り)")
            return False
        rows = client.vote_history_rows()
        _cmd_ipat_detail_all(client, [r["receipt"] for r in rows], save=cfg.date)
        log.info("投票履歴を取り込みました(受付 %d 件)", len(rows))
        return True
    except Exception as e:   # noqa: BLE001 - 表示のための処理。購入を止めない
        log.warning("投票履歴の取り込みに失敗(購入には影響しません): %s: %s",
                    type(e).__name__, e)
        return False
    finally:
        # ★必ず投票画面へ戻す。履歴を開いたまま次のレースへ行くと投票できない。
        back = getattr(client, "goto_bet_basic", None)
        if not callable(back):
            log.error("★goto_bet_basic がありません。画面を戻せません"
                      "(IPAT クライアントの実装を確認)")
        else:
            try:
                back()
            except Exception as e:   # noqa: BLE001
                log.warning("投票画面へ戻せませんでした(次の preselect でやり直します): "
                            "%s: %s", type(e).__name__, e)
        # ★preselect は (レース, 式別) でキャッシュされ、同じキーなら**画面を動かさない**。
        #   履歴へ寄り道した以上、画面はもう投票画面ではないので、キャッシュを捨てて
        #   次の preselect が必ずやり直すようにする。戻せたかどうかに関わらず捨てる
        #   (「たまたま次のレースだからキーが違う」に依存しない)。
        try:
            if hasattr(client, "_preselected_for"):
                client._preselected_for = None
        except Exception:   # noqa: BLE001
            pass


def _run_races(cfg: DayConfig, races, win_b, place_b, executor, *, verify: bool, no_wait: bool) -> int:
    processed = 0
    for race, hasso in races:
        race_id = "".join(race)
        prepared = False
        if not (verify or no_wait):
            fresh = _refresh_hasso(cfg, race, hasso)
            if fresh != hasso:
                log.warning("%s: 発走時刻が %s → %s に変わっています(読み直しました)",
                            race_id, hasso, fresh)
                hasso = fresh
        if not verify:
            deadline = deadline_from(race_id, hasso, cfg.lead_seconds)  # JST tz-aware
            if deadline is None:
                log.info("%s: 締切不明(hasso_time=%r) skip", race_id, hasso)
                continue
            # ★猶予は**硬い締切を追い越してはいけない**。
            #   ループは post-lead_seconds に grace を足して通すが、executor は
            #   post-deadline_lead_seconds を過ぎた発注を past voting deadline で
            #   必ず捨てる。この窓(既定で lead89/grace180/deadline60 なら151秒)では、
            #   flow 計算も購入指示の記録も IPAT 操作も全部やった末に**必ず0件**になる。
            #   2026-10-17: 16:30:43 起動で東京12R(締切16:29)が通過し、
            #   4件の購入指示を残して全件 skipped。
            hard = deadline_from(race_id, hasso, cfg.deadline_lead_seconds)
            now_jst = datetime.now(JST)
            if hard is not None and now_jst > hard:
                log.info("%s: 投票締切 %s を過ぎています skip(%.0fs 超過)",
                         race_id, hard.strftime("%H:%M:%S"),
                         (now_jst - hard).total_seconds())
                continue
            wait = (deadline - now_jst).total_seconds()
            if wait < -cfg.grace_seconds:
                log.info("%s: 締切を %.0fs 超過 skip", race_id, -wait)
                continue
            # ★レース間の空きで投票履歴を取り込む(当日のリターンを見るため)。
            #   締切に余裕があるときだけ。無ければ黙って見送る。
            if wait > _VH_NEED_SLACK_SEC and not no_wait:
                refresh_vote_history(cfg, executor, wait)
                wait = (deadline - datetime.now(JST)).total_seconds()
            if wait > 0 and not no_wait:
                # ★判断の前に、画面を「そのレースの式別」まで進めておく(preselect)。
                #   配信遅れで判断は締切ぎりぎりになるので、締切直前に残す作業を
                #   馬番と金額だけにしておかないと投票が間に合わない。
                pre = getattr(executor, "preselect", None)
                if callable(pre):
                    lead = min(cfg.preselect_lead_seconds, max(0, wait - 5))
                    if wait > lead:
                        time.sleep(wait - lead)
                    shikibetsu = first_shikibetsu(cfg)
                    log.info("%s: 画面を先に進めます(T-%ds, 式別=%s)",
                             race_id, cfg.lead_seconds + lead, shikibetsu)
                    pre(race_id, shikibetsu)
                    prepared = prepare_race(cfg, race_id)
                    wait = (deadline - datetime.now(JST)).total_seconds()
                log.info("%s: 発走%s の T-%ds(%s)まで %.0fs 待機",
                         race_id, hasso, cfg.lead_seconds,
                         deadline.strftime("%H:%M:%S"), wait)
                if wait > 0:
                    time.sleep(wait)
        try:
            process_race(cfg, win_b, place_b, race, executor, prepared=prepared)
            processed += 1
        except Exception:  # 1レースの失敗で開催日全体を止めない
            log.exception("%s: 処理失敗(継続)", race_id)
    return processed


def list_day(cfg: DayConfig) -> None:
    """当日レースと締切(T-lead)を表示するだけ(発注しない)。段取り確認用。"""
    db = FeatureDB(load_features_config())
    try:
        races = day_races(db, cfg.date)
    finally:
        db.close()
    # ★締切と投票開始は別物。以前はどちらも lead_seconds で表示していて、
    #   「締切(T-30s)」のように実際より遅い締切を刷っていた。混同すると事故る。
    print(f"=== {cfg.date} JRA races: {len(races)} "
          f"(締切=T-{cfg.deadline_lead_seconds}s / 投票開始=T-{cfg.lead_seconds}s) ===")
    now = datetime.now(JST)
    for race, hasso in races:
        race_id = "".join(race)
        dl = deadline_from(race_id, hasso, cfg.deadline_lead_seconds)
        act = deadline_from(race_id, hasso, cfg.lead_seconds)
        if dl is None or act is None:
            print(f"  {race_id}  hasso={hasso!r:>8}  締切不明")
            continue
        delta = (act - now).total_seconds()
        when = "済" if delta < 0 else f"{delta/60:.0f}分後"
        print(f"  {race_id}  発走{hasso}  投票開始={act.strftime('%H:%M:%S')}"
              f"  締切={dl.strftime('%H:%M:%S')}  {when}")
