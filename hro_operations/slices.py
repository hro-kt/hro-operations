"""flow のエッジがどこに偏っているかを見る。

★改善の王道は「主要な軸で ROI をスライスして得手不得手を見る」こと。
  3,555レースで +8% という薄いエッジに LightGBM の自由度を与えると簡単に過学習する。
  先に構造が見えれば、条件を1つ足すだけで改善できるし、モデルを作るにしても
  どの軸が効くかの当たりが付く。

★バケットごとの本数が少ないと何も言えない。本数と CI を必ず一緒に見ること。
  片方だけ見て「この帯は強い」と決めるのが、最も典型的な自滅の仕方。
"""

from __future__ import annotations

from .flow_signal import summarize_bets

_JYO = {"01": "札幌", "02": "函館", "03": "福島", "04": "新潟", "05": "東京",
        "06": "中山", "07": "中京", "08": "京都", "09": "阪神", "10": "小倉"}


def _bucket_odds(v: float) -> str:
    for hi, label in ((2.0, "1 〜2.0倍"), (4.0, "2 2.0-4.0"), (7.0, "3 4.0-7.0"),
                      (12.0, "4 7.0-12"), (20.0, "5 12-20"), (40.0, "6 20-40")):
        if v < hi:
            return label
    return "7 40倍〜"


def _bucket_n(v) -> str:
    n = int(v or 0)
    if n <= 9:
        return "1 〜9頭"
    if n <= 12:
        return "2 10-12頭"
    if n <= 15:
        return "3 13-15頭"
    return "4 16頭〜"


def _bucket_zogen(d) -> str:
    """馬体重増減。★符号は zogen_fugo(+/-)に入っており、zogen_sa は絶対値。
    符号を無視すると増と減が同じ帯に落ちて、効果が打ち消し合って見えなくなる。
    """
    sa = (str(d.get("zogen_sa") or "")).strip()
    if not sa.isdigit():
        return "0 不明"
    v = int(sa)
    if v == 0:
        return "3 増減なし"
    minus = (str(d.get("zogen_fugo") or "")).strip() == "-"
    v = -v if minus else v
    if v <= -10:
        return "1 -10kg以下"
    if v < 0:
        return "2 -1〜-9kg"
    if v < 10:
        return "4 +1〜+9kg"
    return "5 +10kg以上"


def _bucket_ninki(d) -> str:
    n = (str(d.get("ninki") or "")).strip()
    if not n.isdigit() or int(n) <= 0:
        return "0 不明"
    v = int(n)
    if v <= 3:
        return "1 1-3番人気"
    if v <= 6:
        return "2 4-6番人気"
    if v <= 10:
        return "3 7-10番人気"
    return "4 11番人気〜"


def _bucket_waku(d) -> str:
    w = (str(d.get("waku") or "")).strip()
    if not w.isdigit() or int(w) <= 0:
        return "0 不明"
    v = int(w)
    return f"{v} {v}枠" if v <= 8 else "0 不明"


def _bucket_kyori(d) -> str:
    k = (str(d.get("kyori") or "")).strip()
    if not k.isdigit():
        return "0 不明"
    v = int(k)
    if v <= 1400:
        return "1 〜1400m"
    if v <= 1800:
        return "2 1600-1800m"
    if v <= 2200:
        return "3 2000-2200m"
    return "4 2400m〜"


def _bucket_track(d) -> str:
    """track_cd: 10番台=芝, 20番台=ダート, 50番台以上=障害(JV-Data)。"""
    t = (str(d.get("track_cd") or "")).strip()
    if not t.isdigit():
        return "0 不明"
    v = int(t)
    if 10 <= v <= 19:
        return "1 芝"
    if 20 <= v <= 29:
        return "2 ダート"
    return "3 障害・その他"


