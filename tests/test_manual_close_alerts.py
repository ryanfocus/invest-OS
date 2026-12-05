"""要人手動處理的告警 —— 每一則都要寫明「買進／賣出 幾口」。

2026-11-15 起 PTS 和 OS 在同一個帳戶交易同一個微台合約，使用者自己也長期持有微台。
券商 APP 上看到的是三者加起來的淨部位，**看不出哪幾口是 OS 的**。所以「請確認帳戶
實際部位並自行平倉」這種話沒辦法照做：照 APP 全平會把使用者自己的部位與 PTS 的口數
一起平掉。使用者的原話：「只要明確的寫要平幾口，手動處理就不會報錯」。

另一個要守的是**誰平、什麼時候平**（2026-12-03，ADR-0008）：程式只在日盤（13:45 收盤前）
送平倉單；其他時候發現 OS 的部位還沒平，一律不送單，發一則寫明口數的告警。
程式有可能晚點自己平的話，告警就只能叫人「不要自己平，等程式」——他猜不到程式會不會、
什麼時候動手，照 APP 先平了，程式再平一次就是反向新倉。
"""

import io
import logging
from datetime import date, time

import pytest

from broker import BUY, MTX_CODE, SELL, FillUnknown, OpenPrices, OrderFailed
from broker.fake import FakeBroker
from conftest import (CONTRACTS, EXIT_ON_TIME, ON_TIME, RecordingNotifier, make_config,
                      observations_path, state_path)
from main import run_entry, run_exit
from state import UNCERTAIN, UNCERTAIN_ENTRY, PositionRecord, read_position, write_position

D = date(2026, 8, 10)
NEXT_DAY = date(2026, 8, 11)
LONG_OPENS = OpenPrices(tx=42331, mtx=42298, tmf=42265)   # 做多 → 進場買、出場賣
NO_TRADE_OPENS = OpenPrices(tx=44177, mtx=44142, tmf=44258)
ENTRY_SEQ = "SEQ0000000001"
ONLY_THESE_LOTS = "只平這個口數"


class DiscordDown(RecordingNotifier):
    """Discord 沒送出去：記下要送什麼，但回報失敗。"""

    def __call__(self, payload) -> bool:
        super().__call__(payload)
        return False


def _entry(broker, lots=2, now=ON_TIME, today=D, notifier=None):
    notifier = notifier or RecordingNotifier()
    run_entry(
        make_config(auto_order_enabled=True, order_lots=lots), today=today, broker=broker,
        notify=notifier, sleep=lambda _s: None, state_path=state_path(),
        observations_path=observations_path(), fetch_official=lambda day: None, now=now,
    )
    return notifier


def _exit(broker, record=None, raw_state=None, auto=True, today=D, notifier=None,
          now=EXIT_ON_TIME):
    if record is not None:
        write_position(record, path=state_path())
    if raw_state is not None:
        # 兩個都給：先正常寫入（留下備份），再把正式檔寫壞。
        io.open(state_path(), "w", encoding="utf-8").write(raw_state)
    notifier = notifier or RecordingNotifier()
    outcome = run_exit(
        make_config(auto_order_enabled=auto), today=today, broker=broker, notify=notifier,
        now=now, sleep=lambda _s: None, state_path=state_path(),
    )
    return outcome, notifier


def _record(**overrides) -> PositionRecord:
    """早上做多 2 口、已確認。"""
    base = dict(
        trading_day=20260810, product=MTX_CODE, order_code="MTX08", contract_month="202608",
        last_trading_day=20260819, side=BUY, lots=2, requested_lots=2, order_seq=ENTRY_SEQ,
    )
    base.update(overrides)
    return PositionRecord(**base)


def _uncertain_entry(**overrides) -> PositionRecord:
    return _record(**{"lots": None, "status": UNCERTAIN,
                      "uncertain_stage": UNCERTAIN_ENTRY, **overrides})


def _entry_broker(order_seq=ENTRY_SEQ, query_result=None):
    return FakeBroker(
        script=[LONG_OPENS], contracts=CONTRACTS,
        order_error=FillUnknown("10 秒內委託仍未結束", order_seq=order_seq),
        query_result=query_result,
    )


