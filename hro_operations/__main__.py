"""hro-ops CLI: 開催日ランナー。

    # 当日(JST)の全レースを T-30s に flat¥100 place で paper 発注(常駐)
    hro-ops run-day --win-model models/win_prod.joblib --place-model models/place_prod.joblib

    # 段取り確認(発注しない): 当日レースと締切を一覧
    hro-ops list --win-model m --place-model m

    # 1レースを今すぐ判断→paper(liveスモークテスト。待機しない)
    hro-ops once --win-model m --place-model m --race 2026 0719 05 03 04 11

    # 当日途中から: 待機せず残りレースを即処理(締切超過は自動skip)
    hro-ops run-day ... --no-wait

学習時と同じ特徴スキーマで実行すること(例: no-SED 279 は環境変数 HRO_ABLATE_SED=1 を付ける)。
決済は hro-buyer settle を使う: `hro-buyer settle --results results_YYYYMMDD.jsonl`
(DB から: `hro-buyer settle --from-db --budget-key YYYYMMDD --write`)

    # live(実弾)。レシピを ipat dry-vote で検証(verified=true)してから。最初は --manual-confirm 推奨
    hro-ops run-day --strategy flow --flow-threshold <v> --mode live --confirm-live \
        --ipat-recipe ~/ipat_recipe.json --max-amount-per-order 1000 --max-amount-per-day 20000 \
        --manual-confirm --ipat-screenshot-dir ~/ipat_shots
"""

from __future__ import annotations

import argparse
import logging
from datetime import datetime, timedelta, timezone

# hro_buyer / race_day(=購入・最適化スタック)はトップレベルで import しない。
# こうしないと `hro-ops agent`(Windowsのsync/odds用)が buyer 未導入環境で
# ModuleNotFoundError になる。必要なコマンド内で遅延 import する。
# 下記は hro_buyer.models / hro_buyer.postgres と値を一致させること。
MODE_DRY_RUN = "dry_run"
MODE_PAPER = "paper"
MODE_LIVE = "live"
JST = timezone(timedelta(hours=9))


def _load_env() -> None:
    try:
        from dotenv import load_dotenv
    except ModuleNotFoundError:
        return
    load_dotenv()


def _today() -> str:
    return datetime.now(JST).strftime("%Y%m%d")


def _add_common(p: argparse.ArgumentParser) -> None:
    p.add_argument("--win-model", default="", help="単勝モデル(target=y_win)。--strategy flow では不要")
    p.add_argument("--place-model", default="", help="複勝モデル(target=y_fukusyo)。--strategy flow では不要")
    p.add_argument("--date", default=None, help="YYYYMMDD(省略時は当日JST)")
    p.add_argument("--min-er", type=float, default=1.3, help="期待値下限(既定1.3)")
    p.add_argument("--min-prob", type=float, default=0.15, help="確率下限(既定0.15)")
    p.add_argument("--flat-amount", type=int, default=100, help="1点固定額(円, 既定100)")
    p.add_argument("--bet-types", default="place", help="対象券種(カンマ区切り, 既定 place)")
    p.add_argument("--lead-seconds", type=int, default=30, help="発走−これ秒に発注(既定30=T-30s)")
    p.add_argument("--max-odds-age", type=float, default=60.0, help="live鮮度上限(秒, 既定60)")
    p.add_argument("--deadline-lead-seconds", type=int, default=60,
                   help="発売締切=発走時刻−これ秒(実測: 発走の1分前が締切)。"
                        "0 にすると締切後に投票しようとするので下げないこと")
    p.add_argument("--grace-seconds", type=int, default=180,
                   help="締切をこれ秒超過なら見送り(既定180)")
    p.add_argument("--results", default=None, help="結果JSONL(既定 results_<date>.jsonl)")
    p.add_argument("--mode", choices=(MODE_PAPER, MODE_DRY_RUN, MODE_LIVE), default=MODE_PAPER,
                   help="paper=記録のみ(既定) / live=IPAT 実投票(--confirm-live と上限が必須)")
    # --- live(IPAT 実投票)。多重ゲート: --confirm-live + 1件/1日上限 + レシピ verified(+任意で手動確認) ---
    p.add_argument("--confirm-live", action="store_true", help="live の明示確認(無いと live は起動しない)")
    p.add_argument("--ipat-recipe", default=None,
                   help="IPAT 画面レシピ JSON(hro-buyer ipat show-recipe の雛形を dry-vote で検証したもの)")
    p.add_argument("--ipat-no-headless", action="store_true", help="live: ブラウザを表示して実行")
    p.add_argument("--ipat-combine-race", action="store_true",
                   help="live: 1レースの全券種(単勝+馬単１着ながし)をまとめて1回で送信する"
                        "(hro-buyer ipat dry-vote --race-orders で確認してから使う)")
    p.add_argument("--ipat-screenshot-dir", default=None, help="live: 確認/受付/エラー画面のスクショ保存先")
    p.add_argument("--manual-confirm", action="store_true",
                   help="live: 確認画面ごとに端末で y を求める(半自動。最初はこれを推奨)")
    p.add_argument("--max-amount-per-order", type=int, default=0, help="1件上限(円)。live 必須")
    p.add_argument("--max-amount-per-day", type=int, default=0, help="1日上限(円)。live 必須")
    p.add_argument("--max-amount-per-race", type=int, default=0, help="1レース上限(円)。0=無効")
    p.add_argument("--source", choices=("live", "confirmed", "replay"), default="live",
                   help="live=ts_sokuho(本番) / confirmed=nl_o*(過去レースでの配管検証用)")
    # --- trio運用(er_cal帯選別・較正・分数Kelly) ---
    p.add_argument("--preset", choices=("trio", "trio_wide", "wide"), default=None,
                   help="wide: 2窓OOSで唯一残った条件(wide er>=1.7 & prob>=0.10)・flat推奨【推奨】 / "
                        "trio_wide: wideと同義(trio脚は2窓OOS 0.72/0.52で削除済) / "
                        "trio: 【非推奨・検証用】er[1.7,2.0)帯は2窓OOSで0.72/0.52＝控除率以下")
    p.add_argument("--max-er", type=float, default=None, help="期待値上限(帯選別。例2.0で[min_er,2.0))")
    p.add_argument("--max-odds", type=float, default=None,
                   help="オッズ上限(既定: place=50 / preset trio=2000)。trioは配当が高いので50だと全弾き")
    p.add_argument("--calib", default=None, help="trio較正JSON(fit-trio-calib出力)。EV前に適用")
    p.add_argument("--simultaneous", action="store_true", help="レース内joint Kelly(trio推奨)")
    p.add_argument("--bankroll", type=int, default=0, help=">0で分数Kelly(0=flat)")
    p.add_argument("--kelly-fraction", type=float, default=0.25, help="フラクショナルケリー係数(既定1/4)")
    p.add_argument("--daily-budget", type=int, default=20_000, help="1日購入上限(Kelly時)")
    p.add_argument("--race-max", type=int, default=10_000, help="1レース購入上限(Kelly時)")
    p.add_argument("--ticket-max", type=int, default=5_000, help="1点最大額(Kelly時)")
    p.add_argument("--max-tickets", type=int, default=3, help="1レース最大点数(Kelly時)")
    p.add_argument("--strategy", choices=("model", "flow"), default="model",
                   help="flow: モデルを使わず締切直前の単勝プール資金移動で複勝を選ぶ"
                        "(検証 ROI 1.174 P(ROI<=1)=0.001 8/8ヶ月, docs/2026-09_flow_signal.md)")
    p.add_argument("--flow-threshold", type=float, default=0.0,
                   help="flow スコアの絶対閾値(fit 期間の分位から決めた値)")
    # ★choices は使わない。カンマ区切りで複数指定できる(例 "tan:1000,umatan:100")。
    p.add_argument("--flow-bet-type", default="fuku",
                   help="買う券種。fuku=複勝 / tan=単勝 / umatan=馬単(軸1着固定)。"
                        "カンマ区切りで複数、`券種:金額` で1点の金額を個別指定できる"
                        "(例 'tan:1000,umatan:100')。金額を書かなければ --flat-amount。"
                        "★並び順がそのまま購入順。期待利益の大きい方を先に書くこと")
    p.add_argument("--flow-min-ninki", type=int, default=0,
                   help="決定時点の単勝人気の下限(オッズ順から導出)")
    p.add_argument("--flow-max-ninki", type=int, default=0)
    p.add_argument("--flow-min-tan-odds", type=float, default=0.0,
                   help="決定時点の単勝オッズ下限。★2窓OOSで 20 が最良"
                        "(窓2 1.9069 P=0.000 / 全帯 1.5772)。外れる7-20倍は"
                        "窓1 1.31・窓2 0.90 で当てにならない帯")
    p.add_argument("--flow-max-tan-odds", type=float, default=0.0,
                   help="同 上限(0=無制限)")
    p.add_argument("--flow-max-per-race", type=int, default=0,
                   help="1レースで買う上限(0=無制限)。★順次処理では2件目以降が"
                        "締切を超えて捨てられる。スコア上位から残す")
    p.add_argument("--flow-partners", type=int, default=3,
                   help="組み合わせ券(馬単)の相手に使う人気上位の頭数。2窓OOSで3頭が最良")
    p.add_argument("--flow-min-horses", type=int, default=0,
                   help="出走頭数の下限。★複勝は8頭以上で3着まで/5〜7頭は2着まで/"
                        "4頭以下は発売なし。複勝を買うなら 8 を指定する")
    p.add_argument("--flow-thresholds", default=None,
                   help='リード別の閾値 JSON 例 \'{"120":0.1631,"180":0.08}\'。'
                        "配信遅れで決定時点がレースごとに変わるため、実際に使った"
                        "スナップのリードに対応する閾値で判定する(未設定のリードは見送り)")
    p.add_argument("--flow-lead-seconds", type=int, default=60,
                   help="決定時点=発走−これ秒(既定60。0B41 のスナップショット格子に合わせる)")
    p.add_argument("--flow-minutes", type=int, default=6, help="フロー起点=発走−これ分")
    p.add_argument("--flow-source", choices=("ts", "sokuho", "netkeiba"), default="ts",
                   help="ts=公式時系列(0B41, 検証に使った経路) / sokuho=自前10秒ポーリング")
    p.add_argument("--ev-lcb-z", type=float, default=0.0,
                   help="EV下側信頼限界のz(0=従来)。MC二項SEでpを保守化し、推定上振れ組の選別を抑える")


def _cfg(args):
    from .race_day import DayConfig
    date = args.date or _today()
    min_er, max_er, min_prob = args.min_er, args.max_er, args.min_prob
    bet_types, simultaneous = args.bet_types, args.simultaneous
    max_odds = args.max_odds
    plans: tuple = ()
    max_tickets = args.max_tickets
    if args.preset == "trio":  # デフォルトのままの項目だけ trio 推奨値に上書き(明示指定は尊重)
        bet_types = "trio"
        if args.min_er == 1.3:   min_er = 1.7
        if args.max_er is None:  max_er = 2.0
        if args.min_prob == 0.15: min_prob = 0.0
        if max_odds is None:     max_odds = 2000.0   # ★trioは高配当。50だと全弾き→2000
        simultaneous = True
    elif args.preset in ("wide", "trio_wide"):
        # 2窓OOS(2025/2026)で唯一 両窓とも ROI>1 だった条件のみ: wide er>=1.7 & prob>=0.10
        #   wide er1.7/p0.10 : 2025 1.192(n425) / 2026 1.054(n258)
        #   wide er2.0/p0.05 : 2025 1.022(n945) / 2026 1.084(n471)
        # ★trio脚(er[1.7,2.0)帯)は 2025 0.722(n20061) / 2026 0.523(n7043) ＝控除率以下だったため削除。
        #   prob フィルタが本体で、er だけでは wide も全滅する(er1.7/p0.00 は 0.698/0.442)。
        bet_types = "wide"
        simultaneous = True
        if max_odds is None:     max_odds = 2000.0
        plans = (
            {"bet_types": ("wide",), "min_er": 1.7, "max_er": None, "min_prob": 0.10, "max_odds": 2000.0},
        )
        if args.max_tickets == 3:  # flatで資格ある組を広めに買う(点数上限を緩める)
            max_tickets = 30
    if max_odds is None:
        max_odds = 50.0
    return DayConfig(
        date=date,
        win_model=args.win_model,
        place_model=args.place_model,
        results_path=args.results or f"results_{date}.jsonl",
        min_er=min_er,
        min_prob=min_prob,
        flat_amount=args.flat_amount,
        max_odds_age=args.max_odds_age,
        lead_seconds=args.lead_seconds,
        grace_seconds=args.grace_seconds,
        deadline_lead_seconds=args.deadline_lead_seconds,
        mode=args.mode,
        bet_types=tuple(x.strip() for x in bet_types.split(",") if x.strip()),
        source=args.source,
        max_odds=max_odds,
        max_er=max_er,
        calib_path=args.calib,
        simultaneous=simultaneous,
        bankroll=args.bankroll,
        kelly_fraction=args.kelly_fraction,
        daily_budget=args.daily_budget,
        race_max_amount=args.race_max,
        ticket_max_amount=args.ticket_max,
        max_tickets_per_race=max_tickets,
        ev_lcb_z=args.ev_lcb_z,
        plans=plans,
        strategy=args.strategy,
        flow_threshold=args.flow_threshold,
        flow_thresholds=_parse_thresholds(args.flow_thresholds),
        flow_bet_type=getattr(args, "flow_bet_type", "fuku"),
        flow_partners=getattr(args, "flow_partners", 3),
        flow_min_ninki=getattr(args, "flow_min_ninki", 0),
        flow_max_ninki=getattr(args, "flow_max_ninki", 0),
        flow_min_tan_odds=getattr(args, "flow_min_tan_odds", 0.0),
        flow_max_tan_odds=getattr(args, "flow_max_tan_odds", 0.0),
        flow_min_horses=getattr(args, "flow_min_horses", 0),
        flow_max_per_race=getattr(args, "flow_max_per_race", 0),
        flow_lead_seconds=args.flow_lead_seconds,
        flow_minutes=args.flow_minutes,
        flow_source=args.flow_source,
        confirm_live=args.confirm_live,
        ipat_recipe=args.ipat_recipe,
        ipat_headless=not args.ipat_no_headless,
        ipat_combine_race=bool(getattr(args, "ipat_combine_race", False)),
        ipat_screenshot_dir=args.ipat_screenshot_dir,
        manual_confirm=args.manual_confirm,
        max_amount_per_order=args.max_amount_per_order,
        max_amount_per_day=args.max_amount_per_day,
        max_amount_per_race=args.max_amount_per_race,
    )


def _parse_thresholds(raw: str | None) -> dict[int, float] | None:
    """--flow-thresholds の JSON を {リード秒: 閾値} に。キーは文字列でも受ける。"""
    if not raw:
        return None
    import json
    try:
        d = json.loads(raw)
    except ValueError as e:
        raise SystemExit(f"--flow-thresholds が JSON ではありません: {e}") from e
    if not isinstance(d, dict) or not d:
        raise SystemExit("--flow-thresholds は {\"リード秒\": 閾値} の形で指定してください")
    return {int(k): float(v) for k, v in d.items()}


def _cmd_run_day(args) -> int:
    from .race_day import run_day
    run_day(_cfg(args), no_wait=args.no_wait)
    return 0


def _cmd_list(args) -> int:
    from .race_day import list_day
    list_day(_cfg(args))
    return 0


def _cmd_once(args) -> int:
    from hro_backtest import harness

    from .race_day import build_day_executor, process_race
    cfg = _cfg(args)
    win_b = place_b = None
    if cfg.strategy != "flow":
        win_b, place_b = harness.load_models(cfg.win_model, cfg.place_model)
    executor = build_day_executor(cfg)
    try:
        process_race(cfg, win_b, place_b, tuple(args.race), executor)
    finally:
        if executor is not None:
            executor.client.logout()
    return 0


def _cmd_flow_debug(args) -> int:
    """なぜ flow の発注が出ないのかを切り分ける(発注はしない)。"""
    from hro_features.config import load_config as load_features_config
    from hro_features.db import FeatureDB

    from .flow_signal import FlowConfig, flow_diagnose

    rid = args.race_id
    if len(rid) != 16 or not rid.isdigit():
        print("--race-id は16桁 YYYYMMDDJJKKNNRR を指定してください"); return 2
    race = (rid[0:4], rid[4:8], rid[8:10], rid[10:12], rid[12:14], rid[14:16])
    cfg = FlowConfig(lead_seconds=args.flow_lead_seconds, flow_minutes=args.flow_minutes,
                     threshold=args.flow_threshold, source=args.flow_source,
                     max_odds=args.max_odds or 0.0)
    db = FeatureDB(load_features_config())
    try:
        d = flow_diagnose(db, race, cfg)
    finally:
        db.close()

    print(f"=== flow 診断 {d['race_id']} (src={cfg.source}) ===")
    post = d["post"]
    if not post:
        print("  ✗ nl_ra にこのレースが無い(当日同期 sync-all を確認)")
        return 1
    print(f"  発走: {post['hasso_time']} ({post['post']})")
    print(f"  決定時点: 発走-{cfg.lead_seconds}秒 / フロー起点: 発走-{cfg.flow_minutes}分")
    snap = d["snapshots"] or {}
    if not snap or not snap.get("rows"):
        print("  ✗ オッズのスナップショットが1本も無い")
        print("    → Windows の fetch-timeseries-odds(0B41)が動いているか、"
              "JVRTOpen エラーで止まっていないかを確認")
        return 1
    print(f"  スナップショット: {snap['snaps']}本 / {snap['horses']}頭 / {snap['rows']}行")
    print(f"    期間: {snap['first_ts']} 〜 {snap['last_ts']}")
    if snap.get("raw_min"):
        print(f"    発表時刻(生): {snap['raw_min']} 〜 {snap['raw_max']}  ※MMDDHHMI の8桁を想定")
    from .flow_signal import snapshot_grid
    db2 = FeatureDB(load_features_config())
    try:
        grid = snapshot_grid(db2, race, cfg)
    finally:
        db2.close()
    if grid:
        leads = ", ".join(f"{int(g['lead_sec'])}s" for g in grid)
        print(f"  発走前スナップの間隔(新しい順): {leads}")
        print("    ※ 決定時点と起点が同じスナップを指すとスコアは 0 になる")

    sc = d["scores"]
    if not sc:
        print("  ✗ スコアを計算できない(決定時点より前、または起点より前のスナップが無い)")
        print("    上の『期間』が決定時点をまたいでいるか確認してください")
        return 1
    print(f"  閾値 {cfg.threshold:+.4f} を超えた馬: {d['n_above']}/{len(sc)}")
    for um, v in sorted(sc.items(), key=lambda kv: -kv[1]["score"]):
        mark = "★" if v["score"] >= cfg.threshold else "  "
        print(f"    {mark} {um}番 score={v['score']:+.4f} 複勝={v['fuku_odds']:.1f} "
              f"単勝={v['tan_odds']:.1f}")
    if d["n_above"] == 0:
        print("  → 発注なしは正常(この条件では買う馬がいない)。"
              "全レースで0なら閾値が高すぎる可能性があります。")
    return 0


_JYO = {"01": "札幌", "02": "函館", "03": "福島", "04": "新潟", "05": "東京",
        "06": "中山", "07": "中京", "08": "京都", "09": "阪神", "10": "小倉"}