def _bucket_chokyo(d) -> str:
    """坂路4Fの**レース内順位**(速い順)。

    ★時計の絶対値は時期・馬場・トレセンで動くので、同一レース内での相対化が最も素直。
    ★美浦/栗東の坂路のみ。ウッドチップだけの馬や外国馬は行が無く「データなし」に落ちる。
      それ自体が情報でありうるので、除外せず1つの帯として見る。
    """
    r = d.get("chokyo_rank")
    n = d.get("chokyo_n") or 0
    if not r or not n:
        return "0 追い切りデータなし"
    if r <= 3:
        return "1 レース内1-3位"
    if r <= 6:
        return "2 4-6位"
    return "3 7位以下"


def _bucket_fav(d) -> str:
    """1番人気の決定時点の単勝オッズ。低いほど「人気馬で決まりそう」なレース。"""
    v = d.get("fav_tan")
    if v is None:
        return "0 不明"
    v = float(v)
    for hi, label in ((1.5, "1 〜1.5倍"), (2.0, "2 1.5-2.0"), (2.5, "3 2.0-2.5"),
                      (3.5, "4 2.5-3.5")):
        if v < hi:
            return label
    return "5 3.5倍〜(混戦)"


def _bucket_favflow(d) -> str:
    """1番人気自身の終盤フロー。正 = 締切直前に人気馬へさらに金が入った。"""
    v = d.get("fav_flow")
    if v is None:
        return "0 不明"
    v = float(v)
    if v < -0.05:
        return "1 人気馬から金が抜けた(<-0.05)"
    if v < 0.0:
        return "2 やや抜けた(-0.05〜0)"
    if v < 0.05:
        return "3 やや入った(0〜+0.05)"
    return "4 人気馬に金が入った(>=+0.05)"


def _bucket_climb(d) -> str:
    """起点→決定時点で人気が何段上がったか(正 = 上がった)。"""
    n0, n1 = d.get("ninki0"), d.get("ninki")
    try:
        c = int(n0) - int(n1)
    except (TypeError, ValueError):
        return "0 不明"
    if c <= 0:
        return "1 上がらず(0以下)"
    if c == 1:
        return "2 1段"
    if c <= 3:
        return "3 2-3段"
    return "4 4段以上"


AXES = {
    "tan": ("決定時点の単勝オッズ", lambda d: _bucket_odds(float(d["tan"]))),
    "fuku": ("決定時点の複勝オッズ", lambda d: _bucket_odds(float(d["fuku"]))),
    "n": ("出走頭数", lambda d: _bucket_n(d.get("n_horses"))),
    "jyo": ("競馬場", lambda d: _JYO.get(d["rid"][8:10], d["rid"][8:10])),
    "month": ("月", lambda d: d["rid"][4:6]),
    "lead": ("実測リード", lambda d: f"T-{d.get('lead')}s"),
    "zogen": ("馬体重増減", _bucket_zogen),
    "ninki": ("決定時点の単勝人気", _bucket_ninki),
    "waku": ("枠番", _bucket_waku),
    "kyori": ("距離", _bucket_kyori),
    "track": ("馬場(芝/ダ)", _bucket_track),
    "nsig": ("同一レースで閾値を超えた頭数", None),
    "toponly": ("レース最高スコアかどうか", None),
    "move": ("そのレースの値動き総量(全頭のシェア変化の和)", None),
    "raceno": ("レース番号", lambda d: f"{int(d['rid'][14:16]):02d}R"),
    # ★公表イベント。終盤の動きが「情報を持った金」なのか「公開ニュースへの反応」なのか
    "chokyo": ("坂路4Fのレース内順位", _bucket_chokyo),
    "jc": ("その馬の騎手変更", lambda d: "1 変更あり" if d.get("has_jc") else "2 なし"),
    "cc": ("そのレースのコース/距離変更",
           lambda d: "1 変更あり" if d.get("has_cc") else "2 なし"),
    "we": ("その開催の天候/馬場変更",
           lambda d: "1 変更あり" if d.get("has_we") else "2 なし"),
    "gradecd": ("グレード", lambda d: (str(d.get("grade_cd") or "").strip() or "(条件)")),
    # ★レースの属性(全頭共通)。「人気馬で決まりそうなレース」を見送れるか
    "fav": ("1番人気の単勝オッズ(決定時点)", _bucket_fav),
    "favflow": ("1番人気自身の終盤フロー", _bucket_favflow),
    "climb": ("起点→決定時点の人気の上昇段数", _bucket_climb),
    "tan0": ("起点時点の単勝オッズ", lambda d: _bucket_odds(float(d["tan0"]))),
    "score": ("スコアの大きさ(閾値からの超過)", None),   # 閾値相対なので別扱い
}