# --- 早上收不到成交回報：不發訊息，只寫 log；13:40 再查（2026-12-03）---
#
# 原本早上會發「❓ 已送出委託，但收不到成交回報」，內容是「現在不用處理，也不要自己平，
# 13:40 會先查」——一則什麼都不用做的告警。13:40 查到並平倉時還要再回一則「✅ 早上那筆
# 查到了」，只為了回應早上那則。兩則都拿掉：13:40 也查不到時才發告警，寫明要平幾口。


def test_the_morning_sends_only_the_signal_when_the_fill_is_unknown():
    notifier = _entry(_entry_broker())
    assert len(notifier.sent) == 1 and "訊號" in notifier.text, notifier.text
    record = read_position(path=state_path())
    assert record.uncertain_entry and record.order_seq == ENTRY_SEQ, "不發訊息，但要記下來給出場那班查"


def test_an_entry_rerun_with_an_unknown_fill_sends_nothing():
    _entry(_entry_broker())
    for now in (time(10, 0), time(14, 0)):
        notifier = _entry(FakeBroker(script=[LONG_OPENS], contracts=CONTRACTS), now=now)
        assert notifier.sent == [], notifier.text


def test_1340_closes_the_looked_up_lots_without_a_message():
    _entry(_entry_broker(query_result=None))
    broker = FakeBroker(query_result=2)
    outcome, notifier = _exit(broker)
    assert [(o.side, o.lots) for o in broker.orders] == [(SELL, 2)]
    assert outcome.exited and outcome.exit_code == 0
    assert notifier.sent == [], notifier.text


def test_1340_finding_no_fill_says_nothing():
    _entry(_entry_broker(query_result=None))
    broker = FakeBroker(query_result=0)
    outcome, notifier = _exit(broker)
    assert broker.orders == [] and notifier.sent == [], notifier.text
    assert outcome.exit_code == 0
    assert read_position(path=state_path()) is None


def test_on_settlement_day_the_exit_run_reports_the_unknown_fill():
    """結算日出場那班不查也不送單，部位由交易所結算。早上不講了，那天的帳要靠這則去對。"""
    from broker import ContractInfo
    contracts = {code: ContractInfo(code=c.code, last_trading_day=20260810,
                                    order_code=c.order_code)
                 for code, c in CONTRACTS.items()}
    morning = _entry(FakeBroker(script=[LONG_OPENS], contracts=contracts,
                                order_error=FillUnknown("逾時", order_seq=ENTRY_SEQ),
                                query_result=None))
    assert len(morning.sent) == 1, morning.text
    broker = FakeBroker()
    _, notifier = _exit(broker)
    assert broker.orders == []
    assert "結算日" in notifier.text and "不知道" in notifier.text, notifier.text


# --- 13:40：每一則要人動手的，都寫明買賣別與口數 ---


def test_an_unresolved_entry_says_which_side_and_up_to_how_many_lots():
    _, notifier = _exit(FakeBroker(query_result=None), _uncertain_entry(requested_lots=2))
    text = notifier.text
    assert "賣出" in text and "0～2 口" in text and ENTRY_SEQ in text, text
    assert ONLY_THESE_LOTS in text, text
    assert "確認帳戶實際部位" not in text, text


def test_an_unresolved_entry_with_the_switch_off_does_not_claim_a_lookup():
    broker = FakeBroker()
    _, notifier = _exit(broker, _uncertain_entry(), auto=False)
    assert "沒有向券商查" in notifier.text and "沒能向券商查到" not in notifier.text, notifier.text
    assert broker.query_calls == []


def test_an_unresolved_entry_without_an_order_number_says_how_to_find_it():
    _, notifier = _exit(FakeBroker(query_result=None), _uncertain_entry(order_seq=""))
    text = notifier.text
    # 時段（08:46～08:50）跟著時間表走，由 test_schedule_matches_timetable.py 守著
    assert "沒有拿到委託序號" in text and "委託查詢" in text, text
    assert "賣出" in text and "0～2 口" in text, text


