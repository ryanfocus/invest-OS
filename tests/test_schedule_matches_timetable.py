"""排程腳本、程式的時間表、出貨設定與告警文字**不可以漂移**（ADR-0006、ADR-0007）。

進場的時刻分在好幾個地方：`tools/setup_schedule.ps1` 決定幾點叫醒程式，
`main.FIRST_READ_AT` 決定幾點讀開盤價，`main.ORDER_AT` 決定幾點送單，
`config/settings.yaml` 的 `entry_cutoff` 是界線，`notifiers.discord` 的告警
叫人去 APP 找那筆委託時會講時段。只改一邊的後果都很安靜，例如排程：

- 排程改晚、晚過 08:45:05 → 程式一起跑就直接讀，開盤前的準備變成開盤後才做，
  每天慢十幾秒，沒有任何東西會報錯。
- 排程改得太早 → 登入後要守好幾分鐘，連線在開盤前斷掉的機會變大。

SPEC 的「既有前例」要求這種「設定與程式常數不漂移」比照 invest-hm 的
`test_page_load_timeout.py`：直接讀檔比對，不靠註解提醒人同步。
"""

import pathlib
import re
from datetime import date, datetime, timedelta

import main
import settings as settings_module
from broker import SELL
from notifiers.discord import (build_exit_failed_payload, build_exit_too_late_payload,
                               build_stale_position_payload)
from state import UNCERTAIN, UNCERTAIN_ENTRY, PositionRecord

ROOT = pathlib.Path(__file__).resolve().parent.parent
SCHEDULE = ROOT / "tools" / "setup_schedule.ps1"

# 實測從起跑到準備好約 9 秒（登入 4、商品清單 1.6、訂閱 0.2、下單準備 3.2）。
# 留一分鐘讓開盤前的重試有空間；超過十分鐘就是守太久了。
MIN_LEAD = timedelta(seconds=60)
MAX_LEAD = timedelta(minutes=10)


def _scheduled_time(stage):
    text = SCHEDULE.read_text(encoding="utf-8-sig")
    m = re.search(rf"Stage\s*=\s*'{stage}';\s*Time\s*=\s*'(\d\d):(\d\d)'", text)
    assert m, f"在 setup_schedule.ps1 找不到 {stage} 的排程時間——格式改了的話這條測試也要跟著改"
    return datetime(2000, 1, 1, int(m.group(1)), int(m.group(2)))


def _scheduled_entry_time():
    return _scheduled_time("entry")


def test_the_entry_run_is_scheduled_early_enough_to_be_ready_before_the_first_read():
    first_read = datetime.combine(datetime(2000, 1, 1).date(), main.FIRST_READ_AT)
    lead = first_read - _scheduled_entry_time()
    assert lead >= MIN_LEAD, f"排程只比第一次讀價早 {lead}，開盤前來不及準備好"
    assert lead <= MAX_LEAD, f"排程比第一次讀價早 {lead}，守太久了"


def test_the_shipped_cutoff_leaves_time_to_retry_after_the_first_read():
    """界線比第一次讀價還早的話，每天都會「讀到了、但已過界線」而不下單。"""
    cutoff = settings_module.load().entry_cutoff
    assert cutoff is not None
    assert cutoff > main.FIRST_READ_AT


def test_the_order_goes_out_after_the_first_read_and_before_the_shipped_cutoff():
    """送單時刻（ADR-0007）夾在第一次讀價與界線之間。

    早於第一次讀價就等於沒有等；界線早於送單時刻的話，每天等到 08:46 都已經過界線——
    訊號照發，單永遠不會送出去。
    """
    cutoff = settings_module.load().entry_cutoff
    assert main.FIRST_READ_AT < main.ORDER_AT < cutoff


def test_the_alert_names_the_window_the_entry_order_actually_goes_out_in():
    """叫人去 APP 找早上那筆委託時給的時段，要跟著送單時刻與界線走。

    告警文字在 notifiers 裡，那裡不能 import main（會循環），只能靠這條測試對齊。
    時段講錯的話，人會在委託查詢裡找不到那一筆。
    """
    record = PositionRecord(
        trading_day=20261130, product="TM0000AM", order_code="TM2612",
        contract_month="202612", side=SELL, lots=None, requested_lots=1,
        last_trading_day=20261216, status=UNCERTAIN, uncertain_stage=UNCERTAIN_ENTRY,
        order_seq="",
    )
    text = build_stale_position_payload(record, date(2026, 12, 1))["content"]
    cutoff = settings_module.load().entry_cutoff
    assert f"{main.ORDER_AT:%H:%M}～{cutoff:%H:%M}" in text, text


def test_the_exit_run_is_scheduled_inside_the_day_session():
    """出場那班只在日盤收盤（`main.DAY_SESSION_CLOSE`，13:45）前送單（ADR-0008）。
    排程改到收盤之後的話，每天都會「日盤已收盤，沒有平倉」，把每一口都交給使用者手動平。
    留至少 3 分鐘：送不出去的單隔 60 秒重試兩次。
    """
    exit_at = _scheduled_time("exit")
    close = datetime.combine(exit_at.date(), main.DAY_SESSION_CLOSE)
    assert close - exit_at >= timedelta(minutes=3), f"出場排在 {exit_at:%H:%M}，離收盤太近"


def test_the_alerts_name_the_day_session_close_the_exit_run_uses():
    """告警講的收盤時刻要跟 `main.DAY_SESSION_CLOSE` 一致（ADR-0008）。notifiers 不能 import main，
    只能靠這條測試對齊。講錯的話，人會以為還來得及在日盤平，或以為程式還會自己平。"""
    record = PositionRecord(
        trading_day=20261201, product="TM0000AM", order_code="TM2612",
        contract_month="202612", side=SELL, lots=1, requested_lots=1,
        last_trading_day=20261216, order_seq="SEQ1",
    )
    close = f"{main.DAY_SESSION_CLOSE:%H:%M}"
    day = date(2026, 12, 1)
    for payload in (build_exit_too_late_payload(record, main.DAY_SESSION_CLOSE, day),
                    build_exit_failed_payload(record, "拒絕", day)):
        assert close in payload["content"], payload["content"]


def test_leftovers_are_handed_to_the_entry_run_before_it_starts():
    """交易日 `main.LEFTOVER_HANDOFF_AT` 以後，前一個交易日沒收掉的部位由進場那班講，
    出場那班不講（ADR-0008）。這個時刻晚過進場起跑的話，開機時一起補跑的兩班會各發一則
    「只發一次」。"""
    assert main.LEFTOVER_HANDOFF_AT < _scheduled_entry_time().time()
