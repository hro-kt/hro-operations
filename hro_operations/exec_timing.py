"""執行に何秒かかっているかを、実測ログから出す。

★「判断をどこまで遅らせられるか」は**所要時間の分布**でしか決まらない。
  いまは発注開始 = 発走-90秒、締切 = 発走-60秒 で持ち時間30秒。これを詰めるなら、
  «たいてい3秒» ではなく «悪い日でも何秒» を知る必要がある。平均は役に立たない。

★データは既にある。IPAT の各相は完了時に `"<相>: <ms>ms"` を INFO で出しており
  (ipat.TIMED_PHASES)、エージェントが子の標準出力を ops_job.log へ流している。
  新しく計測を足さなくても、過去の開催日ぶんが全部残っている。

★相の並び(submit_batch):
    session_check → preselect → vote×N → vote_done → confirm → execute → receipt
  このうち **preselect は判断の2分前に終わっているはず**なので、締切までの
  持ち時間に乗るのは vote 以降。preselect が窓の中で走っていたら、それは
  前倒しが効いていない日(別途警告を出している)。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

# ipat.TIMED_PHASES と同じ顔ぶれ。★片方だけ増やすと黙って測り落とす。
PHASES = ("session_check", "preselect", "vote", "vote_umatan", "vote_done",
          "confirm", "execute", "receipt")

# ★締切までの持ち時間に乗る相。preselect は前倒し済みの前提なので入れない。
IN_WINDOW = ("vote", "vote_umatan", "vote_done", "confirm", "execute", "receipt")

# 例: "2026-10-24 16:13:33,219 INFO execute: 851ms"
_LINE = re.compile(r"\b(" + "|".join(PHASES) + r"):\s*(\d+)ms\b")


@dataclass
class Submit:
    """1回の送信(= receipt まで到達した1まとまり)。"""
    phases: list[tuple[str, int]] = field(default_factory=list)

    def total(self, only: tuple[str, ...] = IN_WINDOW) -> int:
        return sum(ms for ph, ms in self.phases if ph in only)

    def by_phase(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for ph, ms in self.phases:
            out[ph] = out.get(ph, 0) + ms
        return out


def parse_log(text: str) -> tuple[list[Submit], list[Submit]]:
    """ログから (成立した送信, 途中で終わったもの) を取り出す。★純粋関数。

    ★`receipt` が1回の送信の終わり。そこで区切る。
    ★`receipt` に届かなかった塊も捨てずに返す。失敗した投票がどれだけ時間を
      食ったかは「遅らせてよいか」の判断に直接効く(捨てると都合の良い分布になる)。
    ★相は accumulate しない。ログ行は**その回の**所要時間を出している。
    """
    done: list[Submit] = []
    partial: list[Submit] = []
    cur = Submit()
    for line in text.splitlines():
        m = _LINE.search(line)
        if m is None:
            continue
        phase, ms = m.group(1), int(m.group(2))
        # ★session_check / preselect は新しい送信の入口。直前の塊を打ち切る。
        if phase in ("session_check", "preselect") and cur.phases:
            partial.append(cur)
            cur = Submit()
        cur.phases.append((phase, ms))
        if phase == "receipt":
            done.append(cur)
            cur = Submit()
    if cur.phases:
        partial.append(cur)
    return done, partial


# ★レースの区切り。race_day が判断の前に画面を進めるときに必ず出す行。
_RACE = re.compile(r"\b(\d{16}): 画面を先に進めます")
# 投票開始の時刻。race_day が待機に入るときに出す行(秒まで正確: 発走は分単位、リードは整数秒)。
#   例: "… 2026111403030305: 発走1105 の T-79s(10:43:41)まで 112s 待機"
_ACT = re.compile(r"\b(\d{16}): 発走\S* の T-\d+s\((\d\d:\d\d:\d\d)\)まで")
_PRE = re.compile(r"\b(\d{16}): 発注へ\(判断 (\d+)ms / 記録 (\d+)ms\)")
_TS = re.compile(r"(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)[,.](\d{3})")


@dataclass
class RaceExec:
    """1レースぶんの執行(券種が複数なら送信も複数)。

    ★持ち時間は**レース単位**で消費される。単勝と馬単を買うレースは
      単勝の送信 → 式別の切替(preselect) → 馬単の送信 を締切前に順に終える必要がある。
      1送信ずつ見ると、2本目とその前の切替が予算から消える(2026-12-01 に発覚)。
    """
    race_id: str
    phase_ms: int = 0            # 窓内の相の合計(2本目以降の preselect を含む)
    wall_ms: int | None = None   # 最初の窓内の相の開始〜最後の相の終了(相の間の処理も含む)
    submits: int = 0
    # ★投票開始の時刻(待機ログの «T-79s(HH:MM:SS)»)〜**最後の execute の終わり**。
    #   締切に間に合ったかを決めるのはこれ。判断の計算・DB記録・残高確認も含み、
    #   受付番号の読み取り(購入成立の後)は含まない。
    act_to_exec_ms: int | None = None
    pre_ms: int | None = None    # 投票開始〜最初の馬番入力(判断・記録・残高確認)
    decide_ms: int | None = None  # うち判断の計算(「発注へ(判断 Xms / 記録 Yms)」行)
    record_ms: int | None = None  # うち購入指示の記録

    def need(self) -> int:
        if self.act_to_exec_ms is not None:
            return self.act_to_exec_ms
        return max(self.phase_ms, self.wall_ms or 0)


def _ts_ms(line: str) -> int | None:
    m = _TS.search(line)
    if not m:
        return None
    from datetime import datetime
    t = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S")
    return int(t.timestamp() * 1000) + int(m.group(2))


def parse_races(text: str) -> list[RaceExec]:
    """ログをレースごとに区切り、締切までに要った時間を出す。★純粋関数。

    ★窓は「最初の vote 系の相」から始まる。そのレースの最初の preselect は
      判断の前に終わっている(前倒し)ので数えないが、**窓が始まった後の**
      preselect / session_check(2本目の券種への切替)は数える。
    """
    out: list[RaceExec] = []
    cur: RaceExec | None = None
    started = False
    t_start: int | None = None
    t_end: int | None = None
    t_act: int | None = None
    t_exec: int | None = None

    def _close():
        if cur is not None and started:
            if t_start is not None and t_end is not None and t_end >= t_start:
                cur.wall_ms = t_end - t_start
            # ★execute まで届かなかったレース(落としたレース)は、諦めた時刻までを数える。
            #   捨てると «間に合ったレースだけの» 都合の良い分布になる。
            t_last = t_exec if t_exec is not None else t_end
            if t_act is not None and t_last is not None and t_last >= t_act:
                cur.act_to_exec_ms = t_last - t_act
            if t_act is not None and t_start is not None and t_start >= t_act:
                cur.pre_ms = t_start - t_act
            out.append(cur)

    for line in text.splitlines():
        r = _RACE.search(line)
        if r:
            _close()
            cur, started, t_start, t_end = RaceExec(race_id=r.group(1)), False, None, None
            t_act = t_exec = None
            continue
        a = _ACT.search(line)
        if a and cur is not None and a.group(1) == cur.race_id:
            ts = _ts_ms(line)
            if ts is not None:
                t_act = _clock_on_day(ts, a.group(2))
            continue
        p = _PRE.search(line)
        if p and cur is not None and p.group(1) == cur.race_id:
            cur.decide_ms, cur.record_ms = int(p.group(2)), int(p.group(3))
            continue
        m = _LINE.search(line)
        if m is None or cur is None:
            continue
        phase, ms = m.group(1), int(m.group(2))
        if phase in IN_WINDOW and not started:
            started = True
            ts = _ts_ms(line)
            t_start = ts - ms if ts is not None else None
        if not started:
            continue
        cur.phase_ms += ms
        ts = _ts_ms(line)
        if ts is not None:
            t_end = ts
            if phase == "execute":
                t_exec = ts
        if phase == "receipt":
            cur.submits += 1
    _close()
    return out


def _clock_on_day(ts_ms: int, hhmmss: str) -> int:
    """ログ行の日付に «HH:MM:SS» を載せた時刻(ms)。★待機行は投票開始より前に出るので同じ日。"""
    from datetime import datetime
    d = datetime.fromtimestamp(ts_ms / 1000.0).strftime("%Y-%m-%d")
    return int(datetime.strptime(f"{d} {hhmmss}", "%Y-%m-%d %H:%M:%S").timestamp() * 1000)


def percentile(xs: list[float], q: float) -> float:
    """昇順でなくてよい。q は 0〜1。★numpy を引き込まない。"""
    if not xs:
        return 0.0
    ys = sorted(xs)
    if q <= 0:
        return ys[0]
    if q >= 1:
        return ys[-1]
    pos = q * (len(ys) - 1)
    lo = int(pos)
    hi = min(lo + 1, len(ys) - 1)
    return ys[lo] + (ys[hi] - ys[lo]) * (pos - lo)


def upper(xs: list[float], q: float) -> float:
    """上側に倒した分位(nearest-rank)。★予算はこちらで取る。

    補間の分位は «実際には起きていない中間の値» を返す。100件中1件だけ25秒
    かかった日があるとき、補間の p99 は 1.24秒になり、**その25秒を予算から
    外してしまう**。間に合わなかった日はそのレースを丸ごと落とすので、
    ここは楽観してはいけない。件数が少ないときは自然に最大値へ寄る。
    """
    import math

    if not xs:
        return 0.0
    ys = sorted(xs)
    return ys[min(len(ys) - 1, math.ceil(q * (len(ys) - 1)))]


def phase_table(submits: list[Submit]) -> list[dict]:
    """相ごとの分布。どこに時間を使っているかを見る。"""
    out = []
    for ph in PHASES:
        xs = [float(ms) for s in submits for p, ms in s.phases if p == ph]
        if not xs:
            continue
        out.append({"phase": ph, "n": len(xs),
                    "p50": percentile(xs, 0.50), "p90": percentile(xs, 0.90),
                    "p95": percentile(xs, 0.95), "max": max(xs),
                    "in_window": ph in IN_WINDOW})
    return out


def budget_advice(submits: list[Submit], *, lead_seconds: int,
                  deadline_lead_seconds: int, safety: float = 0.99) -> dict:
    """いまの持ち時間と、必要な時間の分布を突き合わせる。

    ★基準は中央値ではなく上側の分位。投票は «たいてい間に合う» では駄目で、
      間に合わなかった日はそのレースを丸ごと落とす。
    ★preselect は含めない(判断の2分前に終わっている前提)。含めると
      «前倒しが効いていない日» の時間で全体を悲観することになる。
    """
    have_ms = (lead_seconds - deadline_lead_seconds) * 1000.0
    # ★レース単位(RaceExec)を渡せばそれで判断する。1送信ずつだと楽観になる。
    xs = [float(s.need() if isinstance(s, RaceExec) else s.total()) for s in submits]
    need = upper(xs, safety)
    # 必要なぶんだけ残して、残りは遅らせられる
    slack_ms = have_ms - need
    return {
        "n": len(xs),
        "have_ms": have_ms,
        "p50": percentile(xs, 0.50),
        "p90": percentile(xs, 0.90),
        "p95": percentile(xs, 0.95),
        "need_ms": need,
        "safety": safety,
        "max_ms": max(xs) if xs else 0.0,
        "slack_ms": slack_ms,
        # ★遅らせられる先。締切より後ろには絶対に行かない。
        "suggested_lead_seconds": max(
            deadline_lead_seconds + 1,
            int(deadline_lead_seconds + (need / 1000.0) + 0.999)),
    }