def test_switching_off_after_entry_names_the_lots_still_held():
    """開關盤中被關掉：部位**確定**還在。原本這裡借用「不確定」那則，
    講的是「沒有收到成交回報」——那不是事實，口數其實知道。"""
    broker = FakeBroker()
    _, notifier = _exit(broker, _record(lots=2), auto=False)
    text = notifier.text
    assert broker.orders == []
    assert "賣出 2 口 MTX08" in text and ENTRY_SEQ in text, text
    assert "成交回報" not in text, f"口數是確定的，不是收不到回報：{text}"
    assert ONLY_THESE_LOTS in text, text


def test_an_unknown_exit_says_how_many_lots_may_be_left_and_which_order_to_look_up():
    broker = FakeBroker(order_error=FillUnknown("逾時", order_seq="EXIT0001", known_filled=1),
                        query_result=None)
    _, notifier = _exit(broker, _record(lots=2))
    text = notifier.text
    assert "EXIT0001" in text and "0～1 口" in text and "賣出" in text, text
    assert ENTRY_SEQ not in text, f"進場單的序號拿去查，會查到早上成交的 2 口：{text}"
    assert ONLY_THESE_LOTS in text, text


def test_an_exit_without_an_order_number_does_not_borrow_the_entrys():
    """出場單沒拿到序號時，狀態檔原本會留著**進場單**的序號。重跑時那則告警就叫人
    拿進場單去查「委託減成交」——進場單全部成交，算出 0 口，部位就這樣留著過夜。
    第一則沒送到，重跑才會再講一次——所以兩次都看。"""
    broker = FakeBroker(order_error=FillUnknown("沒有序號", order_seq=""))
    _, first = _exit(broker, _record(lots=2), notifier=DiscordDown())
    assert read_position(path=state_path()).order_seq == ""

    _, second = _exit(FakeBroker())
    for text in (first.text, second.text):
        assert ENTRY_SEQ not in text and "沒有拿到委託序號" in text, text


def test_a_broken_state_file_names_the_lots_from_the_last_good_record():
    """狀態檔壞了（手改打錯、磁碟出錯）：不送單，照最後一次寫成功的記錄講要平幾口。
    原本叫人到電腦的 `logs\\` 找——盤中碰不到電腦，而且沒寫口數的告警照規則不用動作，
    部位就這樣過夜（2026-12-05）。"""
    broker = FakeBroker()
    outcome, notifier = _exit(broker, _record(lots=2), raw_state="{ 手改打錯")
    text = notifier.text
    assert broker.orders == []
    assert "賣出 2 口 MTX08" in text and ENTRY_SEQ in text and ONLY_THESE_LOTS in text, text
    assert "logs\\" not in text, text
    assert outcome.exit_code == 1


def test_a_broken_state_file_alert_goes_out_only_once():
    """送到了就照備份寫回、記成交給使用者：狀態檔順便修好。再叫他平一次，照做就是反向新倉。"""
    _exit(FakeBroker(), _record(lots=2), raw_state="{ 手改打錯")
    broker = FakeBroker()
    _, again = _exit(broker)
    assert broker.orders == [] and again.sent == [], again.text
    assert read_position(path=state_path()).handed_over


def test_a_broken_state_file_alert_that_did_not_arrive_is_sent_again():
    _exit(FakeBroker(), _record(lots=2), raw_state="{ 手改打錯", notifier=DiscordDown())
    _, again = _exit(FakeBroker())
    assert "賣出 2 口 MTX08" in again.text, again.text


def test_a_broken_state_file_with_nothing_to_close_is_repaired_without_a_message():
    """備份寫著已出場：沒有要平的，不講。用備份修好狀態檔——不修的話，之後每天早上的
    進場那班都讀不懂、停手。"""
    outcome, notifier = _exit(FakeBroker(), _record(exited=True, close_reason="EXIT"),
                              raw_state="{ 手改打錯")
    assert notifier.sent == [] and outcome.exit_code == 0, notifier.text
    broker = FakeBroker(script=[LONG_OPENS], contracts=CONTRACTS)
    _entry(broker, today=NEXT_DAY)
    assert len(broker.orders) == 1, "隔天早上照常進場"


def test_a_broken_state_file_with_an_unknown_fill_names_the_order_and_the_range():
    _, notifier = _exit(FakeBroker(), _uncertain_entry(requested_lots=2), raw_state="{ 手改打錯")
    text = notifier.text
    assert ENTRY_SEQ in text and "0～2 口" in text and "賣出" in text, text