def _cmd_flow_coverage(args) -> int:
    """開催日の全レースで、決定時点(T-lead)のオッズが間に合って取れているかを確認する。"""
    from hro_features.config import load_config as load_features_config
    from hro_features.db import FeatureDB

    from .flow_signal import FlowConfig, flow_coverage

    date = args.date or _today()
    cfg = FlowConfig(lead_seconds=args.flow_lead_seconds, flow_minutes=args.flow_minutes)
    db = FeatureDB(load_features_config())
    try:
        rows = flow_coverage(db, date, cfg)
    finally:
        db.close()
    if not rows:
        print(f"{date}: nl_ra に JRA のレースがありません(当日同期を確認)")
        return 1

    print(f"=== {date} 直前オッズ({cfg.lead_seconds}秒前)の取得状況 ===")
    print("  場    R  発走   スナップ  決定時点との差  起点  取得の余裕")
    ok = late = missing = 0
    for r in rows:
        lead = r["late_lead_sec"]
        margin = r["fetch_margin_sec"]
        if lead is None:
            missing += 1
            mark, lead_s, margin_s = "✗", "なし", "-"
        else:
            lead_s = f"{lead:6.0f}秒前"
            if margin is None:
                mark, margin_s = "?", "不明"
            elif margin >= 0:
                ok += 1
                mark, margin_s = "○", f"{margin:6.0f}秒"
            else:
                late += 1
                mark, margin_s = "△", f"{-margin:6.0f}秒遅い"
        print(f"  {mark} {_JYO.get(r['jyo_cd'], r['jyo_cd'])} {int(r['race_num']):2d}R "
              f"{r['hasso_time']}  {r['snaps']:6d}  {lead_s:>12}  "
              f"{'有' if r['has_early'] else '無'}   {margin_s}")
    total = len(rows)
    print(f"\n  間に合った {ok}/{total} / 取得が遅れた {late} / スナップ無し {missing}")
    margins = [r["fetch_margin_sec"] for r in rows if r["fetch_margin_sec"] is not None]
    if margins and (max(margins) - min(margins)) > 3600:
        print("  ★ 取得の余裕がレース間で大きく違います。1回の一括取得で全レース分をまとめて"
              "入れた可能性が高い(＝当日の逐次取得になっていない)。")
        print("     本番は fetch-timeseries-odds --repeat-seconds 60 を開催中ずっと回すこと。")
    if missing:
        print("  ✗ スナップ無し: Windows の fetch-timeseries-odds(0B41)が動いていない可能性")
    if late:
        print("  △ 取得が遅れた: 取り込み自体は出来ているが**決定時点より後**。"
              "検証はできても当日の発注には使えない。取得周期を短くするか判断を早める")
    return 0 if (ok == total) else 1


def _cmd_flow_lead_scan(args) -> int:
    """決定時点を早めても信号が保たれるかを測る(ROI ではなく信号の保存度)。"""
    from hro_features.config import load_config as load_features_config
    from hro_features.db import FeatureDB

    from .flow_signal import FlowConfig, lead_scan
    from .race_day import day_races

    date = args.date or _today()
    leads = [int(x) for x in args.leads.split(",") if x.strip()]
    cfg = FlowConfig(flow_minutes=args.flow_minutes, threshold=args.flow_threshold,
                     source=args.flow_source)
    db = FeatureDB(load_features_config())
    try:
        races = [r for r, _h in day_races(db, date)]
        if not races:
            print(f"{date}: 対象レースがありません")
            return 1
        rows = lead_scan(db, races, leads, cfg,
                         ref_source=args.ref_source, ref_lead=args.ref_lead)
    finally:
        db.close()

    print(f"=== {date} 決定時点を早めたときの信号の保存度 ===")
    print(f"  基準: {args.ref_source} の発走{args.ref_lead}秒前 / 対象: {args.flow_source} / "
          f"起点 発走{args.flow_minutes}分前 / 閾値 {args.flow_threshold:+.4f}")
    print("  発走n秒前  レース  順位相関   傾き   基準の選択  今回の選択  重なり")
    for r in rows:
        rho = f"{r['rho']:.3f}" if r["rho"] is not None else "  -  "
        sl = f"{r['slope']:.3f}" if r["slope"] is not None else "  -  "
        ja = f"{r['jaccard']:.2f}" if r["jaccard"] is not None else " - "
        print(f"   {r['lead']:5d}秒  {r['races']:5d}  {rho:>8}  {sl:>6}  "
              f"{r['n_ref']:9d}  {r['n_cur']:9d}  {ja:>6}")
    print("\n  順位相関が高く重なりが大きいほど、早めても同じ馬を選べる。")
    print("  傾きが 1 から離れると絶対閾値をそのままは使えない(閾値の取り直しが要る)。")
    return 0


def _cmd_flow_usable(args) -> int:
    """締切の直前に判断するとき、実際に手元にある最新オッズが何秒前のものかを測る。"""
    from hro_features.config import load_config as load_features_config
    from hro_features.db import FeatureDB

    from .flow_signal import FlowConfig, usable_snapshot

    date = args.date or _today()
    cfg = FlowConfig(source=args.flow_source)
    db = FeatureDB(load_features_config())
    try:
        rows = usable_snapshot(db, date, cfg, deadline_seconds=args.deadline_seconds,
                               margin_seconds=args.margin_seconds)
    finally:
        db.close()
    if not rows:
        print(f"{date}: 対象レースがありません")
        return 1

    dec = args.deadline_seconds + args.margin_seconds
    print(f"=== {date} 締切{args.margin_seconds}秒前に判断するとき手元にあるオッズ "
          f"({args.flow_source}) ===")
    print(f"  締切=発走{args.deadline_seconds}秒前 / 判断=発走{dec}秒前")
    print("  場    R  発走   手元の最新   検証と同じスナップ(発走"
          f"{args.deadline_seconds}秒前)が届いた余裕")
    ok = 0
    for r in rows:
        lead = r["usable_lead_sec"]
        marg = r["want_margin_sec"]
        lead_s = f"{lead:5.0f}秒前" if lead is not None else "  なし "
        if marg is None:
            marg_s = "届いていない"
        elif marg >= 0:
            ok += 1
            marg_s = f"{marg:5.0f}秒 前に到着 ○"
        else:
            marg_s = f"{-marg:5.0f}秒 遅い ✗"
        print(f"  {_JYO.get(r['jyo_cd'], r['jyo_cd'])} {int(r['race_num']):2d}R "
              f"{r['hasso_time']}  {lead_s}   {marg_s}")
    print(f"\n  検証と同じスナップを判断時刻までに使えた: {ok}/{len(rows)}")
    if ok == len(rows):
        print("  → 検証どおりの設定(発走60秒前のスナップ)で執行できます。")
    elif ok == 0:
        print("  → 締切前には間に合いません。手元の最新(上の列)で信号を作り直す必要があります。")
    print("  ※ observed_at を上書きしない修正(2026-09-20)より**後**に取り込んだ日でのみ有効")
    return 0


def _warn_coverage(d_from: str, d_to: str, races: list, source: str) -> None:
    """要求した期間に対して**実際に取れた期間**を必ず表示する。

    ★2026-10-03 に2回続けて踏んだ罠: 1年を指定したのに ts_sokuho_o1 は速報の
      リアルタイム収集なので直近1か月しか無く、49レース18本の結果を「1年の検証」
      として読みかけた。信号源ごとに持っている期間がまったく違う:
        ts(0B41 公式時系列) … JV-Data の履歴あり
        sokuho(0B30 速報)   … 自分でポーリングを始めてから
        netkeiba            … 2026-09-26 から
      黙って短い期間で返すのが一番危ないので、ここで必ず声を出す。
    """
    days = sorted({f"{r[0]}{r[1]}" for r in races})
    print(f"  取得できた期間: {days[0]}〜{days[-1]} ({len(days)} 開催日 / "
          f"{len(races):,} レース)")
    if days[0] > d_from or days[-1] < d_to:
        print(f"  ⚠ 要求した {d_from}〜{d_to} より**狭い**範囲しかありません。"
              f"信号源 {source} の保有期間を確認してください"
              f"(sokuho と netkeiba は履歴を持ちません)")


def _cmd_flow_threshold(args) -> int:
    """使う設定(信号源・決定時点)と同じ条件で絶対閾値を取り直す。"""
    from datetime import date as _date, timedelta as _td

    from hro_features.config import load_config as load_features_config
    from hro_features.db import FeatureDB

    from .flow_signal import FlowConfig, threshold_from
    from .race_day import day_races

    d0 = _date(int(args.d_from[:4]), int(args.d_from[4:6]), int(args.d_from[6:8]))
    d1 = _date(int(args.d_to[:4]), int(args.d_to[4:6]), int(args.d_to[6:8]))
    leads = ([int(x) for x in args.leads.split(",") if x.strip()]
             if args.leads else [args.flow_lead_seconds])
    db = FeatureDB(load_features_config())
    try:
        races = []
        d = d0
        while d <= d1:
            races += [r for r, _h in day_races(db, d.strftime("%Y%m%d"))]
            d += _td(days=1)
        if not races:
            print(f"{args.d_from}〜{args.d_to}: 対象レースがありません")
            return 1
        _warn_coverage(args.d_from, args.d_to, races, args.flow_source)
        results = []
        for lead in leads:
            cfg = FlowConfig(lead_seconds=lead, flow_minutes=args.flow_minutes,
                             normalize=getattr(args, "normalize", False),
                             source=args.flow_source,
                             # ★券種で「複勝オッズが必須か」が変わる。以前は渡しておらず
                             #   常に複勝扱いで、単勝で買う本番なら使えたレースを、
                             #   閾値の計算からだけ落としていた(2026-11-07 発覚)。
                             bet_type=getattr(args, "bet_type", "fuku"),
                             # ★買う側と同じ母集団で分位を取る。人気帯で絞って買うなら
                             #   閾値も**その部分集合**で取らないと選別率がずれる。
                             min_ninki=getattr(args, "min_ninki", 0),
                             max_ninki=getattr(args, "max_ninki", 0),
                             min_horses=getattr(args, "min_horses", 0),
                             min_tan_odds=getattr(args, "min_tan_odds", 0.0),
                             max_tan_odds=getattr(args, "max_tan_odds", 0.0))
            results.append((lead, threshold_from(db, races, cfg, args.quantile)))
    finally:
        db.close()

    if len(results) > 1:
        import json
        print(f"=== flow_tan リード別の絶対閾値 ({args.d_from}〜{args.d_to}) ===")
        print(f"  条件: {args.flow_source} / 起点 発走{args.flow_minutes}分前 / 分位 {args.quantile}")
        print("  発走n秒前  レース   本数     閾値   閾値以上")
        table = {}
        for lead, r in results:
            if r["threshold"] is None:
                print(f"  {lead:>7}秒  スコアを作れず(スナップショット不足)")
                continue
            table[lead] = round(r["threshold"], 4)
            print(f"  {lead:>7}秒  {r['races']:>5}  {r['n']:>6,}  {r['threshold']:+.4f}  "
                  f"{r['n_above']:>5,} ({r['n_above'] / r['n']:.1%})"
                  + (f"  窓ズレ除外{r['races_skewed_window']}"
                     if r.get("races_skewed_window") else ""))
        print("\n  → run-day / agent にはこの表をそのまま渡す:")
        print(f"     --flow-thresholds '{json.dumps(table)}'")
        print("  ※ 配信遅れで決定時点はレースごとに変わる。単一の閾値だと、"
              "リードが1段ずれただけでほぼ0件になる")
        return 0
    res = results[0][1]

    if res["threshold"] is None:
        print("スコアを1本も作れませんでした(スナップショット不足)")
        return 1
    print(f"=== flow_tan 絶対閾値 ({args.d_from}〜{args.d_to}) ===")
    band = ""
    if getattr(args, "min_tan_odds", 0) or getattr(args, "max_tan_odds", 0):
        band = (f" / 単勝帯 {args.min_tan_odds or 0:g}"
                f"〜{args.max_tan_odds or float('inf'):g}倍")
    if getattr(args, "min_ninki", 0) or getattr(args, "max_ninki", 0):
        band += f" / 人気 {args.min_ninki or 1}〜{args.max_ninki or '∞'}番"
    print(f"  条件: {args.flow_source}{band} / 決定時点 発走{args.flow_lead_seconds}秒前 / "
          f"起点 発走{args.flow_minutes}分前 / 分位 {args.quantile}")
    # ★除外0件でも必ず出す。出さないと「除外後に残った数」なのか「そもそもの母数」なのか
    #   区別できず、閾値が汚染されているのかどうかを読み間違える(2026-09-22 に読み間違えた)。
    print(f"  対象: {res['races']} レース / {res['n']:,} 本"
          f" (実効窓ズレで除外 {res.get('races_skewed_window', 0)} レース)")
    print(f"  閾値: {res['threshold']:+.4f}  (>=閾値 {res['n_above']:,} 本 = "
          f"{res['n_above'] / res['n']:.1%})")
    print(f"\n  → hro-ops run-day --strategy flow --flow-threshold {res['threshold']:.4f} "
          f"--flow-source {args.flow_source} --flow-lead-seconds {args.flow_lead_seconds}")
    print("  ※ 本数が想定(約5%)から大きく外れるなら、対象期間が短すぎる可能性があります")
    return 0


def _month_chunks(d_from: str, d_to: str) -> list[tuple[str, str]]:
    """[from,to] を暦月で切る。レースは月を跨がないので合算しても結果は変わらない。"""
    out = []
    y, m = int(d_from[:4]), int(d_from[4:6])
    while True:
        first = f"{y:04d}{m:02d}01"
        ny, nm = (y + 1, 1) if m == 12 else (y, m + 1)
        last = f"{ny:04d}{nm:02d}01"
        a = max(first, d_from)
        b = min(f"{y:04d}{m:02d}31", d_to)
        if a <= b:
            out.append((a, b))
        if last > d_to:
            break
        y, m = ny, nm
    return out


def _record_evidence(args, *, kind: str, bet_type: str | None, params: dict,
                     result: dict, label_suffix: str = "") -> None:
    """検証の結果を strategy_backtests へ。**実行したその場で**記録する。

    ★後から転記すると、数字が合っている保証が無く、都合のよい結果だけ書いた
      疑いも晴れない。記録に失敗しても検証そのものは止めない(表示は出ている)。
    """
    from .evidence import record
    try:
        with _tax_conn() as conn:
            r = record(conn, label=args.record + label_suffix, kind=kind,
                       bet_type=bet_type,
                       period=(args.d_from, args.d_to), params=params, result=result,
                       note=getattr(args, "record_note", None))
    except Exception as e:   # noqa: BLE001
        print(f"  ⚠ 検証結果を記録できません: {type(e).__name__}: {str(e)[:160]}")
        if "strategy_backtests" in str(e):
            print("    hro-db/schema/34_strategy_backtests.sql が未適用です")
        return
    print(f"  ✓ 検証として記録しました #{r['id']}「{args.record + label_suffix}」"
          f"(回収率 {r['roi']:.4f} / {r['n_bets']:,}件"
          + (f" / P(<=1)={r['p_le_1']:.3f}" if r["p_le_1"] is not None else "") + ")")


def _cmd_flow_backtest(args) -> int:
    """flow_tan(複勝)の期間回収率。払戻は nl_hr の確定複勝で決済する。"""
    from hro_features.config import load_config as load_features_config
    from hro_features.db import FeatureDB

    from .flow_signal import FlowConfig, backtest

    import time

    from .flow_signal import apply_quantile, summarize_bets

    # ★分位で切るときは、いったん全部通してから期間全体で1回切る。
    #   月ごとに切ると月の良し悪しで本数が変わり、期間の成績として読めない。
    q = getattr(args, "quantile", None)
    cfg = FlowConfig(lead_seconds=args.flow_lead_seconds, flow_minutes=args.flow_minutes,
                     source=args.flow_source,
                     threshold=(-float("inf") if q is not None else args.flow_threshold),
                     score=getattr(args, "score", "flow"),
                     min_nsig=getattr(args, "min_nsig", 0),
                     min_tan_odds=getattr(args, "min_tan_odds", 0.0),
                     max_tan_odds=getattr(args, "max_tan_odds", 0.0),
                     min_ninki=getattr(args, "min_ninki", 0),
                     max_ninki=getattr(args, "max_ninki", 0),
                     bet_type=getattr(args, "bet_type", "fuku"),
                     normalize=getattr(args, "normalize", False),
                     min_horses=getattr(args, "min_horses", 0))
    # 月ごとに分割して回す。8ヶ月を1クエリにすると何分かかっているのか分からず、
    # 途中で止めることもできない。合算しても結果は同じ(レースは月を跨がない)。
    months = _month_chunks(args.d_from, args.d_to)
    bets: list = []
    details: list = []          # 月ごとに分割するので明細も引き継ぐ
    races = scored = degen = unsettled = 0
    population = no_votes = 0
    db = FeatureDB(load_features_config())
    t0 = time.monotonic()
    try:
        for i, (a, b) in enumerate(months, 1):
            part = backtest(db, a, b, cfg, max_odds=args.max_odds,
                            amount=args.amount, with_ci=False)
            bets += part["_bets"]
            details += part.get("details") or []
            races += part["races"]; scored += part["races_scored"]
            degen += part["races_degenerate"]
            unsettled += part.get("races_unsettled", 0)
            population += part.get("population", 0)
            no_votes += part.get("horses_no_votes", 0)
            st = sum(x[1] for x in bets)
            roi = (sum(x[2] for x in bets) / st) if st else 0.0
            # ★その月**単体**の回収率も出す。累計だけだと「どの月が沈んでいるか」が
            #   見えず、安定して1を超えているのかを判断できない(累積から逆算させない)。
            pst = sum(x[1] for x in part["_bets"])
            proi = (sum(x[2] for x in part["_bets"]) / pst) if pst else 0.0
            if q is not None:
                # ★分位は期間全体で1回取るので、途中経過は**まだ切っていない**
                #   母集団そのもの。回収率を出すと「0.41 しかない」と読めてしまう
                #   (2026-11-02 に実際そう見えた)。進捗だけ出す。
                print(f"  [{i}/{len(months)}] {a[:6]}  レース{part['races']:>5,}  "
                      f"母集団{part.get('population', 0):>6,}頭  "
                      f"(分位は期間全体で最後に1回)  "
                      f"({time.monotonic() - t0:.0f}s)", flush=True)
            else:
                print(f"  [{i}/{len(months)}] {a[:6]}  レース{part['races']:>5,}  "
                      f"購入{part['bets']:>5,}  当月 {proi:.4f}  累計 {roi:.4f}  "
                      f"({time.monotonic() - t0:.0f}s)", flush=True)
    finally:
        db.close()
    thr_used = args.flow_threshold
    if q is not None:
        details, bets, thr_used = apply_quantile(details, bets, q)
    r = summarize_bets(bets, races=races, races_scored=scored, races_degenerate=degen)
    r["details"] = details
    r["races_unsettled"] = unsettled

    ken = {"fuku": "複勝", "tan": "単勝"}[getattr(args, "bet_type", "fuku")]
    sc = getattr(args, "score", "flow")
    print(f"=== {'flow_tan' if sc == 'flow' else 'flow_t(票数で正規化)'} {ken} "
          f"回収率 ({args.d_from}〜{args.d_to}) ===")
    print(f"  条件: {args.flow_source} / 決定時点 発走{args.flow_lead_seconds}秒前 / "
          f"起点 発走{args.flow_minutes}分前 / 閾値 {thr_used:+.4f}"
          + (f" / 上位 {(1 - q) * 100:.1f}%" if q is not None else "")
          + (f" / 同レース{args.min_nsig}頭以上" if getattr(args, "min_nsig", 0) else "")
          + (f" / 単勝上限 {args.max_odds}" if args.max_odds else ""))
    # ★選別率。別の尺度の閾値を渡すと、ここが桁で違う。
    #   2026-11-01: flow の閾値(+0.1221)を tstat にそのまま渡し、
    #   5%のつもりが29%を買っていた(本数25倍)。数字で見えれば気づける。
    if population:
        print(f"  選別: 帯を通った {population:,} 頭 のうち {len(bets):,} 頭 "
              f"= {len(bets) / population:.2%}"
              + (f"(指定 {(1 - q) * 100:.1f}%)" if q is not None else ""))
        if q is None and population and len(bets) / population > 0.15:
            print("  ★選別率が高すぎます。閾値が**このスコアの尺度**に合っていますか。"
                  "score を変えたら閾値は必ず取り直してください(値の意味が変わります)")
    if no_votes:
        print(f"  ※票数(nl_h1)が無く tstat を出せなかった: {no_votes:,} 頭")
    if q is not None:
        print(f"\n  ★次の窓はこのまま貼ってください(条件を取り違えると比較になりません):")
        print("    poetry run hro-ops flow-backtest --from <次の窓の開始> --to <終了> \\")
        print(f"      --score {sc} --flow-threshold {thr_used:.4f} \\")
        print(f"      --bet-type {getattr(args, 'bet_type', 'fuku')} "
              f"--flow-source {args.flow_source} \\")
        print(f"      --flow-lead-seconds {args.flow_lead_seconds} "
              f"--flow-minutes {args.flow_minutes}"
              + (f" \\\n      --min-ninki {args.min_ninki}" if args.min_ninki else "")
              + (f" --max-ninki {args.max_ninki}" if args.max_ninki else "")
              + (f" --min-horses {args.min_horses}" if args.min_horses else "")
              + (f" --min-nsig {args.min_nsig}" if getattr(args, "min_nsig", 0) else "")
              + (f" --min-tan-odds {args.min_tan_odds}" if args.min_tan_odds else "")
              + (f" --max-tan-odds {args.max_tan_odds}" if args.max_tan_odds else "")
              + (" --normalize" if getattr(args, "normalize", False) else ""))
        print("  ★同じ窓で分位を取って成績を見るのは in-sample です")
    print(f"  レース: {r['races']:,} (スコア可 {r['races_scored']:,} / "
          f"測れず {r['races_degenerate']:,}"
          + (f" / **結果未取込 {r['races_unsettled']:,}**" if r.get("races_unsettled") else "")
          + ")")
    if r.get("races_unsettled"):
        print("  ※結果未取込のレースは集計から除外しています(外れとして数えると回収率が"
              "0に張り付く)。払戻は開催後に配信されるので sync-all / reparse で取り込んでください")
    if not r["bets"]:
        print("  購入 0 件。閾値が高すぎるか、スナップショットが足りません")
        return 1
    print(f"  購入: {r['bets']:,} 件 / 的中 {r['hits']:,} ({r['hit_rate']:.1%})"
          + (f" / 返還 {r['refunds']:,}" if r.get("refunds") else ""))
    print(f"  投資 {r['staked']:,}円 → 払戻 {r['returned']:,}円")
    print(f"  ★回収率: {r['roi']:.4f}")
    ci = r["ci"]
    if ci:
        print(f"    95%CI [{ci['lo']:.3f}, {ci['hi']:.3f}]  "
              f"P(回収率<=1) = {ci['p_le_1']:.3f}")
        print("    ※レース単位のブートストラップ(同一レース内の馬は独立でないため)")
    if args.show_bets:
        det = sorted(r.get("details") or [], key=lambda d: (d["rid"], -d["score"]))
        print(f"\n  --- 購入明細 {len(det)} 点 ---")
        print("  レース            馬番  スコア   実測    単勝   複勝   払戻  結果")
        for d in det:
            lead = f"T-{d['lead']}s" if d.get("lead") is not None else "  -  "
            print(f"  {d['rid']}  {d['umaban']:>3}  {d['score']:+.4f}  {lead:>7}  "
                  f"{d['tan']:>6.1f} {d['fuku']:>6.1f} {d['payout']:>6,}  {d['note']}")
        print("  ※実測=判断に使ったスナップが発走の何秒前か。配信遅れで当日これが"
              "手元にあったとは限らない(締切前の到着は flow-usable で確認する)")
    _kind = "単勝" if getattr(args, "bet_type", "fuku") == "tan" else "複勝"
    print(f"  ※払戻は確定{_kind}(パリミュチュエル)。判断時のオッズでは払われない")
    if getattr(args, "record", None):
        _record_evidence(args, kind="flow-backtest",
                         bet_type=getattr(args, "bet_type", "fuku"),
                         params={
                             "source": args.flow_source,
                             "lead_seconds": args.flow_lead_seconds,
                             "flow_minutes": args.flow_minutes,
                             "threshold": args.flow_threshold,
                             "max_odds": args.max_odds,
                             "min_ninki": getattr(args, "min_ninki", 0),
                             "max_ninki": getattr(args, "max_ninki", 0),
                             "min_tan_odds": getattr(args, "min_tan_odds", 0.0),
                             "max_tan_odds": getattr(args, "max_tan_odds", 0.0),
                             "min_horses": getattr(args, "min_horses", 0),
                             "normalize": getattr(args, "normalize", False),
                             "amount": args.amount,
                         }, result=r)
    return 0