# ★レース単位の軸。今日までのスライスは全部「馬の属性」で切っており、
#   **レースの属性**では切っていない。「レースを見送れる方が強い」ことは分かっている
#   (大域閾値 1.1281 対 レース内上位1頭 1.0441)が、**どのレースを見送るべきか**は未検証。
_RACE_AXES = {"nsig", "toponly"}

# 四分位で切る軸(絶対値の尺度が設定で変わるものは分位で見るしかない)
_QUARTILE_AXES = {"score", "move"}


def _race_context(details: list[dict]) -> dict[str, dict]:
    """レースごとの文脈。閾値を超えた頭数と、そのレースの最高スコア。"""
    ctx: dict[str, dict] = {}
    for d in details:
        c = ctx.setdefault(d["rid"], {"n": 0, "best": None})
        c["n"] += 1
        if c["best"] is None or d["score"] > c["best"]:
            c["best"] = d["score"]
    return ctx


def slice_details(details: list[dict], axis: str, *, threshold: float | None = None,
                  min_bets: int = 30) -> list[dict]:
    """明細を軸でグループ化して回収率を出す。

    ★返還(元金が戻る)は summarize_bets 側で扱う。ここでは賭け金と払戻をそのまま渡す。
    """
    if axis in _RACE_AXES:
        ctx = _race_context(details)
        if axis == "nsig":
            def key(d):
                n = ctx[d["rid"]]["n"]
                return f"{min(n, 4)} 同レース{n if n < 4 else '4頭以上'}"
        else:
            # そのレースで最高スコアの馬か。信号が1頭に集中しているかを見る
            def key(d):
                return ("1 レース最高スコア"
                        if d["score"] >= ctx[d["rid"]]["best"] else "2 それ以外")
    elif axis in _QUARTILE_AXES:
        if axis == "score" and threshold is None:
            raise ValueError("score 軸には閾値が要ります")

        def _val(d):
            # ★move は「そのレースで市場がどれだけ動いたか」(全頭のシェア変化の総量)。
            #   ほとんど動いていないレースの flow は雑音のはず、という仮説を測る軸。
            return ((d["score"] - threshold) if axis == "score"
                    else float(d.get("race_move") or 0.0))

        qs = sorted(_val(d) for d in details)

        def _b(d):
            x = _val(d)
            # 絶対値の尺度はリード・信号源・窓で変わるので四分位で切る
            for i, q in enumerate((0.25, 0.5, 0.75), 1):
                if x < qs[int(len(qs) * q)]:
                    return f"{i} 下位{int(q * 100)}%まで"
            return "4 上位25%"
        key = _b
    else:
        if axis not in AXES:
            raise ValueError(f"不明な軸: {axis} ({'|'.join(AXES)})")
        key = AXES[axis][1]

    groups: dict[str, list[dict]] = {}
    for d in details:
        try:
            groups.setdefault(key(d), []).append(d)
        except (TypeError, ValueError, KeyError):
            groups.setdefault("(不明)", []).append(d)

    out = []
    for name, ds in sorted(groups.items()):
        bets = [(d["rid"], d.get("amount", 100), d["payout"], d["note"] == "返還")
                for d in ds]
        rep = summarize_bets(bets, races=len({d["rid"] for d in ds}),
                             races_scored=len({d["rid"] for d in ds}),
                             with_ci=len(bets) >= min_bets)
        rep["name"] = name
        out.append(rep)
    return out