@pytest.mark.parametrize("trading_day, last_trading_day", [
    (20260807, 20260807),     # 前一個交易日就結算了
    (20260810, 20260810),     # 今天結算：13:30 停止交易，OS 結算日本來就不送出場單
], ids=["已經結算", "今天結算"])
def test_a_broken_state_file_whose_contract_settles_asks_for_no_order(trading_day,
                                                                       last_trading_day):
    """備份裡的合約已經或今天結算：由交易所以結算價了結，叫人送單只會被拒、或在下一個月份開新倉。"""
    _, notifier = _exit(FakeBroker(), _record(trading_day=trading_day,
                                              last_trading_day=last_trading_day),
                        raw_state="{ 手改打錯")
    text = notifier.text
    assert "不用送任何委託" in text and "請自行送出" not in text, text


def test_a_broken_state_file_at_the_weekend_still_names_the_lots():
    """週五 13:40 沒跑、週末才開機：檔案正常時「前一個交易日沒收掉」週末就講，壞了也一樣。"""
    broker = FakeBroker()
    _, notifier = _exit(broker, _record(trading_day=20260814, lots=2), raw_state="{ 手改打錯",
                        today=date(2026, 8, 16))
    assert broker.orders == []
    assert "賣出 2 口 MTX08" in notifier.text, notifier.text


def test_without_a_last_good_record_the_alert_points_to_the_log_lines():
    """連備份都沒有（從沒寫成功過、或備份也壞了）時，log 是唯一還在的記錄。"""
    _, notifier = _exit(FakeBroker(), raw_state="{ 寫到一半")
    text = notifier.text
    assert "logs\\exit-20260810.log" in text and "logs\\entry-20260810.log" in text, text
    assert "OS 部位：" in text, text
    assert ONLY_THESE_LOTS in text, text
    # 那一行寫著最後交易日：已經結算的合約照那一行送單，會在下一個月份開新倉。
    assert "最後交易日」是 20260810 或更早" in text, text


@pytest.mark.parametrize("broker, record", [
    (FakeBroker(order_error=FillUnknown("逾時", order_seq="EXIT0001"), query_result=None), _record()),
    (FakeBroker(fills=[1]), _record()),
    (FakeBroker(login_error=RuntimeError("斷線")), _record()),
], ids=["收不到回報", "只成交一部分", "出場失敗"])
def test_every_exit_alert_asking_for_a_manual_close_says_to_close_only_those_lots(broker, record):
    _, notifier = _exit(broker, record)
    assert ONLY_THESE_LOTS in notifier.text, notifier.text
    assert "這則只發一次" in notifier.text, notifier.text


# --- 讀不到部位記錄時，告警指向的那一行 log 真的寫著要平幾口 ---


def _last_position_line(caplog) -> str:
    lines = [r.getMessage() for r in caplog.records if "OS 部位：" in r.getMessage()]
    assert lines, "log 裡沒有任何「OS 部位：」"
    return lines[-1][lines[-1].index("OS 部位："):]


def test_the_log_says_what_to_close_after_a_normal_entry(caplog):
    caplog.set_level(logging.INFO)
    _entry(FakeBroker(script=[LONG_OPENS], contracts=CONTRACTS))
    assert "要平就賣出 2 口" in _last_position_line(caplog)


def test_the_log_says_nothing_is_left_after_a_normal_exit(caplog):
    caplog.set_level(logging.INFO)
    _entry(FakeBroker(script=[LONG_OPENS], contracts=CONTRACTS))
    _exit(FakeBroker())
    line = _last_position_line(caplog)
    assert "已了結" in line and "要平" not in line, line


def test_the_log_keeps_the_remainder_after_a_partial_exit(caplog):
    """告警沒送到：剩下的 1 口還歸程式管，log 寫著要平幾口。"""
    caplog.set_level(logging.INFO)
    _exit(FakeBroker(fills=[1]), _record(lots=2), notifier=DiscordDown())
    assert "要平就賣出 1 口" in _last_position_line(caplog)