from .money_signal import POOLS as _MONEY_POOLS  # noqa: E402


def _money_cfg(args):
    from .money_signal import MoneyConfig

    return MoneyConfig(lead_seconds=args.lead_seconds, flow_minutes=args.flow_minutes,
                       pool=args.pool, threshold=getattr(args, "threshold", 0.0),
                       min_pool_growth=args.min_pool_growth, weight=args.weight)













def _cmd_flow_picks(args) -> int:
    """その日の設定で**何を買っていたか**を一覧する(払戻は要らない)。

    ★開催当日〜数日は払戻(nl_hr)が来ないので回収率は出せない。しかし「どの馬を
      どのオッズで何点買っていたか」は分かる。設定を変えたときの影響(本数・オッズ帯)を
      開催直後に確かめるための道具。
    ★発注と**同じ関数(flow_orders)**を通す。別実装にすると乖離して意味が無くなる。
    """
    from hro_features.config import load_config as load_features_config
    from hro_features.db import FeatureDB

    from .flow_signal import FlowConfig, flow_orders
    from .race_day import day_races

    cfg = FlowConfig(lead_seconds=args.flow_lead_seconds, flow_minutes=args.flow_minutes,
                     threshold=args.flow_threshold, source=args.flow_source,
                     thresholds=_parse_thresholds(args.flow_thresholds),
                     bet_type=args.bet_type,
                     min_ninki=args.min_ninki, max_ninki=args.max_ninki)
    db = FeatureDB(load_features_config())
    try:
        races = [r for r, _h in day_races(db, args.date)]
        rows = []
        for race in races:
            for o in flow_orders(db, race, cfg, args.amount, "picks"):
                rows.append(o)
    finally:
        db.close()

    ken = {"fuku": "複勝", "tan": "単勝"}[args.bet_type]
    band = (f" / 人気 {args.min_ninki or 1}〜{args.max_ninki or '∞'}番"
            if (args.min_ninki or args.max_ninki) else "")
    print(f"=== {args.date} の買い目 ({ken}{band}) ===")
    print(f"  {args.flow_source} / T-{args.flow_lead_seconds}s / 起点{args.flow_minutes}分 "
          f"/ 対象 {len(races)} レース")
    if not rows:
        print("  該当なし(閾値が高い / スナップ不足 / 帯に入る馬がいない)")
        return 0

    import re
    print(f"\n  {'レース':<17} {'馬番':>3} {'スコア':>9} {'単勝':>7} {'人気':>4} {'T-秒':>5}")
    tans = []
    for o in rows:
        m = re.search(r"tan=([\d.]+).*?ninki=(\d+).*?@T-(\d+)s", o.reason) or \
            re.search(r"@T-(\d+)s.*?tan=([\d.]+).*?ninki=(\d+)", o.reason)
        tan = float(re.search(r"tan=([\d.]+)", o.reason).group(1))
        nin = re.search(r"ninki=(\d+)", o.reason)
        lead = re.search(r"@T-(\d+)s", o.reason)
        sc = re.search(r"flow_tan=([+\-\d.]+)", o.reason)
        tans.append(tan)
        print(f"  {o.race_id:<17} {o.selection_id:>3} {sc.group(1) if sc else '?':>9} "
              f"{tan:>7.1f} {nin.group(1) if nin else '?':>4} "
              f"{lead.group(1) if lead else '?':>5}")
    tans.sort()
    mid = tans[len(tans) // 2]
    print(f"\n  合計 {len(rows)} 点 / 投資 {len(rows) * args.amount:,}円")
    print(f"  単勝オッズ: 最小 {tans[0]:.1f} / 中央 {mid:.1f} / 最大 {tans[-1]:.1f}")
    print("  ※払戻は開催の3〜5日後に配信される。回収率はそれから "
          "(hro-ops flow-backtest)。")
    return 0


def _cmd_preflight(args) -> int:
    """★開催日の朝に、発注に必要な条件が揃っているかを1発で確認する。"""
    from hro_features.config import load_config as load_features_config
    from hro_features.db import FeatureDB

    from .preflight import check
    from .race_day import DayConfig

    cfg = DayConfig(date=args.date, win_model="", place_model="", results_path="",
                    strategy="flow", flow_source=args.flow_source,
                    flow_lead_seconds=args.flow_lead_seconds,
                    flow_minutes=args.flow_minutes,
                    flow_thresholds=_parse_thresholds(args.flow_thresholds),
                    deadline_lead_seconds=args.deadline_lead_seconds,
                    lead_seconds=args.deadline_lead_seconds
                    + args.act_before_deadline_seconds)
    db = FeatureDB(load_features_config())
    try:
        r = check(db, args.date, cfg)
    finally:
        db.close()

    ra = r["races"]
    print(f"=== 発注前チェック {args.date} ===")
    print(f"  レース      : {ra.get('n') or 0} 件 "
          f"(これから発走 {ra.get('upcoming') or 0} / "
          f"{ra.get('first_post') or '--'}〜{ra.get('last_post') or '--'})")
    for label, table in (("netkeiba  ", "ts_netkeiba_o1"), ("速報(JV)  ", "ts_sokuho_o1")):
        d = r.get(table) or {}
        if d.get("error"):
            print(f"  {label}: ✗ {d['error']}")
            continue
        age = d.get("age_sec")
        mark = "✓" if (d.get("rows") or 0) else "✗"
        print(f"  {label}: {mark} {d.get('rows') or 0:,} 行 / "
              f"{d.get('races') or 0} レース"
              + (f" / 最終取得 {age}秒前" if age is not None else " / 取得なし"))
    tk = r["threshold_key"]
    print(f"  閾値キー    : 必要 {tk['want']} / 設定 {tk['have']}")
    print(f"  タイミング  : 判断 T-{args.flow_lead_seconds}s → 投票 T-{r['act_lead']}s "
          f"→ 締切 T-{args.deadline_lead_seconds}s")
    if r["problems"]:
        print("\n  ✗ 発注できません:")
        for p in r["problems"]:
            print(f"    - {p}")
        return 1
    print("\n  ✓ 条件は揃っています")
    print("  ※これは**朝の時点**の確認。レース中に poll-odds や netkeiba-odds が")
    print("    落ちると静かに0件になるので、最初のレースのログで src= も必ず見ること。")
    return 0


def _cmd_flow_combo(args) -> int:
    """flow が選んだ馬から組を作って、ワイド・馬連・三連複を評価する。"""
    import time

    from hro_features.config import load_config as load_features_config
    from hro_features.db import FeatureDB

    from .combos import COMBO_TYPES, evaluate
    from .model_flow import ModelConfig, load_rows

    cfg = ModelConfig(lead_seconds=args.flow_lead_seconds, flow_minutes=args.flow_minutes,
                      source=args.flow_source)
    bets = [x.strip() for x in args.bets.split(",") if x.strip()]
    # ★人気の下限は券種で変わりうる。単勝/複勝で決めた 7 を組み合わせ券にそのまま
    #   当てる理由は無いので、まとめて振る。
    ninkis = [int(x) for x in str(args.min_ninki).split(",") if x.strip()]
    db = FeatureDB(load_config := load_features_config())  # noqa: F841
    rows, t0 = [], time.monotonic()
    try:
        for a, b in _month_chunks(args.d_from, args.d_to):
            rows += load_rows(db, a, b, cfg)
            print(f"  {a[:6]} 累計{len(rows):,}行 ({time.monotonic() - t0:.0f}s)",
                  end="\r", flush=True)
        res = []
        for bt in bets:
            for mn in ninkis:
                r = evaluate(db, rows, args.d_from, args.d_to, bt,
                             threshold=args.flow_threshold, min_ninki=mn,
                             max_ninki=args.max_ninki, max_combos=args.max_combos,
                             amount=args.amount, mode=args.mode,
                             partners=args.partners,
                           partner_by=args.partner_by)
                r["min_ninki"] = mn
                res.append(r)
    finally:
        db.close()
    # ★相手の選び方はここだけで組み立てる(後段で足すと二重に出る)
    how = ("軸=候補 / 相手=%s上位%d頭"
           % ("flow" if args.partner_by == "flow" else "人気", args.partners)
           if args.mode == "partners" else "候補どうしで組む")
    print(f"\n=== 組み合わせ券 ({args.d_from}〜{args.d_to}) ===")
    print(f"  {args.flow_source} / T-{args.flow_lead_seconds}s / 閾値 "
          f"{args.flow_threshold:+.4f} / 1レース最大 {args.max_combos} 組 / {how}")
    print(f"\n  {'券種':<10} {'人気下限':>8} {'対象R':>6} {'組成R':>6} {'購入':>6} "
          f"{'的中率':>7} {'回収率':>8}  95%CI            P(<=1)")
    # ★券種を足したら必ずここにも。KeyError で**既に流し終えた分まで捨てる**ことになる
    #   (2026-10-06 に umatan を足して実際に踏んだ。表示のためだけに103秒を失う)。
    names = {"wide": "ワイド", "umaren": "馬連", "sanrenfuku": "三連複",
             "umatan": "馬単(軸1着)", "sanrentan": "三連単(軸1着)"}
    for r in res:
        lab = f"{names.get(r['bet'], r['bet']):<12} {(r['min_ninki'] or 1):>8}"
        if not r["bets"]:
            print(f"  {lab} {r['races_seen']:>6} {r['races_with_combo']:>6} "
                  f"{'0':>6}  (組が作れていません)")
            continue
        ci = r.get("ci") or {}
        print(f"  {lab} {r['races_seen']:>6} {r['races_with_combo']:>6} "
              f"{r['bets']:>6} {r['hit_rate']:>7.1%} {r['roi']:>8.4f}"
              f"  [{ci.get('lo', 0):.3f}, {ci.get('hi', 0):.3f}]   {ci.get('p_le_1', 0):.3f}")
    print("\n  ※2頭・3頭が同時に要るので的中率は激減する。本数と分散を一緒に見ること。")
    print("  ※組が作れたレースだけが分母(1頭しか候補が無いレースは除外)。")
    if getattr(args, "record", None):
        # ★券種×人気下限の組ごとに1行。まとめて1件にすると、どの条件の結果か
        #   後から分からなくなる(戦略書に載せるのは条件つきの数字)。
        for r in res:
            if not r.get("bets"):
                continue
            _record_evidence(
                args, kind="flow-combo", bet_type=r["bet"],
                params={"source": args.flow_source,
                        "lead_seconds": args.flow_lead_seconds,
                        "flow_minutes": args.flow_minutes,
                        "threshold": args.flow_threshold,
                        "min_ninki": r.get("min_ninki"),
                        "max_ninki": args.max_ninki,
                        "mode": args.mode, "partners": args.partners,
                        "partner_by": args.partner_by,
                        "max_combos": args.max_combos, "amount": args.amount,
                        "how": how},
                result=r, label_suffix=f" / {names.get(r['bet'], r['bet'])}"
                                       f" 人気{r.get('min_ninki') or 1}+")
    return 0


def _cmd_flow_sweep(args) -> int:
    """★閾値を下げて本数を増やし、確信度が上がるかを見る。

    期間はもう伸ばせない(JRA-VAN の 0B41 保持が約1年)。本数を増やす手段は
    閾値を下げることだけ。「スコアの大きさは効かない」が正しければ、
    広げても回収率は落ちず本数だけ増え、CI が締まる。
    """
    import time

    from hro_features.config import load_config as load_features_config
    from hro_features.db import FeatureDB

    from .model_flow import ModelConfig, load_rows, sweep_quantiles

    cfg = ModelConfig(lead_seconds=args.flow_lead_seconds, flow_minutes=args.flow_minutes,
                      source=args.flow_source, bet_type=args.bet_type,
                      normalize=args.normalize)
    qs = [float(x) for x in args.quantiles.split(",") if x.strip()]
    db = FeatureDB(load_features_config())
    rows, t0 = [], time.monotonic()
    try:
        for a, b in _month_chunks(args.d_from, args.d_to):
            rows += load_rows(db, a, b, cfg)
            print(f"  {a[:6]} 累計{len(rows):,}行 ({time.monotonic() - t0:.0f}s)",
                  end="\r", flush=True)
    finally:
        db.close()
    res = sweep_quantiles(rows, qs, min_ninki=args.min_ninki,
                          max_ninki=args.max_ninki, amount=args.amount)
    if not res:
        print("\n対象がありません")
        return 1
    ken = {"fuku": "複勝", "tan": "単勝"}[args.bet_type]
    band = (f" / 人気 {args.min_ninki or 1}〜{args.max_ninki or '∞'}番"
            if (args.min_ninki or args.max_ninki) else "")
    band += " / 正規化あり" if args.normalize else ""
    print(f"\n=== 閾値スイープ {ken}{band} ({args.d_from}〜{args.d_to}) ===")
    print(f"  {args.flow_source} / T-{args.flow_lead_seconds}s / 起点{args.flow_minutes}分 "
          f"/ 対象 {len(rows):,} 行")
    print(f"\n  {'分位':>6} {'閾値':>9} {'購入':>6} {'的中率':>7} {'回収率':>8}"
          f"  95%CI            P(<=1)")
    for r in res:
        ci = r.get("ci") or {}
        print(f"  {r['quantile']:>6.2f} {r['threshold']:>+9.4f} {r['bets']:>6} "
              f"{r['hit_rate']:>7.1%} {r['roi']:>8.4f}"
              f"  [{ci.get('lo', 0):.3f}, {ci.get('hi', 0):.3f}]   {ci.get('p_le_1', 0):.3f}")
    print("\n  ※回収率が保たれたまま本数が増えるなら、広げた方が確信度が上がる。")
    print("    落ちるなら『スコアの大きさは効かない』という前提の方が誤り。")
    return 0


def _cmd_flow_model(args) -> int:
    """flow を特徴量の1つにして、買うべき馬をモデルに選ばせる。"""
    import time

    from hro_features.config import load_config as load_features_config
    from hro_features.db import FeatureDB

    from .model_flow import ModelConfig, load_rows, train_and_eval

    cfg = ModelConfig(lead_seconds=args.lead_seconds, flow_minutes=args.flow_minutes,
                      source=args.flow_source, quantile=args.quantile,
                      num_leaves=args.num_leaves, n_estimators=args.n_estimators,
                      min_child_samples=args.min_child_samples,
                      market_offset=not args.no_market_offset,
                      target=args.target, winsor=args.winsor,
                      top_per_race=args.top_per_race)

    def _load(a, b, tag):
        rows, t0 = [], time.monotonic()
        for i, (m0, m1) in enumerate(_month_chunks(a, b), 1):
            rows += load_rows(db, m0, m1, cfg)
            print(f"  {tag} {m0[:6]} 累計{len(rows):,}行 "
                  f"({time.monotonic() - t0:.0f}s)", end="\r", flush=True)
        return rows

    db = FeatureDB(load_features_config())
    try:
        train = _load(args.train_from, args.train_to, "学習")
        test = _load(args.test_from, args.test_to, "検証")
    finally:
        db.close()
    if not train or not test:
        print("\n学習/検証データが足りません")
        return 1

    r = train_and_eval(train, test, cfg, amount=args.amount)
    print(f"\n=== flow + モデル ===")
    print(f"  学習 {args.train_from}〜{args.train_to}: {r['n_train']:,} 行")
    print(f"  目的変数: {args.target}"
          + (f" / 市場オフセット: {'あり' if not args.no_market_offset else '**なし**'}"
             if args.target == "hit" else f" / 刈り込み +{args.winsor:g}"))
    print(f"  検証 {args.test_from}〜{args.test_to}: {r['n_test']:,} 行 "
          f"→ 上位 {r['n_take']:,} 点を購入(分位 {args.quantile})")
    print(f"\n  {'選び方':<28} {'購入':>5} {'的中率':>7} {'回収率':>8}  95%CI            P(<=1)")
    seen = set()
    for k in ("model", "edge", "proba", "flow"):
        if r[k]["label"] in seen:
            continue
        seen.add(r[k]["label"])
        x = r[k]
        ci = x.get("ci") or {}
        print(f"  {x['label']:<28} {x['bets']:>5} {x['hit_rate']:>7.1%} "
              f"{x['roi']:>8.4f}  [{ci.get('lo', 0):.3f}, {ci.get('hi', 0):.3f}]"
              f"   {ci.get('p_le_1', 0):.3f}")
    print("\n  --- 特徴量の重要度 ---")
    for name, v in r["importance"]:
        mark = "  ★対照(高いと過学習の疑い)" if name == "waku_norm" else ""
        print(f"  {name:<14} {v:>6}{mark}")
    print("\n  ※同じ検証期間・同じ本数で比べている。違うのは**選び方だけ**。")
    print("  ※モデルが flow 単体を超えなければ採用しない。")
    return 0


def _cmd_flow_slice(args) -> int:
    """★flow のエッジがどの帯に偏っているかを見る。

    薄いエッジにモデルの自由度を与える前に、構造があるかを確かめる。
    """
    import time

    from hro_features.config import load_config as load_features_config
    from hro_features.db import FeatureDB

    from .flow_signal import FlowConfig, backtest
    from .slices import AXES, slice_details

    cfg = FlowConfig(lead_seconds=args.flow_lead_seconds, flow_minutes=args.flow_minutes,
                     threshold=args.flow_threshold, source=args.flow_source,
                     min_tan_odds=getattr(args, "min_tan_odds", 0.0),
                     max_tan_odds=getattr(args, "max_tan_odds", 0.0),
                     min_ninki=getattr(args, "min_ninki", 0),
                     max_ninki=getattr(args, "max_ninki", 0),
                     bet_type=getattr(args, "bet_type", "fuku"),
                     normalize=getattr(args, "normalize", False),
                     score=getattr(args, "score", "flow"),
                     min_nsig=getattr(args, "min_nsig", 0),
                     min_horses=getattr(args, "min_horses", 0))
    months = _month_chunks(args.d_from, args.d_to)
    details: list = []
    db = FeatureDB(load_features_config())
    t0 = time.monotonic()
    try:
        for i, (a, b) in enumerate(months, 1):
            part = backtest(db, a, b, cfg, amount=args.amount, with_ci=False)
            details += part.get("details") or []
            print(f"  [{i}/{len(months)}] {a[:6]} 明細{len(details):,}点 "
                  f"({time.monotonic() - t0:.0f}s)", end="\r", flush=True)
    finally:
        db.close()
    if not details:
        print("明細がありません(閾値が高すぎるかデータ不足)")
        return 1

    axes = [x.strip() for x in args.axes.split(",") if x.strip()]
    print(f"\n=== flow スライス ({args.d_from}〜{args.d_to}) ===")
    print(f"  {args.flow_source} / T-{args.flow_lead_seconds}s / 起点{args.flow_minutes}分 "
          f"/ 閾値 {args.flow_threshold:+.4f} / 全体 {len(details):,} 点")
    for ax in axes:
        # ★診断の道具が KeyError で止まるのは筋が悪い。未登録の軸は名前をそのまま出す。
        title = ("スコアの大きさ(閾値からの超過)" if ax == "score"
                 else (AXES.get(ax) or (ax,))[0])
        print(f"\n  --- {title} ---")
        print(f"  {'帯':<22} {'購入':>6} {'的中率':>7} {'回収率':>8}  95%CI")
        for r in slice_details(details, ax, threshold=args.flow_threshold,
                               min_bets=args.min_bets):
            if not r["bets"]:
                continue
            ci = r.get("ci")
            ci_s = (f"[{ci['lo']:.3f}, {ci['hi']:.3f}]" if ci
                    else f"(本数 {r['bets']} は少なすぎ)")
            print(f"  {r['name']:<22} {r['bets']:>6} {r['hit_rate']:>7.1%} "
                  f"{r['roi']:>8.4f}  {ci_s}")
    print("\n  ※本数と CI を必ず一緒に見ること。片方だけ見て『この帯は強い』と")
    print("    決めるのが、最も典型的な自滅の仕方。")
    print("  ※帯を選ぶこと自体が in-sample の選択になる。良い帯が見つかったら")
    print("    **必ず別期間で確かめる**(--from/--to を分けて2回流す)。")
    return 0


def _cmd_live_audit(args) -> int:
    """★本番の判断を今のデータで計算し直し、食い違いと「運の範囲か」を見る。"""
    from hro_features.config import load_config as load_features_config
    from hro_features.db import FeatureDB

    from .live_audit import audit

    db = FeatureDB(load_features_config())
    try:
        rep = audit(db, args.d_from, args.d_to)
    finally:
        db.close()
    diffs = rep["diffs"]
    if not diffs:
        print("判断記録(bet_decision_logs, 単勝)がありません")
        return 1
    print(f"=== 本番ロジックの監査 ({args.d_from}〜{args.d_to}) ===")
    print(f"  判断したレース {len(diffs)}")

    print("\n  --- 1. 本番が見ていたデータは、後から見るデータと同じか ---")
    empty = [d for d in diffs if d.replay_empty]
    snap = [d for d in diffs if d.snapshot_differs]
    leads = sorted(d.live_lead for d in diffs if d.live_lead is not None)
    if leads:
        print(f"  決定時点スナップの古さ(発走の何秒前): 中央 {leads[len(leads) // 2]}s / "
              f"90% {leads[min(len(leads) - 1, int(len(leads) * 0.9))]}s / 最大 {leads[-1]}s")
    print(f"  スナップが食い違うレース: {len(snap)} / {len(diffs)}"
          "  (後から見ると、当時より新しいスナップが在る = 当時は間に合っていなかった)")
    if snap:
        gaps = sorted(d.live_lead - d.replay_lead for d in snap)
        print(f"    ずれ: 中央 {gaps[len(gaps) // 2]}s / 最大 {gaps[-1]}s")
        for d in snap[:args.show]:
            print(f"    {d.rid} 本番 T-{d.live_lead}s / 再計算 T-{d.replay_lead}s")
    if empty:
        print(f"  再計算でスコアを出せないレース: {len(empty)}(スナップが消えた/足りない)")

    if rep["skips"]:
        print("  レースごと見送った理由(バックテストはこの見送りをしない):")
        for reason, n in rep["skips"]:
            print(f"    {n:>3} レース: {reason}")

    print("\n  --- 2. 買い目は一致するか ---")
    both = sum(len(d.live_picks & d.replay_picks) for d in diffs)
    live_only = [(d.rid, um) for d in diffs for um in sorted(d.live_picks - d.replay_picks)]
    rep_only = [(d.rid, um) for d in diffs for um in sorted(d.replay_picks - d.live_picks)]
    print(f"  一致 {both} / 本番だけ {len(live_only)} / 再計算だけ {len(rep_only)}")
    for label, xs in (("本番だけ", live_only), ("再計算だけ", rep_only)):
        for rid, um in xs[:args.show]:
            print(f"    {label}: {rid} 馬番 {um}")
    worst = max(diffs, key=lambda d: d.max_score_gap)
    print(f"  同じ馬のスコア差の最大: {worst.max_score_gap:.4f} ({worst.rid})")

    print("\n  --- 3. 成績と「運の範囲か」(払戻が確定したレースのみ) ---")
    print(f"  {'集合':<14} {'本数':>5} {'的中':>4} {'回収率':>7} {'市場が見込む的中':>10} "
          f"{'この的中以下の確率':>10}")
    for label, key in (("本番の判断", "live"), ("うち購入成立", "submitted"),
                       ("再計算の買い目", "replay")):
        x = rep[key]
        if not x["n"]:
            print(f"  {label:<14} {0:>5}")
            continue
        print(f"  {label:<14} {x['n']:>5} {x['hits']:>4} {x['roi']:>7.4f} "
              f"{x['expected_hits_market']:>10.1f} {x['p_hits_le_observed']:>10.3f}"
              + (f"  (未確定 {x['unsettled']})" if x["unsettled"] else ""))
    print("\n  --- 4. 開催日ごと(本番の判断) ---")
    for day, x in sorted(rep["days"].items()):
        roi = f"{x['payout'] / (x['n'] * 100.0):.2f}" if x["n"] else "  - "
        print(f"  {day} 本数 {x['n']:>3} 的中 {x['hits']:>2} 回収率 {roi}"
              + (f" (未確定 {x['unsettled']})" if x["unsettled"] else ""))
    print("\n  読み方:")
    print("   1 と 2 が食い違う → 本番はバックテストと違うものを買っている(直すべき誤り)")
    print("   3 の確率が 0.05 を下回る → 運では説明しにくい。信号そのものを疑う")
    print("   1・2 が一致し 3 の確率が大きい → ロジックは検証どおり動いていて、負けは運の範囲")
    return 0


def _cmd_flow_decompose(args) -> int:
    """★flow の利益が DM で説明できる部分から来ているのか、残差から来ているのかを測る。

    DM由来なら T-360s の時点で同じ判断ができ、締切直前の綱渡りをやめられる。
    残差由来なら、終盤の金は DM に無い情報で動いていると確定する。
    """
    from hro_features.config import load_config as load_features_config
    from hro_features.db import FeatureDB

    from .mining import MiningConfig, decompose

    cfg = MiningConfig(lead_seconds=args.lead_seconds, flow_minutes=args.flow_minutes,
                       source=args.flow_source)
    db = FeatureDB(load_features_config())
    try:
        r = decompose(db, args.d_from, args.d_to, cfg,
                      quantile=args.quantile, amount=args.amount)
    finally:
        db.close()
    if not r["races_used"]:
        print("対象レースがありません")
        return 1
    print(f"=== flow の分解 ({args.d_from}〜{args.d_to}) ===")
    print(f"  {args.flow_source} / 決定 発走{args.lead_seconds}秒前 / "
          f"起点 発走{args.flow_minutes}分前 / 分位 {args.quantile}")
    print(f"  対象 {r['races_seen']:,} → 使用 {r['races_used']:,} レース"
          f" (除外 {r['skipped']:,} / 未確定 {r['unsettled']:,})")
    print(f"\n  {'内訳':<28} {'購入':>5} {'的中率':>7} {'回収率':>8}  95%CI            P(<=1)")
    for k in ("flow", "dm_part", "resid", "dm_z"):
        x = r[k]
        if not x["bets"]:
            print(f"  {x['label']:<28} {'0':>5}")
            continue
        ci = x.get("ci") or {}
        print(f"  {x['label']:<28} {x['bets']:>5} {x['hit_rate']:>7.1%} "
              f"{x['roi']:>8.4f}  [{ci.get('lo', 0):.3f}, {ci.get('hi', 0):.3f}]"
              f"   {ci.get('p_le_1', 0):.3f}")
    print("\n  読み方:")
    print("   DMで説明できる分が勝つ → T-360s の時点で同じ判断ができる。")
    print("                            **締切直前の綱渡りをやめられる**")
    print("   残差が勝つ             → 終盤の金は DM に無い情報で動いている。")
    print("                            追従を速くする以外に道は無い")
    print("   ※同じレース・同じ分位・同じ複勝決済。違うのは**使った成分だけ**。")
    return 0


def _cmd_mining_eval(args) -> int:
    """DM/TM が (1) 着順を当てるか (2) 終盤のフローを説明するか を同一レースで測る。"""
    from hro_features.config import load_config as load_features_config
    from hro_features.db import FeatureDB

    from .mining import MiningConfig, evaluate

    cfg = MiningConfig(lead_seconds=args.lead_seconds, flow_minutes=args.flow_minutes,
                       source=args.flow_source)
    db = FeatureDB(load_features_config())
    try:
        r = evaluate(db, args.d_from, args.d_to, cfg, amount=args.amount)
    finally:
        db.close()
    if not r["races_used"]:
        print("対象レースがありません(DM/TM と時系列オッズの両方が要ります)")
        return 1
    rho = r["rho"]

    def _f(v):
        return "  --  " if v is None else f"{v:+.3f}"

    print(f"=== DM/TM 評価 ({args.d_from}〜{args.d_to}) ===")
    print(f"  対象 {r['races_seen']:,} → 使用 {r['races_used']:,} レース"
          f"(DM/TM・着順・時系列が揃ったもの)")
    print("\n  --- 順位相関(レース内, 平均) ---")
    print(f"  DM   ↔ 着順     {_f(rho['dm_finish'])}   ★これが市場を明確に上回るなら"
          "**結果の漏れ**を疑う")
    print(f"  TM   ↔ 着順     {_f(rho['tm_finish'])}")
    print(f"  市場 ↔ 着順     {_f(rho['mkt_finish'])}   (発走{args.lead_seconds}秒前の単勝オッズ)")
    print(f"\n  DM   ↔ flow     {_f(rho['dm_flow'])}   ★終盤の金が DM の方向へ動いているか")
    print(f"  TM   ↔ flow     {_f(rho['tm_flow'])}")
    print(f"  DM   ↔ 市場     {_f(rho['dm_mkt'])}   (高いほど市場に織り込み済み)")

    b = r["dm_top1"]
    print(f"\n  --- DM 最上位(予想タイム最小)の複勝を1点買い ---")
    if b["bets"]:
        ci = b.get("ci") or {}
        print(f"  購入 {b['bets']:,} / 的中 {b['hits']:,} ({b['hit_rate']:.1%}) "
              f"回収率 {b['roi']:.4f}  [{ci.get('lo', 0):.3f}, {ci.get('hi', 0):.3f}]"
              f"  P(<=1)={ci.get('p_le_1', 0):.3f}")
    print("\n  読み方:")
    print("   DM↔flow が高い   → 終盤の金は DM が見ているものを見ている。")
    print("                      同じ判断を**数分早くできる**(執行が楽になる)")
    print("   DM↔flow が低い   → 終盤の金は DM に無い情報で動いている。")
    print("                      追従を速くする以外に道は無い")
    print("   ★nl_dm は RACE蓄積版(make_date がレース日の数日後)。中身は事前予想だが、")
    print("     **前日版か直前版かは区別できない**。実戦で使うなら速報系の取り込みが要る。")
    return 0


def _cmd_flow_horizons(args) -> int:
    """★同一レースでホライズン別＋組み合わせを比較する。

    別々に走らせた数字を並べると、信号の差とレース構成の差が混ざる。
    """
    import sys

    from hro_features.config import load_config as load_features_config
    from hro_features.db import FeatureDB

    from .horizons import HorizonConfig, evaluate

    origins = [int(x) for x in args.origins.split(",") if x.strip()]
    cfg = HorizonConfig(source=args.flow_source, lead_seconds=args.lead_seconds,
                        origins=origins, quantile=args.quantile)

    def _p(i, n):
        print(f"  {i}/{n} レース...", end="\r", file=sys.stderr, flush=True)

    db = FeatureDB(load_features_config())
    try:
        r = evaluate(db, args.d_from, args.d_to, cfg, amount=args.amount, progress=_p)
    finally:
        db.close()

    print(f"\n=== ホライズン比較 ({args.d_from}〜{args.d_to}) ===")
    print(f"  {args.flow_source} / 決定時点 発走{args.lead_seconds}秒前 / 分位 {args.quantile}")
    print(f"  対象 {r['races_seen']:,} → **全ホライズンで測れて決済済み "
          f"{r['races_used']:,} レース** "
          f"(測れず {r['no_score']:,} / 未確定 {r['unsettled']:,})")
    if not r["races_used"]:
        print("  共通のレースがありません")
        return 1

    def _line(x, thr=None):
        if not x["bets"]:
            print(f"  {x['label']:<28} {'0':>5}")
            return
        ci = x.get("ci") or {}
        t = f"{thr:+.4f}" if thr is not None else "     -"
        print(f"  {x['label']:<28} {x['bets']:>5} {x['hit_rate']:>7.1%} "
              f"{x['roi']:>8.4f}  [{ci.get('lo', 0):.3f}, {ci.get('hi', 0):.3f}]"
              f"   {ci.get('p_le_1', 0):.3f}  {t}")

    print(f"\n  {'設定':<28} {'購入':>5} {'的中率':>7} {'回収率':>8}  95%CI"
          f"            P(<=1)  閾値")
    for cut in origins:
        _line(r["per_horizon"][cut], r["thresholds"][cut])
    print("  " + "-" * 76)
    for k in ("all", "any", "combo"):
        _line(r[k])
    print("\n  ※同じレース・同じ分位・同じ複勝決済。違うのは**使った価格経路だけ**。")
    print("  ※AND は本数が減るぶん CI が広がる。本数と回収率を一緒に見ること。")
    return 0


def _cmd_money_vs_flow(args) -> int:
    """★同一レースで馬連の板と単勝シェアを戦わせる。

    別々のコマンドの数字を並べると、信号の差とレース構成の差が混ざる。
    """
    import sys

    from hro_features.config import load_config as load_features_config
    from hro_features.db import FeatureDB

    from .flow_signal import FlowConfig
    from .money_signal import head_to_head

    def _p(i, n):
        print(f"  {i}/{n} レース...", end="\r", file=sys.stderr, flush=True)

    fcfg = FlowConfig(lead_seconds=args.lead_seconds, flow_minutes=args.flow_minutes,
                      source=args.flow_source)
    db = FeatureDB(load_features_config())
    try:
        r = head_to_head(db, args.d_from, args.d_to, _money_cfg(args), fcfg,
                         quantile=args.quantile, amount=args.amount, progress=_p)
    finally:
        db.close()
    print(f"\n=== 同一レース対決 ({args.d_from}〜{args.d_to}) ===")
    print(f"  決定時点 発走{args.lead_seconds}秒前 / 起点 発走{args.flow_minutes}分前 / "
          f"分位 {args.quantile}")
    print(f"  対象 {r['races_seen']} レース → **両方がスコアを作れて決済済み "
          f"{r['races_used']} レース**")
    print(f"    (馬連のみ {r['money_only']} / flowのみ {r['flow_only']} / "
          f"どちらも不可 {r['neither']} / 未確定 {r['unsettled']})")
    if not r["races_used"]:
        print("  共通のレースがありません")
        return 1
    print(f"\n  {'信号':<28} {'購入':>5} {'的中率':>7} {'回収率':>8}  95%CI            P(<=1)")
    for k in ("money", "flow"):
        x = r[k]
        if not x["bets"]:
            print(f"  {x['label']:<28} {'0':>5}  (閾値 {x['threshold']})")
            continue
        ci = x.get("ci") or {}
        print(f"  {x['label']:<28} {x['bets']:>5} {x['hit_rate']:>7.1%} "
              f"{x['roi']:>8.4f}  [{ci.get('lo', 0):.3f}, {ci.get('hi', 0):.3f}]"
              f"   {ci.get('p_le_1', 0):.3f}")
    print(f"\n  --- 重なり: 両方 {r['overlap']} / どちらか {r['union']} ---")
    for k in ("both", "either", "money_not_flow", "flow_not_money"):
        x = r[k]
        if not x["bets"]:
            print(f"  {x['label']:<28} {'0':>5}")
            continue
        ci = x.get("ci") or {}
        print(f"  {x['label']:<28} {x['bets']:>5} {x['hit_rate']:>7.1%} "
              f"{x['roi']:>8.4f}  [{ci.get('lo', 0):.3f}, {ci.get('hi', 0):.3f}]"
              f"   {ci.get('p_le_1', 0):.3f}")
    print("\n  ※同じレース・同じ分位・同じ複勝決済。違うのは**信号だけ**。")
    print("  ※AND は本数が減るぶん CI が広がる。本数と回収率を一緒に見ること。")
    return 0


def _cmd_money_grid(args) -> int:
    """発走直前のスナップショット格子。どのリードが**そもそも測れるか**を見る。"""
    from hro_features.config import load_config as load_features_config
    from hro_features.db import FeatureDB

    from .money_signal import snapshot_grid

    db = FeatureDB(load_features_config())
    try:
        rows = snapshot_grid(db, args.d_from, args.d_to, args.pool, args.max_lead)
    finally:
        db.close()
    if not rows:
        print("スナップショットがありません")
        return 1
    top = max(r["races"] for r in rows)
    print(f"=== 発走直前の格子 {args.pool} ({args.d_from}〜{args.d_to}) ===")
    print("  T-秒   レース数")
    for r in rows:
        bar = "#" * int(30 * r["races"] / top)
        print(f"  {r['lead_sec']:>5}  {r['races']:>6}  {bar}")
    print("\n  ※ 決定時点 T-L と起点 T-F の**両方**に行が要る。間が空いている区間を"
          "\n    指定すると late と early が同じスナップを指し、そのレースは丸ごと落ちる。")
    return 0


def _cmd_money_threshold(args) -> int:
    """金額フローの絶対閾値。flow-threshold と同じ規則(fit 期間の上側分位)。"""
    from datetime import date as _date, timedelta as _td

    from hro_features.config import load_config as load_features_config
    from hro_features.db import FeatureDB

    from .money_signal import threshold_from
    from .race_day import day_races

    d0 = _date(int(args.d_from[:4]), int(args.d_from[4:6]), int(args.d_from[6:8]))
    d1 = _date(int(args.d_to[:4]), int(args.d_to[4:6]), int(args.d_to[6:8]))
    db = FeatureDB(load_features_config())
    try:
        races, d = [], d0
        while d <= d1:
            races += [r for r, _h in day_races(db, d.strftime("%Y%m%d"))]
            d += _td(days=1)
        if not races:
            print(f"{args.d_from}〜{args.d_to}: 対象レースがありません")
            return 1
        res = threshold_from(db, races, _money_cfg(args), args.quantile)
    finally:
        db.close()
    if res["threshold"] is None:
        print("スコアを1本も作れませんでした(スナップショット不足)")
        return 1
    print(f"=== late money 絶対閾値 ({args.d_from}〜{args.d_to}) ===")
    print(f"  条件: {args.pool}/{args.weight} / 決定時点 発走{args.lead_seconds}秒前 / "
          f"起点 発走{args.flow_minutes}分前 / 分位 {args.quantile} / "
          f"プール増分下限 {args.min_pool_growth:.1%}")
    print(f"  対象: {res['races']} レース / {res['n']:,} 本"
          f" (実効窓ズレで除外 {res.get('races_skewed_window', 0)} レース)")
    print(f"  閾値: {res['threshold']:+.4f}  (>=閾値 {res['n_above']:,} 本 = "
          f"{res['n_above'] / res['n']:.1%})")
    print(f"\n  → hro-ops money-backtest --from {args.d_from} --to {args.d_to} "
          f"--pool {args.pool} --weight {args.weight} --lead-seconds {args.lead_seconds} "
          f"--flow-minutes {args.flow_minutes} --threshold {res['threshold']:.4f}")
    return 0


def _cmd_money_backtest(args) -> int:
    """金額フローで複勝を買った場合の期間回収率。

    ★券種は複勝に固定。信号源を変えた効果だけを見るため、決済まで flow_tan と同じにする。
    """
    import sys

    from hro_features.config import load_config as load_features_config
    from hro_features.db import FeatureDB

    from .money_signal import backtest

    def _p(i, n):
        print(f"  {i}/{n} レース...", end="\r", file=sys.stderr, flush=True)

    db = FeatureDB(load_features_config())
    try:
        rep = backtest(db, args.d_from, args.d_to, _money_cfg(args),
                       amount=args.amount, progress=_p)
    finally:
        db.close()
    print(f"\n=== late money 複勝 回収率 ({args.d_from}〜{args.d_to}) ===")
    print(f"  条件: {args.pool}/{args.weight} / 決定時点 発走{args.lead_seconds}秒前 / "
          f"起点 発走{args.flow_minutes}分前 / 閾値 {args.threshold:+.4f} / "
          f"プール増分下限 {args.min_pool_growth:.1%}")
    print(f"  レース: {rep['races']} "
          f"(スコア可 {rep['races_scored']} / 窓ズレ {rep.get('races_skewed_window', 0)}"
          f" / 結果未取込 {rep.get('races_unsettled', 0)})")
    if not rep["bets"]:
        print("  購入 0 件。閾値が高すぎるか、スナップショットが足りません")
        return 0
    print(f"  購入: {rep['bets']:,} 件 / 的中 {rep['hits']:,} ({rep['hit_rate']:.1%})"
          + (f" / 返還 {rep['refunds']}" if rep.get("refunds") else ""))
    print(f"  投資 {rep['staked']:,}円 → 払戻 {rep['returned']:,}円")
    print(f"  ★回収率: {rep['roi']:.4f}")
    ci = rep.get("ci")
    if ci:
        print(f"    95%CI [{ci['lo']:.3f}, {ci['hi']:.3f}]  "
              f"P(回収率<=1) = {ci['p_le_1']:.3f}")
        print("    ※レース単位のブートストラップ(同一レース内の馬は独立でないため)")
    if args.show_bets and rep.get("details"):
        print(f"\n  --- 購入明細 {len(rep['details'])} 点 ---")
        print("  レース            馬番  スコア   T-秒  プール増  払戻  結果")
        for d in rep["details"]:
            print(f"  {d['rid']}   {d['umaban']}  {d['score']:+.4f}  "
                  f"{str(d['lead']):>5}  {d['growth']:7.1%}  {d['payout']:>5}  {d['note']}")
    return 0


def _cmd_netkeiba_compare(args) -> int:
    """netkeiba の秒単位の動きが本物か(公式の分更新の補間でないか)を判定する。"""
    from hro_features.config import load_config as load_features_config
    from hro_features.db import FeatureDB

    from .flow_signal import netkeiba_compare

    db = FeatureDB(load_features_config())
    try:
        rows = netkeiba_compare(db, args.date)
    finally:
        db.close()
    if not rows:
        print(f"{args.date}: 突き合わせられる行がありません"
              "(netkeiba 収集と速報ポーリングの両方が同じ分で必要)")
        return 1

    n = sum(r["n"] for r in rows)
    agree = sum(r["agree"] for r in rows)
    multi = sum(1 for r in rows if (r["nk_snaps"] or 0) > 1)
    moved = sum(1 for r in rows if (r["nk_pairs"] or 0) > (r["horses"] or 0))
    snaps = sum(r["nk_snaps"] or 0 for r in rows)
    print(f"=== {args.date} netkeiba × 公式速報 ===")
    print(f"  突合: {n:,} 点 / 同じ分で値が一致 {agree:,} ({agree / n:.1%})")
    print(f"  公式の発表分: {len(rows):,}  netkeiba のスナップ: {snaps:,} "
          f"(1分あたり {snaps / len(rows):.2f} 点)")
    print(f"  1分に2点以上あった分: {multi:,} ({multi / len(rows):.1%})")
    print(f"  ★馬ごとに値が動いた分: {moved:,} ({moved / len(rows):.1%}) "
          f"← これが『公式より細かい』の実体")
    print("\n  場  R  発表時刻  突合 nk点数 頭数 馬×値 公式値数  一致   最初〜最後")
    for r in rows[:40]:
        print(f"  {r['jyo_cd']} {r['race_num']}  {r['minute_key']}  {r['n']:>4} "
              f"{r['nk_snaps']:>5} {r['horses']:>4} {r['nk_pairs']:>5} "
              f"{r['jv_values']:>7}  {r['agree']:>4}   {r['first_at']}〜{r['last_at']}")
    print("\n  読み方:")
    print("   馬×値 > 頭数           → 分の途中で値が動いている(netkeiba の方が細かい)")
    print("   馬×値 = 頭数           → 分内は1値のみ(公式と同じ粒度。足す意味なし)")
    print("   ★一致率は netkeiba が1分に2点あると**上限が約50%**になる。")
    print("     片方だけが公式の発表時刻と重なるため。低い=外れ、ではない。")
    print("   一致が極端に低い(<20%) → 別物を見ている。補間か予想オッズを掴んでいる疑い")
    return 0


_GATE_JP = {
    "snapshots": "スナップショット",
    "window": "実効窓",
    "min_horses": "出走頭数",
    "threshold_for_lead": "そのリードの閾値",
    "fuku_odds<=max": "複勝オッズ上限",
    "tan_odds band": "単勝オッズ帯",
    "ninki band": "人気帯",
    "flow_tan>=threshold": "flow_tan が閾値以上",
    "max_per_race": "1レースの点数上限",
}


def _num(v):
    """小数はそのまま出すと桁が邪魔なので丸める(値の大小が分かればよい)。"""
    return f"{v:.4f}" if isinstance(v, float) else v


def _fmt_gate(g: dict) -> str:
    name = _GATE_JP.get(g.get("rule"), str(g.get("rule")))
    want = [f"{k}={_num(v)}" for k, v in g.items()
            if k not in ("rule", "pass", "got") and v is not None]
    mark = "○" if g.get("pass") else "✗"
    return (f"      {mark} {name}: 実測={_num(g.get('got'))}"
            + (f" / {' '.join(want)}" if want else ""))


def _cmd_decisions(args) -> int:
    """★購入指示ごとの判断根拠を読み出す(bet_decision_logs)。

    「どのロジックでどう判断したか」を後から確かめるための出口。開催中は書くだけで、
    読むのはいつでもよい。
    """
    import json as _json

    import psycopg

    from hro_buyer.postgres import PostgresConfig

    where = ["budget_key = %s"]
    params: list = [args.date]
    if args.race:
        where.append("race_id = %s")
        params.append(args.race)
    if not args.all:
        where.append("decision = 'accepted'")
    sql = ("SELECT race_id, selection_id, bet_type, decision, reason, "
           "       recommended_amount, constraints, decided_at "
           "FROM bet_decision_logs WHERE " + " AND ".join(where) +
           " ORDER BY race_id, decision DESC, selection_id")
    with psycopg.connect(PostgresConfig.from_env().conninfo) as conn:
        rows = conn.execute(sql, params).fetchall()
    if not rows:
        print(f"{args.date}: 判断の記録がありません"
              "(run-day を通した開催日のみ。--all で却下も出ます)")
        return 1
    if args.json:
        print(_json.dumps([{
            "race_id": r[0], "selection_id": r[1], "bet_type": r[2], "decision": r[3],
            "reason": r[4], "amount": r[5], "constraints": r[6],
            "decided_at": str(r[7])} for r in rows], ensure_ascii=False, indent=2))
        return 0

    cur_race = None
    for race_id, sel, bt, dec, reason, amount, c, at in rows:
        if race_id != cur_race:
            cur_race = race_id
            print("")
            print(f"=== {race_id} ===")
            cfg = (c or {}).get("config") or {}
            thr = (c or {}).get("threshold") or {}
            print(f"  ロジック: {(c or {}).get('rule', '-')}"
                  f"  (信号源={cfg.get('source')} 決定=発走-{cfg.get('lead_sec')}s"
                  f" 起点=発走-{cfg.get('flow_minutes')}分)")
            band = [f"{k}={v}" for k, v in cfg.items()
                    if k.startswith(("min_", "max_")) and v is not None]
            if band:
                print(f"  選別条件: {' '.join(band)}")
            lead = thr.get("lead_used_sec")
            print(f"  閾値: {_num(thr.get('value'))}"
                  f" (実測リード {('T-%ss' % lead) if lead is not None else '不明'})")
        sig = (c or {}).get("signal") or {}
        mk = (c or {}).get("market") or {}
        mark = "★買" if dec == "accepted" else "  見送"
        head = (f"  {mark} {sel:<6} {bt:<7}" if sel != "*"
                else f"  {mark} レース全体")
        print(f"{head} {('%d円' % amount) if amount else ''}")
        if sig:
            print(f"      flow_tan={sig.get('score'):+.4f}"
                  f"  単勝={mk.get('tan_odds')} 複勝={mk.get('fuku_odds')}"
                  f" {mk.get('ninki')}人気"
                  f"  窓={sig.get('window_sec')}s {sig.get('ts_early')}→{sig.get('ts_late')}")
        for g in (c or {}).get("gates") or []:
            if args.all or not g.get("pass"):
                print(_fmt_gate(g))
        if (c or {}).get("combo"):
            cb = c["combo"]
            print(f"      組: 軸={cb.get('axis')} 相手={cb.get('mate')}"
                  f"({cb.get('mate_ninki')}人気) ← {cb.get('mate_rule')}")
        if dec != "accepted":
            print(f"      → {reason}")

    print("")
    print(f"  計 {len(rows)} 件")
    return 0


def _tax_conn():
    import psycopg

    from hro_buyer.postgres import PostgresConfig
    return psycopg.connect(PostgresConfig.from_env().conninfo, autocommit=True)


def _cmd_win_check(args) -> int:
    """★Windows 機(JV-Link / IPAT)の設定が揃っているかを一度に確認する。"""
    from .wincheck import NG, OK, WARN, run_all
    rows = run_all(skip_jvlink=args.skip_jvlink)
    mark = {OK: "○", WARN: "△", NG: "✗"}
    print("=== Windows 機の確認 ===")
    for r in rows:
        print(f"  {mark[r['level']]} {r['name']:<28} {r['detail']}")
        if r["fix"]:
            print(f"      → {r['fix']}")
    ng = [r for r in rows if r["level"] == NG]
    print("")
    if ng:
        print(f"✗ {len(ng)} 件を直す必要があります。このままでは開催日に動きません")
        return 1
    print("○ 設定は揃っています")
    return 0


def _cmd_evidence(args) -> int:
    """★記録した机上検証を一覧/取り下げる。"""
    from .evidence import fetch, supersede
    with _tax_conn() as conn:
        if args.supersede:
            n = supersede(conn, args.supersede, note=args.note)
            print(f"#{args.supersede} を取り下げました(消していません)" if n
                  else f"#{args.supersede} は見つからないか既に取り下げ済みです")
            return 0 if n else 1
        rows = fetch(conn, include_superseded=args.all)
    if not rows:
        print("検証の記録がありません"
              "(hro-ops flow-backtest … --record \"<見出し>\" で記録されます)")
        return 1
    print(f"{'#':>4} {'実施日':<11} {'券種':<8} {'期間':<19} {'件数':>7}"
          f" {'的中率':>7} {'回収率':>8} {'P(<=1)':>7}  見出し")
    for r in rows:
        mark = " [取下]" if r.get("superseded_at") else ""
        hr = f"{r['hit_rate']:.1%}" if r.get("hit_rate") is not None else "-"
        p = f"{r['p_le_1']:.3f}" if r.get("p_le_1") is not None else "-"
        print(f"{r['id']:>4} {str(r['ran_at'])[:10]:<11} {(r.get('bet_type') or '-'):<8}"
              f" {r['period_from']}〜{r['period_to']} {int(r.get('n_bets') or 0):>7,}"
              f" {hr:>7} {(r.get('roi') or 0):>8.4f} {p:>7}  {r['label']}{mark}")
        if args.verbose and r.get("command"):
            print(f"      {r['command']}")
    return 0


def _version_row(conn, version: int | None):
    """版を1つ引く。省略なら live の現行版。"""
    if version:
        sql = ("SELECT id, name, version, params, params_hash, mode, effective_from,"
               " effective_to FROM strategy_versions WHERE strategy_id=%s AND version=%s")
        params = ("flow_tan", version)
    else:
        sql = ("SELECT id, name, version, params, params_hash, mode, effective_from,"
               " effective_to FROM strategy_versions WHERE strategy_id=%s AND mode='live'"
               " ORDER BY version DESC LIMIT 1")
        params = ("flow_tan",)
    r = conn.execute(sql, params).fetchone()
    if not r:
        return None
    keys = ("id", "name", "version", "params", "params_hash", "mode",
            "effective_from", "effective_to")
    return dict(zip(keys, r))


def _notes_rows(conn, version_id: int):
    rows = conn.execute(
        "SELECT section, version_id, revision, body, authored_by, authored_at"
        " FROM v_strategy_notes WHERE strategy_id=%s"
        "   AND (version_id IS NULL OR version_id=%s)", ("flow_tan", version_id)
    ).fetchall()
    keys = ("section", "version_id", "revision", "body", "authored_by", "authored_at")
    return [dict(zip(keys, r)) for r in rows]


def _cmd_strategy_spec(args) -> int:
    """★戦略書(仕様)。下書きを作り、編集し、確定する。"""
    from datetime import datetime

    from .strategy_spec import (
        current,
        discard_draft,
        missing_sections,
        publish,
        render,
        save_draft,
    )
    with _tax_conn() as conn:
        v = _version_row(conn, args.version)
        if not v:
            print("戦略の版がありません(run-day を1度通すと作られます)")
            return 1
        vid = v["id"]

        if args.discard:
            n = discard_draft(conn, vid)
            print(f"下書きを {n} 件破棄しました" if n else "下書きはありません")
            return 0
        if args.publish:
            r = publish(conn, vid, by=args.by)
            if r["status"] != "published":
                print(f"✗ {r['note']}")
                return 1
            print(f"✓ 確定しました v{v['version']} rev{r['revision']}"
                  f" hash={r['hash'][:16]}…")
            print("  確定版は変更できません(直す場合は生成し直して確定し直します)")
            return 0
        if args.show:
            cur = current(conn, vid)
            if not cur:
                print("まだ生成されていません")
                return 1
            if args.out:
                with open(args.out, "w", encoding="utf-8") as fh:
                    fh.write(cur["markdown"])
                print(f"書き出しました: {args.out}")
            else:
                print(cur["markdown"])
            return 0
        if args.edit:
            with open(args.edit, encoding="utf-8") as fh:
                body = fh.read()
            r = save_draft(conn, vid, body)
            print(f"下書きを更新しました(rev{r['revision']} / {r['status']})")
            return 0

        # 既定: 生成して下書きにする
        notes = _notes_rows(conn, vid)
        from .evidence import fetch as fetch_backtests
        try:
            bts = fetch_backtests(conn)
        except Exception:   # noqa: BLE001 - 34 未適用でも仕様書は作れる
            bts = []
        now = datetime.now(JST).strftime("%Y-%m-%d %H:%M:%S JST")
        md = render(v, notes, now=now, backtests=bts)
        r = save_draft(conn, vid, md, regenerate=True)
        if r["status"] == "draft_exists":
            print(f"- 下書きが既にあります(v{v['version']} rev{r['revision']})。"
                  "編集内容を上書きしないため、生成はしていません。")
            print("  作り直すなら先に --discard してください。")
        else:
            print(f"✓ 下書きを作りました v{v['version']} rev{r['revision']}")
        miss = missing_sections(notes)
        if miss:
            print("")
            print("  ★未記入の節があります(このままでは仮説も検証も無い資料になります):")
            for sec in miss:
                print(f"    {sec}: hro-ops strategy-note --section {sec}"
                      f" --body-file <file> [--version {v['version']}]")
        print("")
        print(f"  確認: hro-ops strategy-spec --show [--out 戦略書.md]")
        print(f"  確定: hro-ops strategy-spec --publish --by <承認者>")
        return 0


def _cmd_strategy_note(args) -> int:
    """★戦略書のうち人が書く節を登録する(追記のみ)。"""
    from .strategy_spec import save_note
    body = (open(args.body_file, encoding="utf-8").read() if args.body_file
            else (args.body or ""))
    if not body.strip():
        print("本文が空です(--body-file か --body)")
        return 2
    with _tax_conn() as conn:
        vid = None
        if args.version:
            v = _version_row(conn, args.version)
            if not v:
                print(f"版 v{args.version} がありません")
                return 1
            vid = v["id"]
        r = save_note(conn, section=args.section, body=body, version_id=vid,
                      authored_by=args.by)
    scope = f"v{args.version}" if args.version else "全版共通"
    if r["status"] == "unchanged":
        print(f"- {args.section}({scope})は前回と同じ内容です rev{r['revision']}")
    else:
        print(f"✓ {args.section}({scope})を登録しました rev{r['revision']}")
    return 0


def _cmd_strategy_change(args) -> int:
    """★版の改訂理由と承認を記録する(⑩変更管理)。差分は自動で入っている。"""
    with _tax_conn() as conn:
        v = _version_row(conn, args.version)
        if not v:
            print(f"版 v{args.version} がありません")
            return 1
        conn.execute(
            "UPDATE strategy_versions SET change_reason=coalesce(%s, change_reason),"
            " approved_by=coalesce(%s, approved_by),"
            " approved_at=CASE WHEN %s IS NOT NULL THEN now() ELSE approved_at END"
            " WHERE id=%s", (args.reason, args.approved_by, args.approved_by, v["id"]))
        row = conn.execute(
            "SELECT change_reason, approved_by, approved_at, params_diff,"
            " prev_version_id FROM strategy_versions WHERE id=%s", (v["id"],)).fetchone()
    print(f"=== v{v['version']}(ID {v['id']}) ===")
    print(f"  改訂理由 : {row[0] or '(未記入)'}")
    print(f"  承認     : {row[1] or '(未記入)'} {str(row[2] or '')[:19]}")
    print(f"  旧版     : {row[4] or '(なし。最初の版)'}")
    diff = row[3] or {}
    print(f"  差分     : {len(diff)} 件")
    for k, d in sorted(diff.items()):
        print(f"    {k}: {d.get('from')} → {d.get('to')}")
    return 0


def _cmd_strategy_doc(args) -> int:
    """★戦略書を生成する(コードと DB から。手書きしない)。"""
    from datetime import datetime

    from .strategy_doc import render
    from .tax_report import build
    with _tax_conn() as conn:
        rep = build(conn, args.year)
        rows = conn.execute(
            "SELECT id, version, mode, effective_from, effective_to, params_hash, params"
            " FROM strategy_versions WHERE mode='live' ORDER BY version").fetchall()
    versions = [{"id": r[0], "version": r[1], "mode": r[2], "effective_from": r[3],
                 "effective_to": r[4], "params_hash": r[5], "params": r[6]}
                for r in rows]
    now = datetime.now(JST).strftime("%Y-%m-%d %H:%M:%S JST")
    doc = render(rep, versions=versions, now=now)
    if args.save:
        from .strategy_doc import save, summary_of
        try:
            with _tax_conn() as conn:
                r = save(conn, args.year, doc, summary_of(rep))
        except Exception as e:   # noqa: BLE001 - 原因を名指しする
            msg = str(e)
            print(f"✗ 保存できません: {type(e).__name__}: {msg[:200]}")
            if "strategy_documents" in msg:
                print("    hro-db/schema/32_strategy_documents.sql が未適用です。"
                      "29〜32 を番号順に適用してください:")
                print("      for f in hro-db/schema/*.sql; do "
                      "psql \"$CONN\" -v ON_ERROR_STOP=1 -f \"$f\"; done")
            return 1
        if r["status"] == "saved":
            print(f"✓ 保存しました {args.year} rev{r['revision']}"
                  f" ({len(doc):,} 文字 hash={r['hash'][:16]}…)")
        else:
            print(f"- 前回の版({args.year} rev{r['revision']})と同じ内容です")
    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            fh.write(doc)
        print(f"書き出しました: {args.out}({len(doc):,} 文字)")
    if not args.save and not args.out:
        print(doc)
    return 0


def _cmd_coverage(args) -> int:
    """★網羅性(全レースに規則を当てた記録)を見る。"""
    from .coverage import STATUS_JP, summarize
    where = ("left(budget_key,4)=%s" if args.year else "budget_key=%s")
    key = args.year or args.date
    with _tax_conn() as conn:
        rows = [dict(zip(("budget_key", "race_id", "jyo_cd", "race_num", "hasso_time",
                          "status", "reason", "n_bought", "amount"), r))
                for r in conn.execute(
                    "SELECT budget_key,race_id,jyo_cd,race_num,hasso_time,status,"
                    "reason,n_bought,amount FROM race_coverage "
                    f"WHERE {where} ORDER BY budget_key, hasso_time", (key,)).fetchall()]
    if not rows:
        print(f"{key}: 網羅性の記録がありません(hro-ops tax-seal --date ... で作られます)")
        return 1
    rep = summarize(rows)
    print(f"=== 網羅性 {key} ===")
    print(f"  対象レース      : {rep['races']}")
    print(f"  規則を当てた    : {rep['evaluated']} ({rep['evaluated_ratio']:.1%})")
    print(f"  買ったレース    : {rep['bought_races']} ({rep['bought_ratio']:.1%})"
          f" / {rep['tickets']}点 {rep['amount']:,}円")
    print("  内訳:")
    for st, n in sorted(rep["by_status"].items(), key=lambda kv: -kv[1]):
        print(f"    {STATUS_JP.get(st, st):<28} {n:>5}R")
    if args.gaps:
        print("")
        print("  規則を当てられなかったレース:")
        for r in rows:
            if r["status"] in ("no_data", "not_running"):
                print(f"    {r['budget_key']} {r['jyo_cd']}{int(r['race_num']):>2}R"
                      f" {r['hasso_time']}  {STATUS_JP.get(r['status'])}"
                      f"  {r['reason'] or ''}")
    return 0


def _cmd_tax_report(args) -> int:
    """★年次の税務集計(live のみ・暦年)。"""
    import json as _json

    from .tax_report import build
    with _tax_conn() as conn:
        rep = build(conn, args.year)
    if args.json:
        print(_json.dumps(rep, ensure_ascii=False, indent=2, default=str))
        return 0
    t, c, st = rep["totals"], rep["coverage"], rep["settled"]
    print(f"=== 税務集計 {args.year} (live のみ) ===")
    print(f"  購入総額   : {t['bought']:>12,} 円   ← IPAT の記録(受付)が真実源")
    print(f"  払戻総額   : {t['payout']:>12,} 円")
    print(f"  収支       : {t['pnl']:>+12,} 円"
          f"   回収率 {t['roi']:.4f}" if t["roi"] else "")
    print(f"  購入日数   : {t['days']} 日 / 受付 {t['receipts']} 件"
          f" / 購入のあった月 {rep['months_active']}")
    print("")
    print("  【継続性・網羅性】")
    print(f"    対象レース    : {c['races']}")
    if c["evaluated_ratio"] is not None:
        print(f"    規則を当てた  : {c['evaluated']} ({c['evaluated_ratio']:.1%})")
        print(f"    買ったレース  : {c['bought_races']} ({c['bought_ratio']:.1%})")
    print("    月別:")
    for m in rep["monthly"]:
        # ★bought は購入**額**、bought_races はレース**数**
        print(f"      {m['ym']}  {m['days']:>2}日 購入{m['bought']:>10,}"
              f" 払戻{m['payout']:>10,}"
              f"  対象{m.get('races', 0):>4}R 当て{m.get('evaluated', 0):>4}R"
              f" 買{m.get('bought_races', 0):>3}R")
    print("")
    print("  【所得の計算 ─ どちらを採るかは税理士の判断】")
    print(f"    雑所得(全額経費)   : {rep['tax']['zatsu']:>+12,} 円"
          f"  = 払戻 − 購入総額")
    if rep["tax"]["ichiji"] is None:
        print("    一時所得           : 計算できません(決済が未了。"
              "払戻は開催の3〜5日後に配信されます)")
    else:
        print(f"    一時所得           : {rep['tax']['ichiji']:>+12,} 円"
              f"  = (払戻 − 的中分の購入 {st['hit_cost']:,} − 特別控除"
              f" {rep['tax']['ichiji_deduction']:,}) ÷ 2")
    print(f"    決済済み           : {st['n_settled']} 件(的中 {st['n_hit']})")
    print("")
    m = rep["manual"]
    if m["n"]:
        print(f"  【手動購入 ─ 自動購入と分けて明示】 {m['n']} 件 {m['amount']:,} 円")
        for r in m["rows"][:20]:
            print(f"    {r['budget_key']} {r['race_id']} {r['bet_type']}"
                  f" {r['selection_id']} {r['amount']:,}円 受付{r['receipt']}")
    else:
        print("  手動購入: なし(すべて自動購入)")
    print("")
    print(f"  戦略の版   : {len(rep['strategy_versions'])} 版")
    for v in rep["strategy_versions"]:
        print(f"    #{v['id']} v{v['version']} {v['effective_from']}"
              f"〜{v['effective_to'] or '現行'} {v['params_hash'][:12]}…")
    sl = rep["seals"]
    print(f"  封印       : {sl['links']} 環 / {sl['days']} 日"
          f"(最終 {sl['last']})")
    return 0


def _cmd_tax_seal(args) -> int:
    """★その日の記録を封印する(ハッシュ鎖)。締めの後に走らせる。"""
    from .coverage import build_coverage
    from .tax_seal import seal_day, verify_chain
    with _tax_conn() as conn:
        if args.verify:
            bad = verify_chain(conn)
            if not bad:
                n = conn.execute("SELECT count(*) FROM tax_ledger_seals").fetchone()[0]
                print(f"✓ 封印の鎖は健全です({n} 環)")
                return 0
            print(f"✗ 鎖が壊れています({len(bad)} 件)")
            for b in bad:
                print(f"  seq={b['seq']} {b['budget_key']} rev{b['revision']}"
                      f" ({b['sealed_at']})")
                for w in b["problems"]:
                    print(f"      {w}")
            return 1
        rc = 0
        for d in (args.date or "").split(","):
            d = d.strip()
            if not d:
                continue
            # ★網羅性を先に作ってから封印する。封印に含めるので順序が要る。
            #   1つのコマンドにまとめておけば順序を間違えようがない。
            cov_ok = True
            if not args.no_coverage:
                try:
                    cov = build_coverage(conn, d)
                    if cov.get("races"):
                        print(f"  {d} 網羅: 対象{cov['races']}R のうち"
                              f" 規則を当てた {cov['evaluated']}R"
                              f"({cov['evaluated_ratio']:.1%})"
                              f" / 買った {cov['bought_races']}R {cov['tickets']}点")
                        for st, n in sorted(cov["by_status"].items()):
                            print(f"      {st}: {n}R")
                except Exception as e:   # noqa: BLE001
                    # ★ここで封印に進まない。網羅性が欠けたまま鎖に入れると、
                    #   「全レースに規則を当てた」という主張の裏付けが無い環ができる。
                    #   2026-10-17: ⚠ を出したまま封印し、coverage=null の rev1 が残った。
                    cov_ok = False
                    print(f"  ✗ {d} の網羅性を作れません: {type(e).__name__}: {e}")
                    print("      封印しません。直してから再実行するか、"
                          "意図して省くなら --no-coverage を付けてください")
                    rc = 1
            if not cov_ok:
                continue
            r = seal_day(conn, d, force=args.force,
                         require_coverage=not args.no_coverage)
            if r["status"] == "sealed":
                print(f"✓ {d} を封印しました rev{r['revision']}"
                      f" 購入{r['bought']:,}円 払戻{r['payout']:,}円")
                print(f"    hash={r['hash'][:16]}… prev={(r['prev_hash'] or '起点')[:16]}")
            elif r["status"] == "unchanged":
                print(f"- {d} は前回の封印から変化なし(rev{r['revision']})")
            else:
                print(f"- {d} は記録がありません(購入指示も IPAT の記録も無い)")
                rc = 1
        return rc


def _cmd_strategy(args) -> int:
    """★戦略の版を一覧する(いつからいつまで、どの設定だったか)。"""
    import json as _json

    from .strategy import describe
    with _tax_conn() as conn:
        rows = conn.execute(
            "SELECT id, version, params, params_hash, mode, effective_from,"
            "       effective_to, created_at FROM strategy_versions"
            " WHERE strategy_id=%s ORDER BY version", ("flow_tan",)).fetchall()
    if not rows:
        print("戦略の版がまだありません(run-day を1度通すと作られます)")
        return 1
    if args.json:
        print(_json.dumps([{"id": r[0], "version": r[1], "params": r[2],
                            "params_hash": r[3], "mode": r[4],
                            "effective_from": r[5], "effective_to": r[6],
                            "created_at": str(r[7])} for r in rows],
                          ensure_ascii=False, indent=2))
        return 0
    for vid, ver, params, h, mode, ef, et, at in rows:
        span = f"{ef}〜{et or '現行'}"
        print(f"  #{vid} v{ver} [{mode}] {span}  {h[:16]}…")
        print(f"      {describe(params)}")
    return 0


def _cmd_settle_pending(args) -> int:
    """★払戻が届いた開催日をまとめて決済する(開催日の数日後に回す)。"""
    from .orchestrator import SettleConfig, run_settle
    dates = [d.strip() for d in str(args.dates or "").split(",") if d.strip()]
    for d in dates:
        if not (len(d) == 8 and d.isdigit()):
            print(f"--dates は YYYYMMDD のカンマ区切り: {d!r}")
            return 2
    return run_settle(SettleConfig(
        dates=dates, target=args.target, with_sync=not args.no_sync,
        within_days=args.within_days, max_dates=args.max_dates,
        poll_seconds=args.poll_seconds, dry_run=args.dry_run, job_id=args.job_id))


def _cmd_race_day(args) -> int:
    """★開催日を1本で回す。常駐の起動・再投入・停止・同期・締めまで。"""
    import json as _json

    from .orchestrator import OrchestratorConfig, run
    try:
        flow_args = _json.loads(args.flow_args) if args.flow_args else {}
    except ValueError as e:
        print(f"--flow-args が JSON ではありません: {e}")
        return 2
    if not isinstance(flow_args, dict):
        print("--flow-args は JSON オブジェクト({...})で指定してください")
        return 2
    flow_args.setdefault("date", args.date)
    return run(OrchestratorConfig(
        date=args.date, flow_args=flow_args,
        flow_target=args.flow_target, close_target=args.close_target,
        with_run_odds=not args.no_run_odds, with_netkeiba=not args.no_netkeiba,
        stop_after_minutes=args.stop_after_minutes, max_restarts=args.max_restarts,
        poll_seconds=args.poll_seconds, dry_run=args.dry_run, job_id=args.job_id))


def _cmd_agent(args) -> int:
    from .agent import run_agent
    return run_agent(args.server, interval=args.interval, concurrency=args.concurrency)


def _cmd_popups(args) -> int:
    """Windows のポップアップを見る / 許可したものだけ閉じる。

    ★JV-Link まわりのモーダルが出ると、人が消すまで sync-all が止まる。
      そこで無人運転が途切れるので、ここで面倒を見る。
    ★ただし**閉じてよいものは実物を見てからでないと決められない**。
      まず `popups list`(いま出ているもの)か `popups watch`(記録のみ)で
      title/class/exe を採り、規則を書いて enabled にしてから `--close`。
    """
    import json as _json
    from .popup_guard import (inspect_buttons, list_windows, load_rules, match,
                              suggest_rule, watch)

    rules = load_rules(args.rules)
    if args.cmd_popups == "list":
        wins = [w for w in list_windows() if w.title.strip()]
        if args.all:
            pass
        else:
            # ★既定は「規則に当たらないもの」だけ。当たるものは既に分かっている。
            wins = [w for w in wins if match(w, rules) is None]
        for w in wins:
            r = match(w, rules)
            print(f"- title={w.title!r} class={w.class_name!r} "
                  f"exe={w.exe!r} buttons={list(w.buttons)} "
                  f"規則={'(' + r.name + ')' if r else 'なし'}")
            if args.buttons or args.children:
                # ★「押した」と「選ばれた」は別。ラジオの現在の状態まで見せる。
                #   --children は同じ文言の STATIC が居ないかを見るため。
                for b in inspect_buttons(w.hwnd, all_children=args.children):
                    mark = "" if b["checked"] is None else (
                        " [選択中]" if b["checked"] else " [未選択]")
                    print(f"    · {b['text']!r} class={b['class']!r} "
                          f"({b['kind']}){mark}")
        if args.suggest:
            print("\n--- popup_rules.json の雛形(中身を確かめてから enabled を true に) ---")
            print(_json.dumps({"rules": [suggest_rule(w) for w in wins]},
                              ensure_ascii=False, indent=2))
        if not wins:
            print("(規則に当たらない窓はありません)")
        return 0

    enabled = [r for r in rules if r.enabled]
    if args.close and not enabled:
        print("★有効な規則が1件もありません。--close しても何も閉じません。")
        print(f"   規則ファイル: {args.rules or '(既定)'}")
        print("   先に `hro-ops popups list --suggest` で雛形を採ってください。")
        return 1
    watch(rules=rules, interval=args.interval, close=args.close, log_path=args.log,
          once=args.once)
    return 0


def _cmd_exec_timing(args) -> int:
    """★執行に何秒かかっているかを実測ログから出す(判断を遅らせてよいかの根拠)。

    ログは既に ops_job.log に残っている。IPAT の各相が完了時に
    "<相>: <ms>ms" を出しており、エージェントが子の標準出力を流し込んでいる。
    """
    import psycopg

    from hro_buyer.postgres import PostgresConfig

    from .exec_timing import IN_WINDOW, budget_advice, parse_log, parse_races, phase_table

    sql = ("SELECT id, kind, requested_at, log FROM ops_job "
           " WHERE requested_at >= %s AND requested_at < %s "
           "   AND log <> '' ORDER BY id")
    with psycopg.connect(PostgresConfig.from_env().conninfo) as conn:
        conn.execute("SET TIME ZONE 'Asia/Tokyo'")
        rows = conn.execute(sql, (args.d_from, args.d_to)).fetchall()

    done, partial, kinds, races = [], [], {}, []
    for _id, kind, _at, log in rows:
        races += parse_races(log or "")
        d, p = parse_log(log or "")
        if d or p:
            kinds[kind] = kinds.get(kind, 0) + 1
        done += d
        partial += p

    print(f"=== 執行の所要時間 ({args.d_from}〜{args.d_to}) ===")
    print(f"  ジョブ: {sum(kinds.values())} 本 "
          + (", ".join(f"{k}={v}" for k, v in sorted(kinds.items())) or "なし"))
    print(f"  送信: 成立 {len(done)} 件 / 途中で終わった塊 {len(partial)} 件")
    if not done:
        print("  ★測れるログがありません。live で投票した開催日を指定してください"
              "(paper/dry-run は IPAT を触らないので相のログが出ません)")
        return 1

    print(f"\n  --- 相ごと(ms) ---")
    print(f"  {'相':<14} {'窓内':>4} {'n':>5} {'p50':>8} {'p90':>8} {'p95':>8} {'max':>8}")
    for r in phase_table(done):
        print(f"  {r['phase']:<14} {'●' if r['in_window'] else '-':>4} {r['n']:>5,} "
              f"{r['p50']:>8,.0f} {r['p90']:>8,.0f} {r['p95']:>8,.0f} {r['max']:>8,.0f}")
    print(f"  ※窓内● = 締切までの持ち時間に乗る相({'/'.join(IN_WINDOW)})。"
          "preselect は判断の2分前に終わっている前提なので含めない")

    b1 = budget_advice(done, lead_seconds=args.lead_seconds,
                       deadline_lead_seconds=args.deadline_lead_seconds,
                       safety=args.safety)
    print(f"\n  --- 1送信に要る時間(窓内の相の合計。参考) ---")
    print(f"    p50 {b1['p50']/1000:.1f}s / p90 {b1['p90']/1000:.1f}s / "
          f"p95 {b1['p95']/1000:.1f}s / max {b1['max_ms']/1000:.1f}s")
    # ★予算はレース単位で見る。単勝→切替→馬単 は同じ締切に向かって順に走る。
    races = [r for r in races if r.submits or r.phase_ms]
    if races:
        b = budget_advice(races, lead_seconds=args.lead_seconds,
                          deadline_lead_seconds=args.deadline_lead_seconds,
                          safety=args.safety)
        multi = [r for r in races if r.submits >= 2]
        timed = [r for r in races if r.act_to_exec_ms is not None]
        print(f"\n  --- 1レースに要る時間(★予算はこちら) ---")
        print(f"    {len(races)} レース(うち送信2回以上 {len(multi)})")
        print(f"    投票開始〜最後の「購入する」で測れたもの {len(timed)} / {len(races)}"
              "(判断・記録・残高確認を含み、受付番号の読取は含まない)。"
              "測れないものは馬番入力〜最後の受付で代用")
        pres = [float(r.pre_ms) for r in timed if r.pre_ms is not None]
        if pres:
            from .exec_timing import percentile as _pc
            print(f"    うち投票開始〜馬番入力(判断・記録・残高確認): "
                  f"p50 {_pc(pres, .5)/1000:.1f}s / p95 {_pc(pres, .95)/1000:.1f}s / "
                  f"max {max(pres)/1000:.1f}s")
        dec = [float(r.decide_ms) for r in races if r.decide_ms is not None]
        rec = [float(r.record_ms) for r in races if r.record_ms is not None]
        if dec:
            from .exec_timing import percentile as _pc
            print(f"      判断の計算 p50 {_pc(dec, .5):.0f}ms / max {max(dec):.0f}ms、"
                  f"購入指示の記録 p50 {_pc(rec, .5):.0f}ms / max {max(rec):.0f}ms")
        print(f"    p50 {b['p50']/1000:.1f}s / p90 {b['p90']/1000:.1f}s / "
              f"p95 {b['p95']/1000:.1f}s / max {b['max_ms']/1000:.1f}s")
        worst = sorted(races, key=lambda r: -r.need())[:5]
        print("    遅かったレース: " + ", ".join(
            f"{r.race_id}({r.need()/1000:.1f}s,送信{r.submits})" for r in worst))
    else:
        b = b1
        print("  ★レースの区切り(「画面を先に進めます」)がログに無いため、1送信で判断します")
    print(f"\n  --- いまの設定 ---")
    print(f"    発注開始 発走-{args.lead_seconds}s / 締切 発走-{args.deadline_lead_seconds}s "
          f"→ 持ち時間 {b['have_ms']/1000:.1f}s")
    print(f"    p{b['safety']*100:.0f} で要る時間 {b['need_ms']/1000:.1f}s "
          f"→ 余り {b['slack_ms']/1000:+.1f}s")
    if b["slack_ms"] < 0:
        print(f"    ★足りていません。発注開始を**早める**(--lead-seconds を"
              f" {b['suggested_lead_seconds']} 以上に)")
    else:
        print(f"    → 発注開始を 発走-{b['suggested_lead_seconds']}s まで遅らせられます"
              f"(いまより {args.lead_seconds - b['suggested_lead_seconds']}s 遅い)")
    print("\n  ★基準は中央値ではなく上側の分位。投票は«たいてい間に合う»では駄目で、"
          "間に合わなかった日はそのレースを丸ごと落とす")
    # ★「途中で終わった塊」を一括りにしない。session_check だけの塊(窓内 0ms)は
    #   無害で、数が多いのが普通。**投票を始めたのに receipt に届かなかった塊**
    #   だけが本当の失敗で、そちらは窓を食う。混ぜると件数に驚くだけで読めない。
    real = [x for x in partial if x.total() > 0]
    print(f"  ※相のログだけの塊 {len(partial) - len(real)} 件は session_check 等で、"
          "窓内 0ms(無害)")
    if real:
        xs = [x.total() for x in real]
        print(f"  ★投票を始めたのに receipt に届かなかった塊が {len(real)} 件 "
              f"(p50 {xs and sorted(xs)[len(xs)//2]/1000:.1f}s / max {max(xs)/1000:.1f}s)。"
              "失敗した投票も窓を食う。これを無視すると都合の良い分布になる")
    print("  ★「投票開始〜最後の購入する」で測れたレースは、信号の計算と DB 往復も含む。"
          "測れなかったレース(2026-12-01 より前のログで待機行が無い等)は **IPAT の操作だけ**で、"
          "信号の計算と DB 往復はこの前に在り、入っていない")
    return 0


def main(argv: list[str] | None = None) -> int:
    _load_env()
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    parser = argparse.ArgumentParser(
        prog="hro-ops", description="開催日ランナー(paper=記録のみ / live=IPAT 実投票は多重ゲート)")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_run = sub.add_parser("run-day", help="当日全レースを T-lead に paper 発注(常駐)")
    _add_common(p_run)
    p_run.add_argument("--no-wait", action="store_true",
                       help="待機せず残りレースを即処理(当日途中起動/検証用)")
    p_run.set_defaults(func=_cmd_run_day)

    p_fd = sub.add_parser("flow-debug", help="flow の発注が出ない理由を切り分ける(発注しない)")
    p_fd.add_argument("--race-id", required=True, help="16桁 YYYYMMDDJJKKNNRR")
    p_fd.add_argument("--flow-threshold", type=float, default=0.0)
    p_fd.add_argument("--flow-lead-seconds", type=int, default=60)
    p_fd.add_argument("--flow-minutes", type=int, default=6)
    p_fd.add_argument("--flow-source", choices=("ts", "sokuho", "netkeiba"), default="ts")
    p_fd.add_argument("--max-odds", type=float, default=None)
    p_fd.set_defaults(func=_cmd_flow_debug)

    p_fc = sub.add_parser("flow-coverage",
                          help="直前オッズが締切に間に合って取れているかを開催日単位で確認")
    p_fc.add_argument("--date", default=None, help="YYYYMMDD(既定 当日)")
    p_fc.add_argument("--flow-lead-seconds", type=int, default=60)
    p_fc.add_argument("--flow-minutes", type=int, default=6)
    p_fc.set_defaults(func=_cmd_flow_coverage)

    p_ls = sub.add_parser("flow-lead-scan",
                          help="決定時点を早めても信号が保たれるかを測る(締切前に買えるか)")
    p_ls.add_argument("--date", default=None, help="YYYYMMDD(既定 当日)")
    p_ls.add_argument("--leads", default="60,75,90,120,180", help="試す決定時点(秒)をカンマ区切り")
    p_ls.add_argument("--flow-minutes", type=int, default=6)
    p_ls.add_argument("--flow-threshold", type=float, default=0.2802)
    p_ls.add_argument("--flow-source", choices=("ts", "sokuho", "netkeiba"), default="sokuho",
                      help="早い時点を測る側。速報(10秒ポーリング)なら締切前の任意時刻が取れる")
    p_ls.add_argument("--ref-source", choices=("ts", "sokuho", "netkeiba"), default="ts",
                      help="基準の側(検証で使った公式時系列)")
    p_ls.add_argument("--ref-lead", type=int, default=60, help="基準の決定時点(秒)")
    p_ls.set_defaults(func=_cmd_flow_lead_scan)

    p_us = sub.add_parser("flow-usable",
                          help="締切直前に判断するとき手元にある最新オッズが何秒前のものかを測る")
    p_us.add_argument("--date", default=None, help="YYYYMMDD(既定 当日)")
    p_us.add_argument("--deadline-seconds", type=int, default=60,
                      help="発売締切=発走−これ秒(実測60)")
    p_us.add_argument("--margin-seconds", type=int, default=10,
                      help="締切のこれ秒前に判断する(投票所要は実測2秒程度)")
    p_us.add_argument("--flow-source", choices=("ts", "sokuho", "netkeiba"), default="sokuho")
    p_us.set_defaults(func=_cmd_flow_usable)

    p_th = sub.add_parser("flow-threshold",
                          help="使う設定(信号源・決定時点)と同じ条件で絶対閾値を取り直す")
    p_th.add_argument("--from", dest="d_from", required=True, help="YYYYMMDD")
    p_th.add_argument("--to", dest="d_to", required=True, help="YYYYMMDD")
    p_th.add_argument("--quantile", type=float, default=0.95)
    # ★本番(エージェント/管理画面)と同じ既定にする: sokuho / 決定 T-120 / 起点6分。
    #   このコマンドは**本番へ渡す閾値を作る**ので、比べる相手は FlowConfig(研究用の
    #   ts@T-60)ではなく agent._flow_day_params の既定。2026-11-03 に «live = T-60» と
    #   取り違えて 60 に変えてしまい、11-07 に 120 へ戻した。
    #   閾値の尺度は決定時点で変わる(T-120 と T-60 で 2.29倍)ので、ずれると事故る。
    p_th.add_argument("--flow-lead-seconds", type=int, default=120)
    p_th.add_argument("--leads", default=None,
                      help="複数のリードをまとめて取る(カンマ区切り, 例 120,180,240)。"
                           "配信遅れで決定時点がレースごとに変わるため、リード別に閾値が要る")
    p_th.add_argument("--flow-minutes", type=int, default=6)
    p_th.add_argument("--flow-source", choices=("ts", "sokuho", "netkeiba"), default="sokuho")
    p_th.add_argument("--bet-type", choices=("fuku", "tan", "umatan"), default="fuku",
                      help="★買う券種。複勝なら複勝オッズ(JV-Link 速報)が必須になり、"
                           "速報が止まっていたレースを丸ごと除外する。単勝/馬単を買うなら "
                           "tan を指定すること(本番と母集団を揃える)")
    p_th.add_argument("--min-ninki", type=int, default=0,
                      help="人気の下限(例 7)。買う側で絞るなら**ここでも同じ値**を指定する"
                           "(指定しないと全馬の分位になり、選別率が想定から外れる)")
    p_th.add_argument("--max-ninki", type=int, default=0)
    p_th.add_argument("--min-horses", type=int, default=0,
                      help="出走頭数の下限(複勝は8頭以上で3着まで)")
    p_th.add_argument("--min-tan-odds", type=float, default=0.0)
    p_th.add_argument("--max-tan-odds", type=float, default=0.0)
    p_th.add_argument("--normalize", action="store_true",
                      help="そのレースの値動き総量で割る(S/N比にする)。★尺度が変わるので"
                           "閾値も必ずこれ付きで取り直すこと")
    p_th.set_defaults(func=_cmd_flow_threshold)

    p_bt = sub.add_parser("flow-backtest",
                          help="flow_tan(複勝)の期間回収率。モデルも候補CSVも使わない")
    p_bt.add_argument("--from", dest="d_from", required=True, help="YYYYMMDD")
    p_bt.add_argument("--to", dest="d_to", required=True, help="YYYYMMDD")
    p_bt.add_argument("--flow-threshold", type=float, default=0.0,
                      help="この設定で閾値を取り直した値を渡すこと(--quantile 使用時は無視)")
    p_bt.add_argument("--score", choices=("flow", "tstat"), default="flow",
                      help="★tstat = flow を**その馬の票の薄さ**で割る(t統計量)。"
                           "人気薄が動きやすいのは情報とは限らず、票が薄くて揺れている"
                           "だけでもそうなる。確定票数(nl_h1)を使うので検証専用")
    p_bt.add_argument("--quantile", type=float, default=None,
                      help="絶対閾値の代わりに、帯で絞った後の母集団のこの分位で切る"
                           "(例 0.95 = 上位5%%)。★尺度の違うスコアを比べるときに使う。"
                           "出た閾値を次の窓へ渡すこと")
    # ★既定は FlowConfig と揃える。ここだけ 360/11 になっていて、
    #   «検証は起点11分、本番は起点6分» という別物を比べていた(2026-11-03 発覚)。
    #   既定がずれていると、明示し忘れた1回が黙って別の設定になる。
    p_bt.add_argument("--flow-lead-seconds", type=int, default=60)
    p_bt.add_argument("--flow-minutes", type=int, default=6)
    p_bt.add_argument("--flow-source", choices=("ts", "sokuho", "netkeiba"), default="ts")
    p_bt.add_argument("--max-odds", type=float, default=None, help="単勝オッズ上限(既定 無し)")
    p_bt.add_argument("--min-tan-odds", type=float, default=0.0,
                      help="決定時点の単勝オッズ下限。回収率が帯で大きく違う")
    p_bt.add_argument("--max-tan-odds", type=float, default=0.0, help="同 上限")
    p_bt.add_argument("--min-ninki", type=int, default=0,
                      help="決定時点の単勝人気の下限(オッズ順から導出)")
    p_bt.add_argument("--max-ninki", type=int, default=0, help="同 上限")
    p_bt.add_argument("--bet-type", choices=("fuku", "tan"), default="fuku",
                      help="買う券種。エッジは中穴に集中しているので単勝の方が"
                           "効率が良い可能性がある")
    p_bt.add_argument("--amount", type=int, default=100)
    p_bt.add_argument("--min-horses", type=int, default=0,
                      help="出走頭数の下限。★複勝は8頭以上で3着まで/5〜7頭は2着まで")
    p_bt.add_argument("--normalize", action="store_true",
                      help="そのレースの値動き総量で割る(S/N比にする)")
    p_bt.add_argument("--min-nsig", type=int, default=0,
                      help="★同一レースで閾値を超えた頭数の下限。これ未満はレースごと"
                           "見送る(2 で「1頭だけ動いたレース」を外す)。"
                           "値動き総量と交絡しうるので --axes nsig,move で一緒に見ること")
    p_bt.add_argument("--record", metavar="LABEL",
                      help="★この検証を strategy_backtests に記録する"
                           "(戦略書の⑧に載る)。見出しを指定")
    p_bt.add_argument("--record-note", help="--record に添える補足")
    p_bt.add_argument("--show-bets", action="store_true",
                      help="購入を1点ずつ表示する(本数が少ない日の目視確認用)")
    p_bt.set_defaults(func=_cmd_flow_backtest)

    p_pk = sub.add_parser("flow-picks",
                          help="その日の設定で**何を買っていたか**を一覧(払戻不要)")
    p_pk.add_argument("--date", required=True)
    p_pk.add_argument("--flow-source", choices=("ts", "sokuho", "netkeiba"), default="netkeiba")
    p_pk.add_argument("--flow-lead-seconds", type=int, default=80)
    p_pk.add_argument("--flow-minutes", type=int, default=6)
    p_pk.add_argument("--flow-threshold", type=float, default=0.0)
    p_pk.add_argument("--flow-thresholds", default=None, help='例 \'{"80": 0.1533}\'')
    p_pk.add_argument("--bet-type", choices=("fuku", "tan"), default="fuku")
    p_pk.add_argument("--min-ninki", type=int, default=0)
    p_pk.add_argument("--max-ninki", type=int, default=0)
    p_pk.add_argument("--amount", type=int, default=100)
    p_pk.set_defaults(func=_cmd_flow_picks)

    p_pf = sub.add_parser("preflight",
                          help="★開催日の朝に、発注に必要な条件が揃っているかを確認")
    p_pf.add_argument("--date", required=True, help="YYYYMMDD")
    p_pf.add_argument("--flow-source", choices=("ts", "sokuho", "netkeiba"),
                      default="netkeiba")
    p_pf.add_argument("--flow-lead-seconds", type=int, default=75)
    p_pf.add_argument("--flow-minutes", type=int, default=6)
    p_pf.add_argument("--flow-thresholds", default=None,
                      help='例 \'{"75": 0.1533}\'')
    p_pf.add_argument("--deadline-lead-seconds", type=int, default=60)
    p_pf.add_argument("--act-before-deadline-seconds", type=int, default=10)
    p_pf.set_defaults(func=_cmd_preflight)

    p_cb = sub.add_parser("flow-combo",
                          help="flow の候補から組を作って組み合わせ券を評価"
                               "(ワイド/馬連/三連複/馬単/三連単)")
    p_cb.add_argument("--from", dest="d_from", required=True)
    p_cb.add_argument("--to", dest="d_to", required=True)
    p_cb.add_argument("--flow-threshold", type=float, required=True)
    p_cb.add_argument("--flow-source", choices=("ts", "sokuho", "netkeiba"), default="ts")
    p_cb.add_argument("--flow-lead-seconds", type=int, default=60)
    p_cb.add_argument("--flow-minutes", type=int, default=6)
    p_cb.add_argument("--bets", default="wide,umaren,sanrenfuku",
                      help="wide,umaren,sanrenfuku,umatan,sanrentan。"
                           "★umatan/sanrentan は**軸を1着に固定**する"
                           "(flow_tan は単勝1.70/複勝1.28で、勝つことの予測力が強い)")
    p_cb.add_argument("--max-combos", type=int, default=3,
                      help="1レースで買う組の上限(スコア上位から)")
    p_cb.add_argument("--min-ninki", default="0",
                      help="軸の人気下限。カンマ区切りでまとめて振れる(例 0,4,6,7)。"
                           "★単勝/複勝で決めた7を組み合わせ券に当てる理由は無い")
    p_cb.add_argument("--max-ninki", type=int, default=0)
    p_cb.add_argument("--mode", choices=("partners", "all"), default="partners",
                      help="partners=軸(候補)×相手(人気上位) / all=候補どうし。"
                           "★all は両方が候補であることを要求するので対象レースが激減する")
    p_cb.add_argument("--partners", type=int, default=3,
                      help="相手に使う頭数")
    p_cb.add_argument("--partner-by", choices=("ninki", "flow"), default="ninki",
                      help="相手の選び方。ninki=人気上位(市場の最終評価) / "
                           "flow=flow上位(閾値は問わない)。"
                           "★軸は『勝つ馬』を当てるが、相手に要るのは『2着に来る確率』。"
                           "どちらが良いかはデータに決めさせる")
    p_cb.add_argument("--amount", type=int, default=100)
    p_cb.add_argument("--record", metavar="LABEL",
                      help="★この検証を strategy_backtests に記録する"
                           "(戦略書の⑧に載る)。見出しを指定")
    p_cb.add_argument("--record-note", help="--record に添える補足")
    p_cb.set_defaults(func=_cmd_flow_combo)

    p_sw = sub.add_parser("flow-sweep",
                          help="★閾値を下げて本数を増やし、確信度が上がるかを見る")
    p_sw.add_argument("--from", dest="d_from", required=True)
    p_sw.add_argument("--to", dest="d_to", required=True)
    p_sw.add_argument("--flow-source", choices=("ts", "sokuho", "netkeiba"), default="ts")
    p_sw.add_argument("--flow-lead-seconds", type=int, default=60)
    p_sw.add_argument("--flow-minutes", type=int, default=6)
    p_sw.add_argument("--quantiles", default="0.95,0.90,0.85,0.80,0.70")
    p_sw.add_argument("--min-ninki", type=int, default=0)
    p_sw.add_argument("--max-ninki", type=int, default=0)
    p_sw.add_argument("--bet-type", choices=("fuku", "tan"), default="fuku")
    p_sw.add_argument("--normalize", action="store_true",
                      help="そのレースの値動き総量で割る(S/N比)。人気帯とは独立した軸")
    p_sw.add_argument("--amount", type=int, default=100)
    p_sw.set_defaults(func=_cmd_flow_sweep)

    p_fm = sub.add_parser("flow-model",
                          help="★flow を特徴量にしてモデルに選ばせる(軸探索込み)")
    p_fm.add_argument("--train-from", required=True)
    p_fm.add_argument("--train-to", required=True)
    p_fm.add_argument("--test-from", required=True)
    p_fm.add_argument("--test-to", required=True)
    p_fm.add_argument("--flow-source", choices=("ts", "sokuho"), default="ts")
    p_fm.add_argument("--lead-seconds", type=int, default=60)
    p_fm.add_argument("--flow-minutes", type=int, default=6)
    p_fm.add_argument("--quantile", type=float, default=0.95)
    p_fm.add_argument("--num-leaves", type=int, default=15)
    p_fm.add_argument("--n-estimators", type=int, default=300)
    p_fm.add_argument("--min-child-samples", type=int, default=200)
    p_fm.add_argument("--amount", type=int, default=100)
    p_fm.add_argument("--target", choices=("return", "hit", "rank"), default="return",
                      help="return=純収益の回帰 / hit=複勝圏内の分類 / "
                           "rank=レース内の順位学習(flow と同じ土俵)")
    p_fm.add_argument("--top-per-race", type=int, default=1,
                      help="target=rank のとき、レース内で何頭買うか")
    p_fm.add_argument("--winsor", type=float, default=10.0,
                      help="純収益の刈り込み上限(裾の数件に引きずられないように)")
    p_fm.add_argument("--no-market-offset", action="store_true",
                      help="市場をオフセットに置かない(比較用。これだと市場の再現を学ぶ)")
    p_fm.set_defaults(func=_cmd_flow_model)

    p_fs = sub.add_parser("flow-slice",
                          help="★flow のエッジがどの帯に偏っているかを見る")
    p_fs.add_argument("--from", dest="d_from", required=True)
    p_fs.add_argument("--to", dest="d_to", required=True)
    p_fs.add_argument("--flow-threshold", type=float, required=True)
    p_fs.add_argument("--flow-lead-seconds", type=int, default=60)
    p_fs.add_argument("--flow-minutes", type=int, default=6)
    p_fs.add_argument("--flow-source", choices=("ts", "sokuho", "netkeiba"), default="ts")
    p_fs.add_argument("--axes", default="tan,zogen,ninki,track",
                      help="軸(カンマ区切り): tan,fuku,n,jyo,month,lead,score,"
                           "zogen(馬体重増減),ninki(人気),waku(枠),kyori,track(芝ダ),"
                           "nsig(同一レースで閾値を超えた頭数),toponly(レース最高スコアか),"
                           "move(そのレースの値動き総量),raceno,gradecd,"
                           "jc(騎手変更),cc(コース変更),we(天候馬場変更),"
                           "chokyo(坂路4Fのレース内順位),"
                           "fav(1番人気の単勝オッズ),favflow(1番人気自身の終盤フロー),"
                           "climb(起点からの人気上昇段数),tan0(起点時点の単勝オッズ)")
    # ★ハンドラは getattr で読む作りだったが、パーサに無いので常に既定値
    #   (複勝・絞り無し)に落ちていた。**運用している条件をスライスできない**
    #   という、flow-threshold と同じ母集団ずれ(2026-10-05 発覚)。
    p_fs.add_argument("--bet-type", choices=("fuku", "tan"), default="fuku")
    p_fs.add_argument("--min-ninki", type=int, default=0,
                      help="人気の下限(運用と同じ値を入れること。単勝は 7)")
    p_fs.add_argument("--max-ninki", type=int, default=0)
    p_fs.add_argument("--min-horses", type=int, default=0)
    p_fs.add_argument("--normalize", action="store_true")
    p_fs.add_argument("--score", choices=("flow", "tstat"), default="flow",
                      help="★tstat = flow を票の薄さで割る(t統計量)。検証専用")
    p_fs.add_argument("--min-nsig", type=int, default=0,
                      help="同一レースで閾値を超えた頭数の下限(2 で「1頭だけ」を外す)")
    p_fs.add_argument("--min-bets", type=int, default=30, help="CI を出す最低本数")
    p_fs.add_argument("--min-tan-odds", type=float, default=0.0)
    p_fs.add_argument("--max-tan-odds", type=float, default=0.0)
    p_fs.add_argument("--amount", type=int, default=100)
    p_fs.set_defaults(func=_cmd_flow_slice)

    p_la = sub.add_parser("live-audit",
                          help="★本番の判断を今のデータで計算し直し、食い違いと運の範囲かを見る")
    p_la.add_argument("--from", dest="d_from", required=True)
    p_la.add_argument("--to", dest="d_to", required=True)
    p_la.add_argument("--show", type=int, default=10, help="食い違いの明細を出す件数")
    p_la.set_defaults(func=_cmd_live_audit)

    p_fd2 = sub.add_parser("flow-decompose",
                           help="★flow の利益が DM由来か残差由来かを分解して測る")
    p_fd2.add_argument("--from", dest="d_from", required=True)
    p_fd2.add_argument("--to", dest="d_to", required=True)
    p_fd2.add_argument("--flow-source", choices=("ts", "sokuho"), default="ts")
    p_fd2.add_argument("--lead-seconds", type=int, default=60)
    p_fd2.add_argument("--flow-minutes", type=int, default=6)
    p_fd2.add_argument("--quantile", type=float, default=0.95)
    p_fd2.add_argument("--amount", type=int, default=100)
    p_fd2.set_defaults(func=_cmd_flow_decompose)

    p_me = sub.add_parser("mining-eval",
                          help="JRA-VAN の DM/TM 予想を評価(着順を当てるか/フローを説明するか)")
    p_me.add_argument("--from", dest="d_from", required=True)
    p_me.add_argument("--to", dest="d_to", required=True)
    p_me.add_argument("--flow-source", choices=("ts", "sokuho"), default="ts")
    p_me.add_argument("--lead-seconds", type=int, default=60)
    p_me.add_argument("--flow-minutes", type=int, default=6)
    p_me.add_argument("--amount", type=int, default=100)
    p_me.set_defaults(func=_cmd_mining_eval)

    p_fh = sub.add_parser("flow-horizons",
                          help="★同一レースでホライズン別＋組み合わせを比較する")
    p_fh.add_argument("--from", dest="d_from", required=True)
    p_fh.add_argument("--to", dest="d_to", required=True)
    p_fh.add_argument("--flow-source", choices=("ts", "sokuho", "netkeiba"), default="ts")
    p_fh.add_argument("--lead-seconds", type=int, default=60, help="決定時点(発走-これ秒)")
    p_fh.add_argument("--origins", default="120,180,360,600,900",
                      help="起点(発走-これ秒)をカンマ区切りで。ts は発走近傍が 0/60/360 秒"
                           "しか無いので 120/180 は 360 に落ちる点に注意")
    p_fh.add_argument("--quantile", type=float, default=0.95)
    p_fh.add_argument("--amount", type=int, default=100)
    p_fh.set_defaults(func=_cmd_flow_horizons)

    p_mv = sub.add_parser("money-vs-flow",
                          help="★同一レースで馬連の板と単勝シェアを比べる")
    p_mv.add_argument("--from", dest="d_from", required=True)
    p_mv.add_argument("--to", dest="d_to", required=True)
    p_mv.add_argument("--pool", choices=tuple(_MONEY_POOLS), default="umaren")
    p_mv.add_argument("--weight", choices=("money", "share"), default="share")
    p_mv.add_argument("--flow-source", choices=("ts", "sokuho", "netkeiba"), default="ts")
    p_mv.add_argument("--lead-seconds", type=int, default=60)
    p_mv.add_argument("--flow-minutes", type=int, default=6)
    p_mv.add_argument("--min-pool-growth", type=float, default=0.005)
    p_mv.add_argument("--quantile", type=float, default=0.95)
    p_mv.add_argument("--amount", type=int, default=100)
    p_mv.set_defaults(func=_cmd_money_vs_flow)

    p_mg = sub.add_parser("money-grid",
                          help="発走直前のスナップショット格子(どのリードが測れるか)")
    p_mg.add_argument("--from", dest="d_from", required=True)
    p_mg.add_argument("--to", dest="d_to", required=True)
    p_mg.add_argument("--pool", choices=tuple(_MONEY_POOLS), default="umaren")
    p_mg.add_argument("--max-lead", type=int, default=900)
    p_mg.set_defaults(func=_cmd_money_grid)

    p_mt = sub.add_parser("money-threshold",
                          help="late money(金額フロー)の絶対閾値を取る")
    p_mb = sub.add_parser("money-backtest",
                          help="late money で複勝を買った場合の期間回収率")
    for q in (p_mt, p_mb):
        q.add_argument("--from", dest="d_from", required=True, help="YYYYMMDD")
        q.add_argument("--to", dest="d_to", required=True, help="YYYYMMDD")
        q.add_argument("--pool", choices=tuple(_MONEY_POOLS), default="umaren",
                       help="金の動きを読むプール。umaren=ts_o2(0B42で過去分あり)")
        q.add_argument("--lead-seconds", type=int, default=60)
        q.add_argument("--flow-minutes", type=int, default=6)
        q.add_argument("--weight", choices=("money", "share"), default="money",
                       help="money=入ってきた金額の配分(票数が要る) / "
                            "share=シェアの変化(オッズだけで計算でき netkeiba から取れる)")
        q.add_argument("--min-pool-growth", type=float, default=0.005,
                       help="窓の間にプールがこの割合以上増えたレースだけ使う"
                            "(増えていない窓の ΔM は雑音)")
    p_mt.add_argument("--quantile", type=float, default=0.95)
    p_mt.set_defaults(func=_cmd_money_threshold)
    p_mb.add_argument("--threshold", type=float, required=True,
                      help="この設定で money-threshold を取り直した値を渡すこと")
    p_mb.add_argument("--amount", type=int, default=100)
    p_mb.add_argument("--show-bets", action="store_true")
    p_mb.set_defaults(func=_cmd_money_backtest)

    p_nk = sub.add_parser("netkeiba-compare",
                          help="netkeiba と公式速報を突き合わせ、秒単位の動きが本物か見る")
    p_nk.add_argument("--date", required=True, help="YYYYMMDD")
    p_nk.set_defaults(func=_cmd_netkeiba_compare)

    p_list = sub.add_parser("list", help="当日レースと締切を一覧(発注しない)")
    _add_common(p_list)
    p_list.set_defaults(func=_cmd_list)

    p_once = sub.add_parser("once", help="1レースを今すぐ判断→paper(待機しない)")
    _add_common(p_once)
    p_once.add_argument("--race", nargs=6, required=True,
                        metavar=("YEAR", "MONTHDAY", "JYO", "KAIJI", "NICHIJI", "RACENUM"))
    p_once.set_defaults(func=_cmd_once)

    p_rd = sub.add_parser("race-day",
                          help="★開催日を1ジョブで回す(常駐の起動/再投入/停止→同期→締め)")
    p_rd.add_argument("--date", required=True)
    p_rd.add_argument("--flow-args", default="",
                      help="flow_day ジョブに渡す設定(JSON)。admin の flow 設定そのまま")
    p_rd.add_argument("--flow-target", choices=("vm", "windows"), default="windows",
                      help="IPAT を叩く機。二者択一(両方で走らせない)")
    p_rd.add_argument("--close-target", choices=("windows",), default="windows",
                      help="締めを走らせる機。IPAT のレシピと認証情報が在る Windows 固定")
    p_rd.add_argument("--no-run-odds", action="store_true",
                      help="速報オッズ(JV-Link)を起こさない(既に別経路で回している時)")
    p_rd.add_argument("--no-netkeiba", action="store_true", help="netkeiba を起こさない")
    p_rd.add_argument("--stop-after-minutes", type=int, default=3,
                      help="最終発走 + これ分 で常駐を止める(既定3)")
    p_rd.add_argument("--max-restarts", type=int, default=3,
                      help="常駐1本あたりの再投入上限(既定3)")
    p_rd.add_argument("--poll-seconds", type=float, default=20.0)
    p_rd.add_argument("--job-id", type=int, default=None,
                      help="自分の ops_job.id(agent が渡す)。子ジョブの親として記録する")
    p_rd.add_argument("--dry-run", action="store_true",
                      help="計画と停止時刻だけ出して終わる(ジョブを投入しない)")
    p_rd.set_defaults(func=_cmd_race_day)

    p_dec = sub.add_parser("decisions",
                           help="★購入指示ごとの判断根拠を読み出す(なぜ買った/買わなかった)")
    p_dec.add_argument("--date", required=True, help="開催日 YYYYMMDD(budget_key)")
    p_dec.add_argument("--race", help="レースID(16桁)で絞る")
    p_dec.add_argument("--all", action="store_true",
                       help="却下(買わなかった馬・見送ったレース)と通過した規則も出す")
    p_dec.add_argument("--json", action="store_true", help="そのまま JSON で出す")
    p_dec.set_defaults(func=_cmd_decisions)

    p_wc = sub.add_parser("win-check",
                          help="★Windows 機(JV-Link/IPAT/DB/時計/エージェント)の確認")
    p_wc.add_argument("--skip-jvlink", action="store_true",
                      help="JV-Link の確認を飛ばす(開催中は run_odds が握っているため)")
    p_wc.set_defaults(func=_cmd_win_check)

    p_ev = sub.add_parser("evidence",
                          help="★記録した机上検証を一覧(戦略書の⑧に載るもの)")
    p_ev.add_argument("--all", action="store_true", help="取り下げたものも出す")
    p_ev.add_argument("--verbose", action="store_true", help="実行コマンドも出す")
    p_ev.add_argument("--supersede", type=int, metavar="ID",
                      help="その検証を取り下げる(消さずに印を付ける)")
    p_ev.add_argument("--note", help="--supersede の理由")
    p_ev.set_defaults(func=_cmd_evidence)

    p_spec = sub.add_parser("strategy-spec",
                            help="★戦略書(仕様)。下書きを作り、編集し、確定する")
    p_spec.add_argument("--version", type=int, help="版(省略で live の現行版)")
    p_spec.add_argument("--show", action="store_true", help="いまの内容を出す")
    p_spec.add_argument("--out", help="--show の書き出し先(.md)")
    p_spec.add_argument("--edit", metavar="FILE", help="編集した .md を下書きに反映")
    p_spec.add_argument("--publish", action="store_true",
                        help="下書きを確定する(以後変更できません)")
    p_spec.add_argument("--discard", action="store_true", help="下書きを破棄する")
    p_spec.add_argument("--by", help="確定した人")
    p_spec.set_defaults(func=_cmd_strategy_spec)

    p_note = sub.add_parser("strategy-note",
                            help="★戦略書のうち人が書く節を登録(目的・検証など)")
    p_note.add_argument("--section", required=True,
                        choices=("purpose", "scope", "model", "evidence", "execution"))
    p_note.add_argument("--body-file", help="本文の .md")
    p_note.add_argument("--body", help="本文(短いとき)")
    p_note.add_argument("--version", type=int,
                        help="この版だけに効かせる(省略すると全版共通)")
    p_note.add_argument("--by", help="記載者")
    p_note.set_defaults(func=_cmd_strategy_note)

    p_chg = sub.add_parser("strategy-change",
                           help="★版の改訂理由と承認を記録(⑩変更管理)")
    p_chg.add_argument("--version", type=int, required=True)
    p_chg.add_argument("--reason", help="改訂理由")
    p_chg.add_argument("--approved-by", help="承認者")
    p_chg.set_defaults(func=_cmd_strategy_change)

    p_doc = sub.add_parser("strategy-doc",
                           help="★運用報告書を生成(購入額・回収率・網羅性。"
                                "戦略の仕様は strategy-spec)")
    p_doc.add_argument("--year", required=True)
    p_doc.add_argument("--out", help="書き出し先(.md)")
    p_doc.add_argument("--save", action="store_true",
                       help="DB(strategy_documents)へ保存し、admin から見られるようにする")
    p_doc.set_defaults(func=_cmd_strategy_doc)

    p_cov = sub.add_parser("coverage",
                           help="★網羅性(全レースに規則を当てた記録)を見る")
    g = p_cov.add_mutually_exclusive_group(required=True)
    g.add_argument("--date", help="開催日 YYYYMMDD")
    g.add_argument("--year", help="年 YYYY")
    p_cov.add_argument("--gaps", action="store_true",
                       help="規則を当てられなかったレースを列挙する")
    p_cov.set_defaults(func=_cmd_coverage)

    p_tr = sub.add_parser("tax-report", help="★年次の税務集計(live のみ・暦年)")
    p_tr.add_argument("--year", required=True)
    p_tr.add_argument("--json", action="store_true")
    p_tr.set_defaults(func=_cmd_tax_report)

    p_seal = sub.add_parser("tax-seal",
                            help="★その日の記録を封印する(ハッシュ鎖)。締めの後に")
    p_seal.add_argument("--date", help="開催日 YYYYMMDD(カンマ区切りで複数可)")
    p_seal.add_argument("--verify", action="store_true",
                        help="封印せず、鎖が壊れていないかだけ検証する")
    p_seal.add_argument("--force", action="store_true",
                        help="内容が同じでも新しい環を足す")
    p_seal.add_argument("--no-coverage", action="store_true",
                        help="網羅性の記録を作り直さない(封印だけやり直すとき)")
    p_seal.set_defaults(func=_cmd_tax_seal)

    p_sv = sub.add_parser("strategy",
                          help="★戦略の版を一覧(いつからいつまで、どの設定だったか)")
    p_sv.add_argument("--json", action="store_true")
    p_sv.set_defaults(func=_cmd_strategy)

    p_sp = sub.add_parser("settle-pending",
                          help="★払戻が届いた開催日をまとめて決済(開催の3〜5日後に回す)")
    p_sp.add_argument("--dates", default="",
                      help="YYYYMMDD のカンマ区切り。省略すると決済待ちの日を自分で探す")
    p_sp.add_argument("--target", choices=("vm", "windows"), default="vm",
                      help="決済を走らせる機(DB しか触らない)")
    p_sp.add_argument("--no-sync", action="store_true",
                      help="先の JV-Data 同期をしない(もう同期済みのとき)")
    p_sp.add_argument("--within-days", type=int, default=28,
                      help="決済待ちの開催日を何日さかのぼって探すか(既定28)")
    p_sp.add_argument("--max-dates", type=int, default=10)
    p_sp.add_argument("--poll-seconds", type=float, default=30.0)
    p_sp.add_argument("--job-id", type=int, default=None,
                      help="自分の ops_job.id(agent が渡す)")
    p_sp.add_argument("--dry-run", action="store_true",
                      help="何を決済するかだけ出して終わる(ジョブを投入しない)")
    p_sp.set_defaults(func=_cmd_settle_pending)

    p_pop = sub.add_parser("popups",
                           help="★Windows のポップアップを見張る(JV-Link のモーダルで無人運転が止まるため)")
    sub_pop = p_pop.add_subparsers(dest="cmd_popups", required=True)
    p_pl = sub_pop.add_parser("list", help="いま出ている窓を一覧(規則を書くための採取)")
    p_pl.add_argument("--all", action="store_true", help="規則に当たる窓も出す")
    p_pl.add_argument("--buttons", action="store_true",
                      help="★各ボタンの種類と選択状態まで出す(ラジオがどれか見る)")
    p_pl.add_argument("--children", action="store_true",
                      help="ボタン以外の子も出す(同じ文言の STATIC が居ないか確認)")
    p_pl.add_argument("--suggest", action="store_true",
                      help="popup_rules.json の雛形を出す(enabled は false のまま)")
    p_pw = sub_pop.add_parser("watch", help="新しく出た窓を記録しつづける(既定は閉じない)")
    p_pw.add_argument("--close", action="store_true",
                      help="★規則に当たったものを実際に閉じる。先に記録で中身を確かめること")
    p_pw.add_argument("--interval", type=float, default=3.0, help="確認周期(秒)")
    p_pw.add_argument("--log", default="", help="記録を追記するファイル")
    p_pw.add_argument("--once", action="store_true",
                      help="1周だけ見て終わる(いま出ている窓を片付けたい時)")
    for _p in (p_pl, p_pw):
        _p.add_argument("--rules", default="",
                        help="規則ファイル(既定: $HRO_HOME/hro-operations/popup_rules.json)")
    p_pop.set_defaults(func=_cmd_popups)

    p_et = sub.add_parser("exec-timing",
                          help="★執行の所要時間を実測ログから出す(判断を遅らせてよいか)")
    p_et.add_argument("--from", dest="d_from", required=True, help="YYYYMMDD")
    p_et.add_argument("--to", dest="d_to", required=True, help="YYYYMMDD(この日を含まない)")
    p_et.add_argument("--lead-seconds", type=int, default=90,
                      help="いまの発注開始(発走-これ秒)")
    p_et.add_argument("--deadline-lead-seconds", type=int, default=60,
                      help="締切(発走-これ秒)。実測では発走の1分前")
    p_et.add_argument("--safety", type=float, default=0.99,
                      help="この分位で間に合う前提にする(既定 0.99)")
    p_et.set_defaults(func=_cmd_exec_timing)

    p_agent = sub.add_parser("agent", help="ops_jobキューを処理する常駐エージェント(admin画面から実行される)")
    p_agent.add_argument("--server", required=True, choices=("vm", "windows"),
                         help="このサーバの役割(vm=特徴/day-runner/決済, windows=JV-Link sync/odds)")
    p_agent.add_argument("--interval", type=float, default=5.0, help="キュー確認周期(秒)")
    p_agent.add_argument("--concurrency", type=int, default=3,
                         help="同時実行ジョブ数の上限(既定3。長時間trio_dayの裏でsettle等を回す)")
    p_agent.set_defaults(func=_cmd_agent)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
