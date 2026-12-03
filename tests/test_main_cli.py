"""`main()`：排程叫起來的那一層。"""

import pytest

import main
from broker.fake import FakeBroker
from conftest import make_config


@pytest.mark.parametrize("stage, runner", [
    ("entry", "run_entry"),
    ("exit", "run_exit"),
    ("account", "run_account"),
])
def test_the_broker_is_told_the_run_is_over_even_when_the_stage_crashes(monkeypatch, stage, runner):
    """收尾的回報斷線要記成正常關閉（見 `CapitalBroker.close`）。中途當掉的那一班
    更要分得清楚：log 裡真正的錯誤才不會跟收尾的斷線混在一起。"""
    broker = FakeBroker(tx=1, mtx=1, tmf=1)
    monkeypatch.setattr(main, "_build_runtime",
                        lambda require_account=True: (make_config(), broker, lambda payload: True))

    def crash(*args, **kwargs):
        raise RuntimeError("這一班當掉了")

    monkeypatch.setattr(main, runner, crash)
    with pytest.raises(RuntimeError):
        main.main([stage])
    assert broker.closed


@pytest.mark.parametrize("stage", ["entry", "exit"])
def test_each_stage_runs_from_the_entry_point_with_the_real_clock(monkeypatch, tmp_path, stage):
    """`main()` 把起跑時刻與真的時鐘接進流程（出場 2026-12-03 起也要：ADR-0008）。
    參數名稱或接線錯了，排程叫起來的那一刻就是 TypeError——流程測試都直接呼叫
    `run_entry`／`run_exit`，看不到這一層。狀態檔導到暫存目錄，沒有記錄：兩班都不會送單。"""
    broker = FakeBroker(tx=1, mtx=1, tmf=1)
    monkeypatch.setattr(main, "_build_runtime",
                        lambda require_account=True: (make_config(), broker, lambda payload: True))
    monkeypatch.setattr(main, "STATE_PATH", str(tmp_path / "position.json"))
    monkeypatch.setattr(main, "OBSERVATIONS_PATH", str(tmp_path / "observations.jsonl"))
    monkeypatch.setattr(main, "is_trading_day", lambda day: False)
    assert main.main([stage]) == 0
    assert broker.orders == [] and broker.closed