def test_the_log_says_the_lots_were_handed_over_once_the_alert_arrives(caplog):
    caplog.set_level(logging.INFO)
    _exit(FakeBroker(fills=[1]), _record(lots=2))
    assert "已交給你手動平" in _last_position_line(caplog)


def test_the_log_line_names_the_last_trading_day(caplog):
    """讀不到部位記錄的那天剛好是結算日：照那一行送單，會在下一個月份開新倉。"""
    caplog.set_level(logging.INFO)
    _entry(FakeBroker(script=[LONG_OPENS], contracts=CONTRACTS))
    assert "最後交易日 20260819" in _last_position_line(caplog)


def test_the_log_names_the_order_to_look_up_when_the_entry_is_uncertain(caplog):
    caplog.set_level(logging.INFO)
    _entry(_entry_broker())
    line = _last_position_line(caplog)
    assert "不確定" in line and ENTRY_SEQ in line and "賣出" in line, line


def test_the_log_says_nothing_is_held_when_the_lookup_finds_no_fill(caplog):
    caplog.set_level(logging.INFO)
    _entry(_entry_broker(query_result=0))
    line = _last_position_line(caplog)
    assert "沒有" in line and "要平" not in line, line


# --- 隔天早上：前一天的部位沒有收掉 ---


def test_a_leftover_position_says_what_to_send_if_nothing_was_done_yet():
    """前一天 13:40 若發過告警，使用者可能已經照著平了——再叫他平一次就是反向新倉。
    所以只有「那天沒收到任何告警」時才叫他送單，而且寫明口數。"""
    write_position(_record(trading_day=20260807, lots=2), path=state_path())
    text = _entry(FakeBroker(script=[LONG_OPENS], contracts=CONTRACTS)).text
    assert "沒有收掉" in text
    assert "賣出 2 口 MTX08" in text and "已經處理過了" in text, text
    assert ONLY_THESE_LOTS in text, text


def test_a_leftover_position_is_mentioned_only_once():
    """記錄要等 OS 下次成交才會被覆蓋。不記下「講過了」的話，沒成交的日子每天早上
    都會再叫人平一次——照做兩次就是反向新倉。"""
    write_position(_record(trading_day=20260807, lots=2), path=state_path())
    first = _entry(FakeBroker(script=[NO_TRADE_OPENS], contracts=CONTRACTS))
    second = _entry(FakeBroker(script=[NO_TRADE_OPENS], contracts=CONTRACTS), today=NEXT_DAY)
    assert "沒有收掉" in first.text
    assert "沒有收掉" not in second.text, second.text


def test_a_leftover_position_is_mentioned_again_if_discord_was_down():
    write_position(_record(trading_day=20260807, lots=2), path=state_path())
    _entry(FakeBroker(script=[NO_TRADE_OPENS], contracts=CONTRACTS), notifier=DiscordDown())
    second = _entry(FakeBroker(script=[NO_TRADE_OPENS], contracts=CONTRACTS), today=NEXT_DAY)
    assert "沒有收掉" in second.text


# --- 交給使用者之後：重跑出場不送單、也不再叫人平一次（SPEC 使用者故事 46）---


HAND_OVERS = [
    ("出場登入失敗", FakeBroker(login_error=RuntimeError("斷線")), _record(), True),
    ("委託送不出去", FakeBroker(order_error=OrderFailed("拒絕")), _record(), True),
    ("只成交一部分", FakeBroker(fills=[1]), _record(), True),
    ("不確定持有幾口", FakeBroker(query_result=None), _uncertain_entry(), True),
    ("出場收不到回報", FakeBroker(order_error=FillUnknown("逾時", order_seq="EXIT0001"), query_result=None),
     _record(), True),
    ("開關盤中被關掉", FakeBroker(), _record(), False),
]


@pytest.mark.parametrize("broker, record, auto", [h[1:] for h in HAND_OVERS],
                         ids=[h[0] for h in HAND_OVERS])
