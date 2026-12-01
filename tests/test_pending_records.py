"""購入指示・判断の記録を購入の後へ回す(結果整合)。控えで取りこぼしを防ぐ。"""

import os
from types import SimpleNamespace


def _cfg(tmp_path):
    from hro_operations.race_day import DayConfig
    return DayConfig(date="20261205", win_model="", place_model="",
                     results_path=str(tmp_path / "results.jsonl"), strategy="flow")


def _wire(monkeypatch, rd, calls, *, persist_fails=False, orders=("o1",)):
    monkeypatch.setattr(rd, "decide_orders",
                        lambda cfg, w, p, race, logs: (logs.append("lg") or (None, list(orders))))
    monkeypatch.setattr(rd, "_clear_race", lambda cfg, rid: calls.append("clear"))

    def _persist(cfg, os_, logs=None, *, decided_at=None):
        calls.append(("persist", tuple(os_), decided_at))
        if persist_fails:
            raise RuntimeError("db down")
    monkeypatch.setattr(rd, "_persist_orders", _persist)

    def _exec(cfg, os_, ex):
        calls.append("execute")
        return SimpleNamespace(results=[], count_by_status=lambda: {}, total_amount=0)
    monkeypatch.setattr(rd, "execute_orders", _exec)


RACE = ("2026", "1205", "05", "05", "01", "11")


def test_records_go_to_the_db_after_the_purchase(tmp_path, monkeypatch):
    """★締切前の窓から DB 往復を外す。判断時刻は判断した瞬間のまま残す。"""
    from hro_operations import race_day as rd
    calls: list = []
    _wire(monkeypatch, rd, calls)
    rd.process_race(_cfg(tmp_path), None, None, RACE, None, prepared=True)
    assert calls[0] == "execute"
    kind, os_, decided_at = calls[1]
    assert kind == "persist" and os_ == ("o1",) and decided_at is not None
    assert "clear" not in calls                       # 判断の前に済ませてある
    assert os.listdir(tmp_path / "pending_records") == []   # 入ったら控えは消す


def test_the_old_records_are_cleared_before_deciding_when_not_prepared(tmp_path, monkeypatch):
    from hro_operations import race_day as rd
    calls: list = []
    _wire(monkeypatch, rd, calls)
    rd.process_race(_cfg(tmp_path), None, None, RACE, None, prepared=False)
    assert calls.index("clear") < calls.index("execute")


def test_a_failed_db_write_keeps_the_copy_and_the_next_start_replays_it(tmp_path, monkeypatch):
    """★DB が落ちていても購入は済む。控えが残り、次の起動で入れ直す。"""
    from hro_operations import race_day as rd
    calls: list = []
    _wire(monkeypatch, rd, calls, persist_fails=True)
    rd.process_race(_cfg(tmp_path), None, None, RACE, None, prepared=True)
    left = os.listdir(tmp_path / "pending_records")
    assert left == ["20261205_2026120505050111.pkl"]

    # 次の起動: DB が戻っている
    deleted: list = []

    class _Conn:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def execute(self, sql, params):
            deleted.append((sql.split()[2], params))

        def commit(self):
            pass

    import psycopg
    monkeypatch.setattr(psycopg, "connect", lambda *a, **k: _Conn())
    monkeypatch.setattr(rd.PostgresConfig, "from_env",
                        staticmethod(lambda: SimpleNamespace(conninfo="")))
    calls.clear()
    _wire(monkeypatch, rd, calls)
    assert rd._replay_pending(_cfg(tmp_path)) == 1
    # 二重にならないよう、先にそのレースの購入指示・判断を消してから入れる
    assert [t for t, _ in deleted] == ["bet_orders", "bet_decision_logs"]
    assert calls[0][0] == "persist" and calls[0][1] == ("o1",)
    assert os.listdir(tmp_path / "pending_records") == []


def test_without_a_copy_it_records_before_buying(tmp_path, monkeypatch):
    """控えが書けない(ディスク異常)なら、従来どおり DB に入れてから買う。"""
    from hro_operations import race_day as rd
    calls: list = []
    _wire(monkeypatch, rd, calls)
    monkeypatch.setattr(rd, "_write_pending", lambda *a, **k: None)
    rd.process_race(_cfg(tmp_path), None, None, RACE, None, prepared=True)
    assert calls[0][0] == "persist" and calls[1] == "execute"


def test_a_race_without_orders_still_records_why(tmp_path, monkeypatch):
    from hro_operations import race_day as rd
    calls: list = []
    _wire(monkeypatch, rd, calls, orders=())
    rd.process_race(_cfg(tmp_path), None, None, RACE, None, prepared=True)
    assert calls == [("persist", (), calls[0][2])]