def test_a_rerun_after_a_manual_close_alert_sends_nothing_and_says_nothing(broker, record, auto):
    """使用者照告警平過，重跑出場（或把開關打開再跑）就不可以再平一次，也不可以再叫他平。
    `FakeBroker()` 沒安排查詢：重跑若去查，會直接紅。"""
    _, first = _exit(broker, record, auto=auto)
    assert first.sent, "第一輪應該要發告警"

    again = FakeBroker()
    outcome, second = _exit(again)
    assert again.orders == [] and second.sent == [], second.text
    assert outcome.exit_code == 0


def test_a_manual_close_alert_that_did_not_arrive_leaves_the_lots_to_the_rerun():
    """告警沒送到，使用者不知道這件事——重跑還要能自己平掉。"""
    _exit(FakeBroker(login_error=RuntimeError("斷線")), _record(lots=2), notifier=DiscordDown())
    again = FakeBroker()
    _exit(again)
    assert [(o.side, o.lots) for o in again.orders] == [(SELL, 2)]


def test_a_leftover_uncertain_entry_names_the_order_to_look_up():
    write_position(_uncertain_entry(trading_day=20260807), path=state_path())
    text = _entry(FakeBroker(script=[LONG_OPENS], contracts=CONTRACTS)).text
    assert ENTRY_SEQ in text and "賣出" in text and "0～2 口" in text, text


def test_a_leftover_position_on_a_settled_contract_needs_no_order():
    """合約已經結算，交易所已經平掉了。叫人送單只會在下一個月份開出新倉。"""
    write_position(_record(trading_day=20260807, last_trading_day=20260807, lots=2),
                   path=state_path())
    text = _entry(FakeBroker(script=[LONG_OPENS], contracts=CONTRACTS)).text
    assert "沒有收掉" in text
    assert "不用送任何委託" in text and "請自行" not in text, text


# --- 日盤收盤後才跑的出場：不送單，發一則告警（2026-12-03，ADR-0008）---
#
# 13:40 那班沒跑（電腦沒開），開機後排程補跑。原本補跑當下就送平倉單：13:45 前在日盤平掉、
# 兩盤之間送不出去、15:00 後在夜盤平掉、過了半夜什麼都不做——使用者猜不到程式會不會、
# 什麼時候動手。現在日盤收了就不送單，直接告訴他平幾口。


def test_an_exit_after_the_day_session_sends_no_order_and_names_the_lots():
    broker = FakeBroker()
    outcome, notifier = _exit(broker, _record(lots=2), now=time(14, 0))
    text = notifier.text
    assert broker.orders == []
    assert "賣出 2 口 MTX08" in text and ENTRY_SEQ in text, text
    assert ONLY_THESE_LOTS in text and "這則只發一次" in text, text
    assert outcome.exit_code == 1 and outcome.remaining == 2
    assert read_position(path=state_path()).handed_over


@pytest.mark.parametrize("now, sends", [(time(13, 44, 59), True), (time(13, 45), False)])
def test_the_day_session_ends_at_1345(now, sends):
    broker = FakeBroker()
    _exit(broker, _record(lots=2), now=now)
    assert bool(broker.orders) is sends


def test_a_retry_that_would_go_out_after_the_close_is_not_sent():
    """送不出去的單隔 60 秒重試。重試落在 13:45 之後就不送了，改發告警。"""
    broker = FakeBroker(order_error=[OrderFailed("主機忙"), OrderFailed("主機忙")])
    _, notifier = _exit(broker, _record(lots=2), now=time(13, 43, 30))
    assert len(broker.orders) == 2, "第三次落在 13:45:30，不可以送"
    assert "賣出 2 口 MTX08" in notifier.text, notifier.text


@pytest.mark.parametrize("query_result, lots_text", [(2, "賣出 2 口"), (None, "0～2 口")],
                         ids=["查到", "查不到"])
def test_a_late_exit_with_an_unknown_entry_looks_it_up_first(query_result, lots_text):
    broker = FakeBroker(query_result=query_result)
    _, notifier = _exit(broker, _uncertain_entry(), now=time(14, 0))
    assert broker.orders == []
    assert len(broker.query_calls) == 1
    assert lots_text in notifier.text and ENTRY_SEQ in notifier.text, notifier.text


def test_a_late_exit_that_finds_no_fill_says_nothing():
    broker = FakeBroker(query_result=0)
    outcome, notifier = _exit(broker, _uncertain_entry(), now=time(14, 0))
    assert broker.orders == [] and notifier.sent == [], notifier.text
    assert outcome.exit_code == 0


def test_a_rerun_after_the_late_exit_alert_sends_nothing():
    _exit(FakeBroker(), _record(lots=2), now=time(14, 0))
    again = FakeBroker()
    outcome, notifier = _exit(again, now=time(14, 5))
    assert again.orders == [] and notifier.sent == [], notifier.text
    assert outcome.exit_code == 0


def test_a_late_exit_alert_that_did_not_arrive_is_sent_again_without_trading():
    _exit(FakeBroker(), _record(lots=2), now=time(14, 0), notifier=DiscordDown())
    broker = FakeBroker()
    _, notifier = _exit(broker, now=time(21, 0))
    assert broker.orders == []
    assert "賣出 2 口 MTX08" in notifier.text, notifier.text


# --- 出場那班找到前一個交易日沒收掉的部位（2026-12-03，ADR-0008）---
#
# 原本出場那班只看「今天」的記錄：過了半夜才開機補跑的那一班什麼都不做，要等隔天 08:44
# 的進場那班才講。日期換了不代表部位不在——現在出場那班看到就講，非交易日也一樣。

SATURDAY = date(2026, 8, 8)


@pytest.mark.parametrize("today", [D, SATURDAY], ids=["下一個交易日", "週末"])
def test_the_exit_run_reports_a_leftover_position_without_trading(today):
    write_position(_record(trading_day=20260807, lots=2), path=state_path())
    broker = FakeBroker()
    _, notifier = _exit(broker, today=today, now=time(1, 30))
    assert broker.orders == []
    assert "沒有收掉" in notifier.text and "賣出 2 口 MTX08" in notifier.text, notifier.text
    assert ENTRY_SEQ in notifier.text, notifier.text


def test_a_leftover_reported_by_the_exit_run_is_not_reported_again_in_the_morning():
    write_position(_record(trading_day=20260807, lots=2), path=state_path())
    _exit(FakeBroker(), today=SATURDAY, now=time(10, 0))
    text = _entry(FakeBroker(script=[NO_TRADE_OPENS], contracts=CONTRACTS)).text
    assert "沒有收掉" not in text, text


def test_when_both_runs_start_together_on_a_trading_morning_only_one_alert_goes_out():
    """電腦從前一天 13:40 前一直關到今天 08:44 以後：開機時補跑的出場那班與今天的進場那班
    一起啟動，同時讀到同一筆沒收掉的部位。兩班都講就是兩則「只發一次」，照做兩次是反向新倉。
    交易日 08:40 以後由進場那班講，出場那班不講。"""
    write_position(_record(trading_day=20260807, lots=2), path=state_path())
    _, exit_said = _exit(FakeBroker(), today=D, now=time(9, 0))
    entry_said = _entry(FakeBroker(script=[NO_TRADE_OPENS], contracts=CONTRACTS))
    alerts = [p for p in exit_said.sent + entry_said.sent if "沒有收掉" in p["content"]]
    assert len(alerts) == 1, exit_said.text + entry_said.text


def test_a_leftover_on_the_contracts_last_day_says_it_stops_trading_at_1330():
    """合約今天最後交易：13:30 以後送單只會在下一個月份開新倉。"""
    write_position(_record(trading_day=20260807, last_trading_day=20260810, lots=2),
                   path=state_path())
    _, notifier = _exit(FakeBroker(), today=D, now=time(1, 30))
    assert "賣出 2 口 MTX08" in notifier.text and "13:30 停止交易" in notifier.text, notifier.text


def test_an_unknown_exit_repeated_on_a_rerun_still_names_the_range():
    """出場收不到回報的告警沒送到，重跑才再講——使用者手上沒有第一則，口數範圍一定要寫
    （沒寫口數的告警不用動作，那幾口就會留著）。"""
    broker = FakeBroker(order_error=FillUnknown("逾時", order_seq="EXIT0001"), query_result=None)
    _exit(broker, _record(lots=2), notifier=DiscordDown())
    _, second = _exit(FakeBroker())
    assert "EXIT0001" in second.text and "0～2 口" in second.text, second.text
