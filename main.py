"""OS 策略的進入點。

依 ADR-0001，本程式由排程各叫醒一次、跑完就結束，不是常駐服務。

    python main.py entry    08:44 起跑，開盤前準備好，08:45:05 讀開盤價、發訊號，08:46 送單（ADR-0006、0007）
    python main.py exit     13:40 出場（結算日 13:30）

兩班是**獨立的執行**，中間靠狀態檔溝通。早上那班異常結束時，
下午那班仍然會被排程觸發——部位不會因為早上出事就沒人管。

外部相依（broker、通知、sleep）由呼叫端傳入，不在此處建立——
測試因此能在沒有群益 COM、沒有帳號的機器上驗證整條流程。
"""

from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass, replace
# `time` 這個名字已經被標準函式庫的 time 模組佔走（給 time.sleep 用），
# 所以 datetime.time 改叫 clock——它代表的是牆上時鐘的時刻。
from datetime import date, datetime, time as clock, timedelta

import paths
import strategy
from broker import (
    BUY,
    SELL,
    FillUnknown,
    LoginFailed,
    OpenPrices,
    OrderFailed,
    OrderRequest,
    OrderResult,
    ProductListUnavailable,
    QuoteNotReady,
    TX_CODE,
    to_yyyymmdd,
)
from calendar_tw import is_trading_day
from housekeeping import purge_logs
from observations import (
    OBSERVATIONS_PATH,
    Observation,
    ObservationConflict,
    append_observation,
)
from reconcile import run_reconciliation
from state import (
    BY_EXIT,
    BY_SETTLEMENT,
    CONFIRMED,
    STATE_PATH,
    UNCERTAIN,
    UNCERTAIN_ENTRY,
    UNCERTAIN_EXIT,
    PositionRecord,
    StateCorrupted,
    clear_position,
    read_position,
    write_position,
)
from notifiers.discord import (
    build_exit_blocked_payload,
    build_exit_failed_payload,
    build_exit_record_lost_payload,
    build_exit_state_broken_payload,
    build_exit_switched_off_payload,
    build_exit_too_late_payload,
    build_exit_unknown_payload,
    build_entry_state_broken_payload,
    build_entry_too_late_payload,
    build_stale_position_payload,
    build_observation_conflict_payload,
    build_partial_exit_payload,
    build_settlement_uncertain_payload,
    build_no_signal_payload,
    build_order_failed_payload,
    build_order_not_filled_payload,
    build_signal_payload,
)
from settings import Config

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class EntryOutcome:
    """進場流程的結果。四種結局要分得開：

    | 結局 | `signal` | `skipped` | `failure` | `exit_code` |
    |------|----------|-----------|-----------|-------------|
    | 正常 | LONG / SHORT / NO_TRADE | False | None | 0 |
    | 無法判斷（資料拿不到） | None | False | 有原因 | 0 |
    | 非交易日 | None | **True** | None | 0 |
    | 致命（登入失敗等） | None | False | 有原因 | 1 |

    「不動作」是判斷出來的結果，「無法判斷」是根本沒判斷，「非交易日」是今天不營業——
    混為一談會讓故障被當成正常的一天。
    """

    signal: str | None
    opens: OpenPrices | None
    notified: bool
    exit_code: int
    failure: str | None = None
    skipped: bool = False
    contracts: dict | None = None
    is_settlement_day: bool = False


def _notify_if_enabled(config: Config, notify, payload) -> bool:
    """發一則 Discord，除非開關關著。回傳**實際上有沒有送出去**。

    ⚠️ **回傳值是事實，不是意圖。** 呼叫端拿它填 `notified`，
    而那是「使用者知道這件事了嗎」的唯一記錄——寫死成 True 的話，
    等於在結果裡埋一個假的安心（2026-08-23 修過一次）。

    收在這裡而不是各自寫一份：兩班原本各有一個逐字相同的閉包，
    於是「Discord 開關」這個接縫有兩個實作。
    """
    if not config.discord_enabled:
        logger.info("Discord 已關閉，不發送")
        return False
    return bool(notify(payload))


# ─────────────────────────────────────────────────────────────
# 進場的時間表（2026-11-23 實測後定案，理由見 ADR-0006）
#
#   08:44      排程叫醒 → 登入、查商品清單、訂閱報價、準備下單（實測約 9 秒）
#   08:45:05   第一次讀開盤價 → 拿齊就算訊號、發報、寫觀測
#   ～08:46    沒拿齊就每 1 秒重讀
#   08:46      送單（2026-11-30 起，ADR-0007；之後才拿齊就拿到就送）
#              還沒拿齊 → 重新連報價主機一次，之後每 10 秒重讀
#   界線       設定檔的 `order.entry_cutoff`（08:50）：拿不到開盤價就放棄，
#              過了它也不下單——**同一個時間管兩件事**（使用者 2026-11-23 決定合併）
#
# 實測：三個商品的第一筆成交 08:45:00.28 就到本機，所以正常日子第一次就讀得到。
# 每秒重讀沒有負擔：讀的是訂閱後推進本機元件的資料，不會打到群益的伺服器。
# ─────────────────────────────────────────────────────────────
FIRST_READ_AT = clock(8, 45, 5)
# 送單時刻（2026-11-25 使用者決定，ADR-0007）。讀價與發訊號照舊在 08:45:05，
# 單等到這一刻才送；08:46 之後才拿到開盤價就不等，拿到就送。
ORDER_AT = clock(8, 46)
# 交易日這個時刻以後，前一個交易日沒收掉的部位由當天的進場那班提醒，出場那班不講（ADR-0008）。
# 進場那班 08:44 起跑（`tools/setup_schedule.ps1`），第一件事就是這個提醒；兩班同時講的話
# 會收到兩則「只發一次」。比起跑早 4 分鐘：補跑的出場那班講完要一兩秒。
LEFTOVER_HANDOFF_AT = clock(8, 40)
FAST_RETRY_SECONDS = 1
# 從第一次讀算起 55 秒——08:45:05 開始讀的話就是到 08:46:00
FAST_RETRY_WINDOW_SECONDS = 55
SLOW_RETRY_SECONDS = 10
# 報價最少試這麼久。兩種時候用得到：
#   補跑（電腦睡著，醒來才觸發）時早就過了界線——不給它一點時間的話只會讀一次就放棄，
#     而剛訂閱的那一刻偏偏是最可能讀到不完整資料的時候。過了界線不下單，
#     但訊號與觀測記錄照常產生，所以還是值得讀到。
#   `entry_cutoff: none`（不設界線）——沒有放棄的時刻可用，就只試這麼久。
MIN_TRY_SECONDS = 60
# 取商品清單（連報價主機）失敗時的重試間隔
SETUP_RETRY_SECONDS = 10


# 正式環境的時鐘是 `broker.capital.SystemClock`（睡覺時要跑 COM 訊息幫浦，那是 broker 的事）。
# 這裡只放測試與預設用的那一個。


class _SteppedClock:
    """沒有傳入時鐘時用的：從 `now` 那一刻開始，**只有睡覺會讓時間前進**。

    這個系統原本的約定是「時間是參數，不是接縫」——測試傳一個 `now`
    和一個什麼都不做的 `sleep` 就好，不必凍結牆上時鐘。進場改成要等到 08:45:05、
    試到界線之後，流程必須能問「現在幾點」；這個時鐘讓那個約定繼續成立：
    測試照舊傳 `now` 與 `sleep`，等待與重試在虛擬時間裡瞬間走完。
    """

    def __init__(self, start: datetime, sleep):
        self._now = start
        self._sleep = sleep

    def now(self) -> datetime:
        return self._now

    def sleep(self, seconds: float) -> None:
        if seconds <= 0:
            return
        self._sleep(seconds)
        self._now += timedelta(seconds=seconds)


def _give_up_time(today: date, cutoff: clock | None, started: datetime) -> datetime:
    """報價那一側最晚試到幾點：`entry_cutoff`，但至少從 `started` 起再試 `MIN_TRY_SECONDS`。

    `cutoff is None`（設定寫 `none`）時只試 `MIN_TRY_SECONDS`。
    """
    at_least = started + timedelta(seconds=MIN_TRY_SECONDS)
    if cutoff is None:
        return at_least
    return max(datetime.combine(today, cutoff), at_least)


def _get_contracts(broker, clk, give_up: datetime) -> dict:
    """查商品清單，失敗就每 10 秒重試到 `give_up`。

    這一步也是第一次連報價主機的地方，而報價主機連不上是暫時性的——
    原本這裡只認 `ProductListUnavailable`，連線失敗拋的 `QuoteNotReady`
    會一路落到「非預期錯誤」，整天以致命錯誤結束。
    """
    attempt = 0
    while True:
        attempt += 1
        try:
            return broker.get_contracts()
        except (ProductListUnavailable, QuoteNotReady) as exc:
            now = clk.now()
            logger.warning("第 %d 次取商品清單失敗（%s）：%s", attempt, f"{now:%H:%M:%S}", exc)
            if now >= give_up:
                raise
            clk.sleep(min(SETUP_RETRY_SECONDS, (give_up - now).total_seconds()))


def _reconnect_quotes(broker) -> None:
    """重新連報價主機。連不上只記下來——接下來的重試會再給它機會。"""
    try:
        broker.reconnect_quotes()
        logger.info("已重新連上報價主機並重新訂閱")
    except QuoteNotReady as exc:
        logger.warning("重新連線報價主機失敗：%s（照樣繼續重試）", exc)


def _sleep_until(clk, today: date, at: clock, what: str) -> None:
    """睡到今天的 `at` 再 `what`；已經過了（補跑、前一步拖慢）就不睡。"""
    wait = (datetime.combine(today, at) - clk.now()).total_seconds()
    if wait > 0:
        logger.info("等到 %s %s", at.strftime("%H:%M:%S"), what)
        clk.sleep(wait)


def _fetch_open_prices(broker, clk, today: date, cutoff: clock | None,
                       trading_day: int) -> OpenPrices:
    """等到 08:45:05 讀開盤價，沒拿齊就照時間表重試到 `cutoff`（設定的 `entry_cutoff`）。

    試到最後仍未就緒 → 讓最後一個 QuoteNotReady 冒出去，由呼叫端發「今日無訊號」。
    其他例外（COM 壞了之類）不重試，直接往外拋。

    時間表的幾個「從哪裡起算」是刻意的（2026-11-23 code review 後寫明）：
    - 每秒重讀的 55 秒與最少試 `MIN_TRY_SECONDS`，都從**第一次讀**起算，不是看牆上時鐘。
      正常日子第一次讀就在 08:45:05，兩者一樣；起跑或查商品清單拖慢時，
      這樣才不會一開始讀就已經「過了快速重讀期」或「過了界線」而只讀一次。
      代價是讀價最晚可能超過界線一點點——過了界線不下單，沒有資金風險。
    - 重連只由這裡主動做一次。重連失敗時，之後每一次讀價 broker 都會自己再試著連
      （見 `CapitalBroker.reconnect_quotes`）——連線真的斷了，繼續試是對的。
    """
    _sleep_until(clk, today, FIRST_READ_AT, "讀開盤價")

    read_start = clk.now()
    fast_until = read_start + timedelta(seconds=FAST_RETRY_WINDOW_SECONDS)
    give_up = _give_up_time(today, cutoff, read_start)
    reconnected = False
    attempt = 0
    while True:
        attempt += 1
        try:
            return broker.get_open_prices(expected_trading_day=trading_day)
        except QuoteNotReady as exc:
            now = clk.now()
            logger.warning("第 %d 次取開盤價未就緒（%s）：%s", attempt, f"{now:%H:%M:%S}", exc)
            if now >= give_up:
                raise
            if now >= fast_until and not reconnected:
                reconnected = True
                _reconnect_quotes(broker)
                continue
            interval = FAST_RETRY_SECONDS if now < fast_until else SLOW_RETRY_SECONDS
            clk.sleep(min(interval, (give_up - now).total_seconds()))


_SIDE_BY_SIGNAL = {strategy.LONG: BUY, strategy.SHORT: SELL}


def _place_entry_order(
    config: Config, broker, side: str, contracts: dict, today: date, state_path: str
) -> OrderResult:
    """送出 `side` 方向的進場委託，成交後寫入狀態檔。

    ⚠️ **這是整個系統唯一會動到錢的地方。**

    要不要送，全部在呼叫端決定好才走到這裡：**今天已經進過場**、**狀態檔讀不懂**
    （都在 `run_entry` 的更前面——依 SPEC 的進場流程，重複執行保護是第 2 步，排在登入
    與發報之前；放到這裡才檢查的話，重跑會再發一則一模一樣的 Discord）、**開關關著或
    訊號不動作**（`_run_strategy` 算一次 `side`，2026-11-30 起不再在這裡重問），以及
    **這一班太晚了**（呼叫這裡的前一段，位置刻意排在發報與觀測之後，那兩件事不該因為
    晚了而消失）。
    """
    contract = contracts[config.order_product]
    if contract.has_expired(today):
        # 下單代碼是「商品代號＋月份兩碼」的形式，群益在該月過期時會自動改送
        # 隔年同月且不報錯。寧可今天不交易，也不要交易到隔年的合約。
        raise OrderFailed(
            f"{contract.code} 的最後交易日 {contract.last_trading_day} 已過，"
            "不送出委託（過期的月份代碼會被自動改成隔年同月）"
        )

    request = OrderRequest(
        product=config.order_product,
        # 下單代碼與報價代碼是兩回事（MTX08 vs MTX00AM），來源同樣是商品清單。
        order_code=contract.order_code,
        # 年月來自商品清單。群益的月份代碼過期時會自動改送隔年同月，指名年月才擋得住。
        contract_month=contract.contract_month,
        side=side,
        lots=config.order_lots,
    )
    logger.info("送出委託 %s（%s）%s %d 口 %s",
                request.order_code, request.product, request.side,
                request.lots, request.contract_month)
    try:
        result = broker.place_order(request)
    except FillUnknown as exc:
        # **委託送出去了，但不知道成交幾口。**
        #
        # ⚠️ **先寫檔，再查詢。順序不可以反。**
        #    查詢是補救措施，而寫檔是「我送了一張單」這個既成事實的唯一記錄。
        #    先查的話，查詢那一步若拋出任何東西（連線、COM、假 broker 的斷言），
        #    例外會帶著整個函式離開而**什麼都沒寫**——13:40 那班會以為今天沒進場，
        #    帳上的部位直接進夜盤，而早上的 Discord 還說「委託沒有送出去」。
        #    （2026-08-19 code-review 抓到：ticket 09 初版把順序寫反了。）
        record = PositionRecord(
                trading_day=to_yyyymmdd(today),
                product=request.product,
                order_code=request.order_code,
                contract_month=request.contract_month,
                side=request.side,
                lots=None,                       # 成交幾口不知道，不是 0
                requested_lots=request.lots,     # 但送出去幾口是知道的——曝險上界
                last_trading_day=contract.last_trading_day,
                status=UNCERTAIN,
                uncertain_stage=UNCERTAIN_ENTRY,  # 不確定的是**進場**那一筆
                order_seq=exc.order_seq,         # 讓使用者能在券商 APP 直接查到那一筆
        )
        write_position(record, path=state_path)

        # 記錄寫好了，現在才問（ticket 09）。推播與查詢走不同元件、不同連線、
        # 不同通訊方式，失效原因幾乎不重疊——推播沒來最可能的解釋是
        # 「推播管線壞了」，而那正是查詢救得起來的情況。
        lots = _look_up_fill(broker, exc, requested_lots=request.lots,
                             trading_day=to_yyyymmdd(today))
        if lots is not None:
            if lots == 0:
                # **確定沒成交**——與「查不到」是完全不同的答案。
                # 清掉剛才那筆記錄：下午沒有東西要平，留著它會去平一個
                # 不存在的部位，那筆反向委託會變成新倉。
                logger.warning("成交查詢確認未成交（0 口），清除狀態檔")
                clear_position(path=state_path)
                return OrderResult(filled_lots=0, order_seq=exc.order_seq)
            write_position(
                replace(record, lots=lots, status=CONFIRMED, uncertain_stage=""),
                path=state_path,
            )
            return OrderResult(filled_lots=lots, order_seq=exc.order_seq)

        # 查詢也答不出來 → 維持「不確定」。
        # 把記錄掛在例外上帶給呼叫端。在 except 區段裡重新讀檔的話，
        # 那次讀本身可能拋 StateCorrupted，於是例外逃出 run_entry 而一則通知都不發。
        exc.record = record
        raise

    if result.filled_lots <= 0:
        # 完全沒成交就沒有部位。寫下記錄的話，下午會去平一個不存在的東西，
        # 而那筆反向委託會變成新倉。
        logger.warning("委託未成交（0 口），不寫入狀態檔")
        return result

    write_position(
        PositionRecord(
            trading_day=to_yyyymmdd(today),
            product=request.product,
            order_code=request.order_code,     # 出場要用這個送反向委託
            contract_month=request.contract_month,
            side=request.side,
            lots=result.filled_lots,      # 實際成交，不是委託口數
            requested_lots=request.lots,
            # 出場那班靠這個判斷今天是不是結算日（結算日不重試）。
            # 現在寫下來，13:40 就不必再連一次報價主機去查商品清單。
            last_trading_day=contract.last_trading_day,
            order_seq=result.order_seq,
        ),
        path=state_path,
    )
    return result


def _fetch_official_opens(trading_day: int):
    """對帳的預設取數來源：期交所。

    刻意做成一個函式而不是直接 import 到模組頂層——`taifex` 會拉進 `requests`，
    而這個 import 若失敗，放在頂層會讓**整個 main.py 載不起來**（連訊號都發不出去）。
    放在這裡，失敗就只是「今天沒對到帳」。
    """
    from taifex import fetch_official_opens
    return fetch_official_opens(trading_day)


def _resolve_uncertain(broker, record) -> int | None:
    """出場前替一筆「不確定」的記錄問一次成交結果（ticket 09）。

    回 `None` 代表還是不知道 → 走 ticket 05 的老路（不送單、發 Discord 要人處理）。

    ⚠️ **刻意不收 `today`。** 查詢要問的是「**那筆委託送出的那一天**」，
    而那是 `record.trading_day`——不是今天。兩者在正常情況下相同，
    但隔夜殘留的記錄會讓它們不同，那時拿今天去查會查不到任何東西。
    初版收了 `today` 卻從未使用（介面在說謊），2026-08-23 架構檢視時拿掉。

    **登入放在這裡。** 查詢需要下單元件與帳號，而 `run_exit` 更前面那些路徑
    （非交易日、沒有今日記錄、結算日）根本不該連線。

    整段不拋例外：這是失敗路徑上的補救措施，自己再炸一次的話，
    原本只是「要人看一眼」的一天會變成整班掛掉。
    """
    try:
        broker.login()
        return broker.query_filled_lots(
            order_seq=record.order_seq,
            trading_day=record.trading_day,
            requested_lots=record.requested_lots,
        )
    except Exception as exc:  # noqa: BLE001
        logger.error("出場前的成交查詢失敗（%s）：%s", type(exc).__name__, exc)
        return None


def _look_up_fill(broker, exc: FillUnknown, *, requested_lots: int,
                  trading_day: int) -> int | None:
    """收不到成交回報時，用那筆委託**自己的序號**問券商主機成交了幾口（ticket 09）。

    進場那筆（`_place_entry_order`）與出場那筆（`run_exit`，2026-11-30 起）共用。
    回 `None` 代表還是不知道——呼叫端照舊當成「不確定」，**絕不可以當成 0**。

    ⚠️ 查到的數字比推播已經看到的成交還少，就是兩邊打架——當成不知道，不挑一個信。
       （2026-11-30 起；在那之前進場那筆會照單全收：推播看到 1 口、查詢說 0 口，
       就清掉狀態檔，那 1 口沒人管地進夜盤。）

    **不拋例外**：真的 broker 保證不拋，但這裡是失敗路徑上的補救，自己再炸一次的話
    「不確定」的一天會變成整班以 traceback 結束、一則告警都發不出去。
    """
    if not exc.order_seq:
        return None             # 送出去但沒拿到序號：沒得查
    try:
        filled = broker.query_filled_lots(
            order_seq=exc.order_seq, trading_day=trading_day, requested_lots=requested_lots,
        )
    except Exception as err:  # noqa: BLE001
        logger.error("成交查詢失敗（%s）：%s", type(err).__name__, err)
        return None
    if filled is None:
        return None
    if filled < exc.known_filled:
        logger.error("成交查詢說委託 %s 成交 %d 口，但推播已看到 %d 口——兩邊不一致，當成不知道",
                     exc.order_seq, filled, exc.known_filled)
        return None
    logger.info("成交查詢補上了答案：委託 %s 成交 %d 口（委託 %d 口）",
                exc.order_seq, filled, requested_lots)
    return filled


def _record_observation(result, opens, contracts, today: date, path: str, send) -> None:
    """留下今天這一筆觀測。**寫失敗絕不往外拋。**

    寫不進去的代價是「少對一天的帳」；讓例外冒出去的代價是**整天沒有訊號**，
    而訊號才是這個系統的主要產出。兩者不成比例。

    ⚠️ 但也不可以靜悄悄——這條路徑一旦長期失敗，隔日對帳會每天「沒東西可對」
    而安靜跳過，看起來跟一切正常一模一樣。所以失敗記 ERROR。
    """
    try:
        append_observation(
            Observation(
                trading_day=to_yyyymmdd(today),
                tx=opens.tx, mtx=opens.mtx, tmf=opens.tmf,
                signal=result.signal,
                # 只記大台的月份。三個商品的近月理應相同，不同時上面
                # 「只有部分商品到期」那條已經會以 WARNING 記錄。
                contract_month=contracts[TX_CODE].contract_month,
            ),
            path=path,
        )
    except ObservationConflict as exc:
        # 同一天出現**兩組不同的開盤價**。這不是「重複執行」那麼單純——
        # 報價來源在同一天給了兩個答案，而這個系統整個是建立在那三個數字上的。
        #
        # ⚠️ 一定要發出去。初版只記 log（code-review 2026-08-18 抓到），
        #    於是這個例外形同虛設：唯一的呼叫端把它吞掉，沒有人會知道。
        logger.error("%s", exc)
        try:
            send(build_observation_conflict_payload(to_yyyymmdd(today), str(exc)))
        except Exception as send_exc:  # noqa: BLE001
            logger.error("觀測衝突告警送不出去：%s", send_exc)
    except Exception as exc:  # noqa: BLE001
        logger.error("觀測記錄寫入失敗（%s）：%s", type(exc).__name__, exc)


def run_entry(
    config: Config,
    today: date,
    broker,
    notify,
    *,
    now: clock,
    sleep=time.sleep,
    wall_clock=None,
    state_path: str,
    observations_path: str,
    logs_path: str | None = None,
    fetch_official=None,
) -> EntryOutcome:
    """進場那一班的完整流程：策略跑完，再對前一交易日的帳。

    分成兩層是因為驗收條件要求對帳「在訊號發報與下單全部完成之後才執行」，
    而策略流程（`_run_strategy`）有 6 個提前返回的出口。逐一補會漏，
    包在外面只有一個地方要顧。兩者的差別就是**這一層多做了對帳**。

    `fetch_official` 是取官方資料的函式，預設連期交所。傳進來是為了讓測試
    餵它壞東西（斷線、缺商品、格式看不懂）而不需要真的連外。

    `wall_clock` 是有 `now()` 與 `sleep()` 的時鐘。正式環境傳 `broker.capital.SystemClock()`；
    沒傳的話用 `_SteppedClock`：從 `now` 開始、只有 `sleep` 會讓時間前進——
    測試因此照舊只要給 `now` 與一個不做事的 `sleep`。
    """
    outcome = _run_strategy(
        config, today, broker, notify,
        now=now, sleep=sleep, wall_clock=wall_clock,
        state_path=state_path, observations_path=observations_path,
    )

    # 非交易日與重複執行都不對帳（`skipped`）。
    # 非交易日的約定是「不登入、不發任何訊息」，而對帳會連外抓資料；
    # 重複執行那次的帳，同一天第一次跑的時候就對過了。
    if not outcome.skipped:
        # ⚠️ 預設取數函式**不在這裡 import**，而是包成一個延後 import 的小函式。
        #    在這裡 import 的話，`import taifex` 失敗（缺 requests 等）會直接
        #    冒出 run_entry——而那時候單已經送出去了，整班會以 traceback 結束。
        #    包進函式裡，那個失敗就落在 `run_reconciliation` 的保護傘底下，
        #    變成「對帳略過」而不是「當天掛掉」。驗收條件要的正是這個。
        #
        #    `run_reconciliation` 自己保證不拋例外，所以這裡不必再包一層 try。
        #    那個保證有測試守著（test_reconcile.py 的「絕不礙事」那一組）。
        result = run_reconciliation(
            today=to_yyyymmdd(today),
            notify=notify,
            fetch_official=fetch_official or _fetch_official_opens,
            path=observations_path,
            discord_enabled=config.discord_enabled,
        )
        days = "、".join(str(d) for d in result.checked_days)
        if not result.checked_days:
            logger.info("對帳略過：%s", result.skipped)
        elif result.mismatches:
            logger.error("對帳：%s 共 %d 項不一致", days, len(result.mismatches))
        else:
            logger.info("對帳：%s 一致", days)

        # 最後的最後：清掉超過保留期限的日誌。
        #
        # 放在這裡而不是另開一個排程，是為了少一個「換電腦時會忘記重建」的東西
        # （2026-08-21 與使用者確認）。位置與對帳一樣在所有事情之後，
        # 而且 `purge_logs` 保證不拋例外——清理不值得讓一天原本成功的
        # 執行以 traceback 收場。
        # ⚠️ 路徑由 `housekeeping` 在**呼叫時**才解析，不放在參數預設值、也不在這裡另存一份。
        #    預設值是 `def` 執行的那一刻就綁死的，之後任何人都改不動它——包含測試。那正是
        #    2026-08-23 發現「跑 pytest 會對正式的 logs/ 執行刪除」的原因。
        purge_logs(logs_path)

    return outcome


def _run_strategy(
    config: Config,
    today: date,
    broker,
    notify,
    *,
    now: clock,
    sleep=time.sleep,
    wall_clock=None,
    state_path: str,
    observations_path: str,
) -> EntryOutcome:
    """進場流程：登入 → 查商品清單 → 訂閱報價、準備下單（都在開盤前）
    → 08:45:05 取開盤價（含重試）→ 算訊號 → 發報 → 寫觀測 → 等到 08:46 → 下單。

    `notify` 是一個吃 payload、回傳是否成功的可呼叫物件。

    `state_path` / `observations_path` **刻意都沒有預設值**。給了預設值的話，
    忘記傳的測試會靜靜地讀寫專案裡真正的 `state/`——那既會污染開發機的記錄，
    也會讓測試結果取決於那些檔案當下的內容。現在忘記傳就是 TypeError。
    """

    clk = wall_clock or _SteppedClock(datetime.combine(today, now), sleep)

    def _send(payload) -> bool:
        return _notify_if_enabled(config, notify, payload)

    def _fatal(reason: str) -> EntryOutcome:
        logger.error("致命錯誤：%s", reason)
        notified = _send(build_no_signal_payload(reason, today))
        return EntryOutcome(
            signal=None, opens=None, notified=notified, exit_code=1, failure=reason
        )

    def _order_failed(reason: str, result, opens, notified: bool, **extra) -> EntryOutcome:
        """訊號算出來也發出去了，但委託沒送成功。

        `signal` 與 `opens` **照實填上**——今天確實有訊號，而且已經發出去了。
        填 None 會與 CONTEXT.md 的「無法判斷」（根本沒算出訊號）撞在一起，
        那是兩種完全不同的處境。

        `notified` 沿用訊號那一則的實際結果，不寫死——Discord 關閉時它是 False。
        `exit_code` 非 0，因為這不是預期內的一天，需要有人去看帳戶。
        """
        logger.error("%s", reason)
        _send(build_order_failed_payload(reason, today))
        return EntryOutcome(
            signal=result.signal, opens=opens, notified=notified,
            exit_code=1, failure=reason, **extra,
        )

    def _no_signal(reason: str, **extra) -> EntryOutcome:
        """今天算不出訊號，但不是程式錯誤（報價未就緒、商品清單查不到等）。

        exit_code 為 0——這些是預期內的情況，用錯誤碼會讓排程誤報。
        """
        logger.error("無法判斷：%s", reason)
        notified = _send(build_no_signal_payload(reason, today))
        return EntryOutcome(
            signal=None, opens=None, notified=notified, exit_code=0,
            failure=reason, **extra,
        )

    # 非交易日：什麼都不做，連登入都不做。
    # 「連登入都不做」是刻意的——登入失敗會發告警，而 Discord 的沉默
    # 只准有一種解釋：今天休市。發任何訊息都會破壞這個約定。
    if not is_trading_day(today):
        logger.info("%s 非交易日，靜默結束", today)
        return EntryOutcome(
            signal=None, opens=None, notified=False, exit_code=0, skipped=True
        )

    # SPEC 進場流程第 2 步：重複執行保護，排在登入與發報**之前**。
    # 放到下單那一步才檢查的話，重跑不會重複下單，卻會再發一則一模一樣的訊號。
    #
    # 讀壞掉時不在這裡爆——訊號本身還是算得出來也值得發，
    # 只是不能下單。留到第 7 步再處理（見下方 state_error）。
    try:
        existing = read_position(path=state_path)
        state_error = ""
    except StateCorrupted as exc:
        existing, state_error = None, str(exc)

    if (existing is not None
            and existing.trading_day != to_yyyymmdd(today)
            and not existing.exited
            and not existing.handed_over):
        # **前一個交易日的部位沒有收掉。只提醒，不擋交易。**
        #
        # 為什麼需要：2026-08-24 進場倉別改成「自動」之後，今天的反向委託
        # 會把帳上那口舊部位**安靜地**吃掉。在那之前「新倉」會退單（980），
        # 大聲失敗——但那是券商規則的副作用，不是我們的設計。
        #
        # 為什麼不擋：沒收掉的部位不會讓今天的交易變錯。SPEC 的部位隔離
        # 設計本來就假設帳上有別人的部位，程式進出等量、算術自然回復。
        # 停掉今天的交易是拿一個確定的損失去換一個不存在的風險。
        #
        # ⚠️ 條件精準地只認**程式自己的**部位：使用者手動買回來的那些
        #    從來沒進過狀態檔。少了 `not existing.exited`，每次正常出場
        #    的隔天都會發一則假警報——而習慣忽略某類訊息的人，
        #    就再也不會看那類訊息了。
        logger.warning("狀態檔裡有 %s 未出場的記錄（%s %s），發出提醒",
                       existing.trading_day, existing.side, existing.order_code)
        # ⚠️ **只提醒一次。** 這則寫明「買進／賣出 幾口」，而記錄要等 OS 下次成交才會
        #    被覆蓋——不記下來的話，沒成交的日子每天早上都會再叫人平一次，
        #    照做兩次就是反向新倉（2026-11-15 安全審查）。送到了才記。
        if _send(build_stale_position_payload(existing, today)):
            try:
                write_position(replace(existing, handed_over=True), path=state_path)
            except Exception as exc:  # noqa: BLE001
                logger.error("記不下「已交給使用者手動平」（%s）：%s——明天早上會再提醒一次",
                             type(exc).__name__, exc)

    if existing is not None and existing.trading_day == to_yyyymmdd(today):
        logger.info("今日已有部位記錄（%s %s %s 口，狀態 %s），不重複進場",
                    existing.product, existing.side, existing.lots, existing.status)

        if existing.uncertain_entry and not existing.exited and not existing.handed_over:
            # 早上那筆還不知道成交幾口。**只寫 log、不發訊息**（2026-12-03，ADR-0008）：
            # 這時候使用者什麼都不用做——出場那班會再查，查不到才發告警寫明要平幾口。
            # 原本這裡會再發一次「收不到成交回報，現在不要平」，那是一則叫人等的告警。
            reason = "早上送出的委託仍未確認成交，交給出場那班查"
            logger.error("%s", reason)
            return EntryOutcome(
                signal=None, opens=None, notified=False, exit_code=1, failure=reason
            )

        return EntryOutcome(
            signal=None, opens=None, notified=False, exit_code=0, skipped=True
        )

    try:
        broker.login()
    except LoginFailed as exc:
        # 登入失敗重試無用（密碼、憑證、聲明書都要人處理），直接以錯誤結束。
        return _fatal(f"登入失敗：{exc}")
    except Exception as exc:  # noqa: BLE001
        # ⚠️ 這一條不可以拿掉。COM 元件沒註冊會拋 ImportError、CreateObject 會拋 OSError，
        # 都不是 LoginFailed。少了它，例外會直接逃出 run_entry 而**一則通知都不發**——
        # 使用者會以為今天只是沒訊號，實際上程式根本沒跑起來。
        return _fatal(f"登入時發生非預期錯誤（{type(exc).__name__}）：{exc}")

    # 近月合約與結算日都來自商品清單，不由日期推算——
    # 最後交易日遇假日會順延，「每月第三個週三」那條算式抓不到（見 ticket 03）。
    try:
        contracts = _get_contracts(
            broker, clk, _give_up_time(today, config.entry_cutoff, clk.now()))
    except (ProductListUnavailable, QuoteNotReady) as exc:
        return _no_signal(str(exc))
    except Exception as exc:  # noqa: BLE001
        return _fatal(f"取商品清單時發生非預期錯誤（{type(exc).__name__}）：{exc}")

    settling = {code for code, c in contracts.items() if c.is_settlement_day(today)}
    settlement = bool(settling)
    if settling and len(settling) != len(contracts):
        # 三個台指商品的最後交易日理應相同。不同就是異常，要看得見。
        logger.warning("只有部分商品到期：%s，仍以結算日處理（提早出場較安全）", sorted(settling))
    logger.info(
        "近月合約 %s%s",
        {code: c.contract_month for code, c in contracts.items()},
        "（今天是結算日）" if settlement else "",
    )

    # ── 開盤前把能做的先做完（ADR-0006）──
    # 訂閱好的報價會一路推進本機元件；08:45:05 讀的就是那份資料。
    # 訂不起來不在這裡放棄：讀開盤價時會再訂一次，那一段有自己的重試。
    try:
        broker.subscribe_quotes()
    except QuoteNotReady as exc:
        logger.warning("開盤前訂閱報價失敗：%s（讀開盤價時會再試）", exc)
    except Exception as exc:  # noqa: BLE001
        return _fatal(f"訂閱報價時發生非預期錯誤（{type(exc).__name__}）：{exc}")

    # 下單準備（初始化、讀憑證、連回報、查帳號）約 3.3 秒，先做掉。
    # 失敗**不擋訊號**：送單時 `place_order` 會從失敗的那一步再做一次，
    # 那時還失敗才是真正的「下單失敗」，由原本那條路發告警。
    # 狀態檔讀不懂的日子不會下單（見下方 state_error），就不必準備。
    if config.auto_order_enabled and not state_error:
        try:
            broker.prepare_order()
            logger.info("下單準備完成")
        except Exception as exc:  # noqa: BLE001
            logger.error("開盤前下單準備失敗（%s）：%s。送單時會再試一次",
                         type(exc).__name__, exc)

    try:
        opens = _fetch_open_prices(
            broker, clk, today, config.entry_cutoff,
            # 報價必須屬於今天。休市或尚未換日時群益會給上一交易日的價格，
            # 而那看起來完全正常——這是唯一 L1/L2 都攔不住的錯誤。
            trading_day=to_yyyymmdd(today),
        )
    except QuoteNotReady as exc:
        return _no_signal(str(exc), contracts=contracts, is_settlement_day=settlement)
    except Exception as exc:  # noqa: BLE001
        # 非 QuoteNotReady 的例外不重試——重試 ImportError 沒有意義，只是拖時間。
        return _fatal(f"取開盤價時發生非預期錯誤（{type(exc).__name__}）：{exc}")

    logger.info("開盤價 大台=%s 小台=%s 微台=%s", opens.tx, opens.mtx, opens.tmf)
    result = strategy.compute(tx=opens.tx, mtx=opens.mtx, tmf=opens.tmf)
    logger.info("訊號=%s", result.signal)

    # 發報在下單**之前**。訊號是這個系統的主要產出，下單是附加的；
    # 下單那一步失敗時，使用者至少已經收到今天該做什麼。
    notified = _send(build_signal_payload(result, today))

    # 觀測記錄：**每個交易日都要留下一筆**，不動作與開關關著的日子也一樣。
    # 那些日子沒有部位記錄，而隔日對帳唯一的依據就是這一筆（ticket 07）。
    #
    # 位置是刻意的：
    #   發報**之後**——訊號是主要產出，不該被一個檔案寫入擋住
    #   下單**之前**——觀測是既成事實，與後面下單成不成功無關；
    #                   不動作的日子流程走到這裡就結束了，但這一行已經寫好
    _record_observation(result, opens, contracts, today, observations_path, _send)

    failed = lambda reason: _order_failed(  # noqa: E731
        reason, result=result, opens=opens, notified=notified,
        contracts=contracts, is_settlement_day=settlement,
    )

    # **今天會不會送單，在這裡決定一次**（2026-11-30）。後面的等待、時間關卡、送單都照它走。
    # 原本開關與方向在四個地方各問一次，於是本來就不會下單的日子也發過「下單失敗」
    # （狀態檔讀不懂）與「這班太晚了」（補跑＋不動作）。
    side = _SIDE_BY_SIGNAL.get(result.signal) if config.auto_order_enabled else None

    if state_error:
        # 讀不懂就不知道帳上有沒有部位，這時候下單可能變成加倉或反向新倉。
        # 不確定的時候什麼都不做，比猜一個好。本來就不會下單的日子也要講：
        # 壞掉的檔案可能藏著前一天沒平的部位，而上面的「沒有收掉」提醒因此發不出來。
        reason = f"狀態檔異常，未下單：{state_error}"
        logger.error("%s", reason)
        _send(build_entry_state_broken_payload(state_error, today, would_order=side is not None))
        return EntryOutcome(
            signal=result.signal, opens=opens, notified=notified, exit_code=1,
            failure=reason, contracts=contracts, is_settlement_day=settlement,
        )

    if side is None:
        logger.info("自動下單已關閉，只發訊號" if not config.auto_order_enabled
                    else "訊號為不動作，不送出委託")
        return EntryOutcome(
            signal=result.signal, opens=opens, notified=notified, exit_code=0,
            contracts=contracts, is_settlement_day=settlement,
        )

    # 等到送單時刻（ADR-0007）。訊號與觀測已經在上面做完——等的只有送單。
    # 位置在時間關卡**之前**：界線比的是真正要送單的那一刻。
    _sleep_until(clk, today, ORDER_AT, "送單")

    # ⚠️ **時間關卡。** 排程設了「錯過就補跑」，而這個程式沒有時鐘——
    #    停電或 Windows 強制更新重開之後，這一班會在電腦回來的那一刻觸發，
    #    然後用市價把單送出去。訊號是對的（開盤價不會變），但那是另一筆交易。
    #
    #    最壞的情況不是價格差：拖到 13:40 之後才跑的話，出場那班早就看過
    #    「今天沒有記錄」而靜默結束了，然後這裡開一個部位、寫下狀態檔，
    #    **再也沒有東西會去平它**——部位直接進夜盤。
    #
    #    位置是刻意的：**在下單之前，在發報與觀測之後**。訊號是主要產出，
    #    而觀測記錄是既成事實（開盤價確實長那樣），兩者都不該因為晚了而消失。
    #
    #    只擋真的要送的單（開關開著、訊號有方向；上面不會送單的日子已經返回）。
    #    本來就不會送單的日子再發一則「太晚了沒下單」只是噪音——它描述的是一件不會發生的事。
    #    `entry_cutoff is None` 代表使用者刻意關掉了這道關卡（設定裡寫 `none`）。
    #    關掉的後果寫在設定檔裡；這裡照他的話做，不再自己加保險。
    #
    #    比的是**現在**，不是這班開始的時刻：改成開盤前起跑之後，取開盤價可能
    #    重試好幾分鐘，補跑的那一班更可能在重試途中跨過界線。
    #
    #    這個界線同時也是取開盤價的放棄時刻（`_give_up_time`）——一個時間管兩件事，
    #    設定檔裡只有一個數字要改（2026-11-23 與使用者決定合併）。
    sending_at = clk.now().time()
    if config.entry_cutoff is not None and sending_at > config.entry_cutoff:
        # 時刻寫到秒：界線就在重試的盡頭，「08:50 才要下單，已過 08:50」會讓人看不懂
        reason = (f"這班在 {sending_at.strftime('%H:%M:%S')} 才要下單，"
                  f"已過 {config.entry_cutoff.strftime('%H:%M')} 的界線，未下單")
        logger.error("%s", reason)
        _send(build_entry_too_late_payload(
            result.signal, sending_at, config.entry_cutoff, today))
        return EntryOutcome(
            signal=result.signal, opens=opens, notified=notified, exit_code=1,
            failure=reason, contracts=contracts, is_settlement_day=settlement,
        )

    try:
        order = _place_entry_order(
            config, broker, side, contracts,
            today=today, state_path=state_path,
        )
    except FillUnknown as exc:
        # 委託送出去了，回報沒到，查詢也答不出來。「不確定」的記錄已經在
        # `_place_entry_order` 裡寫好了，出場那班會先用委託序號再查一次。
        # **只寫 log、不發訊息**（2026-12-03，ADR-0008）：這時候使用者什麼都不用做；
        # 出場那班也查不到，才發一則告警寫明要平幾口。原本這裡會發「收不到成交回報，
        # 現在不要平，13:40 會先查」——一則叫人等的告警。
        logger.error("成交回報未確認，交給出場那班查：%s", exc)
        return EntryOutcome(
            signal=result.signal, opens=opens, notified=notified, exit_code=1,
            failure=f"成交回報未確認：{exc}",
            contracts=contracts, is_settlement_day=settlement,
        )
    except OrderFailed as exc:
        return failed(f"委託送出失敗：{exc}")
    except Exception as exc:  # noqa: BLE001
        # 與登入那一段同樣的理由：COM 壞掉時拋的不是 OrderFailed，
        # 少了這一條，例外會逃出去而使用者只看到訊號、以為單下好了。
        return failed(f"下單時發生非預期錯誤（{type(exc).__name__}）：{exc}")

    if order.filled_lots <= 0:
        # **送出了但 0 口成交。** OS 今天沒有部位，下午那班也不會動作——
        # 而使用者手上只有早上那則訊號，自然以為已經進場。原本這裡只記一行 log
        # 並以 0 結束（2026-11-23 檢視時發現），現在一定要講出來。
        reason = "委託送出了但 0 口成交，今天沒有部位"
        logger.error("%s", reason)
        _send(build_order_not_filled_payload(config.order_product, config.order_lots, today))
        return EntryOutcome(
            signal=result.signal, opens=opens, notified=notified, exit_code=1,
            failure=reason, contracts=contracts, is_settlement_day=settlement,
        )

    return EntryOutcome(
        signal=result.signal, opens=opens, notified=notified, exit_code=0,
        contracts=contracts, is_settlement_day=settlement,
    )


# 日盤收盤。**出場那班只在這之前送平倉單**（2026-12-03，ADR-0008）。
# 過了這個時刻還沒平（13:40 那班沒跑、開機後才補跑，或重試拖過收盤），一律不送單，
# 發一則告警寫明要平幾口。原本補跑當下就送：13:45 前在日盤平、兩盤之間送不出去、
# 15:00 後在夜盤平（從沒實測過）——使用者猜不到程式會不會、什麼時候動手，
# 告警就只能叫他「不要自己平，等程式」。
DAY_SESSION_CLOSE = clock(13, 45)


@dataclass(frozen=True)
class ExitOutcome:
    """出場流程的結果。

    | 結局 | `exited` | `remaining` | `exit_code` |
    |------|----------|-------------|-------------|
    | 沒事做（無記錄／已出場） | False | 0 | 0 |
    | 完全平掉 | **True** | 0 | 0 |
    | 部分平掉 | False | 剩幾口 | 1 |
    | 完全失敗 | False | 全部 | 1 |
    | 日盤收盤後才要平，交給使用者 | False | 全部 | 1 |
    | 前一個交易日沒收掉，交給使用者 | False | 全部（不確定時 None；合約已結算 0） | 1 |
    | 前一個交易日沒收掉，交給當天進場那班講 | False | 0 | 0 |
    | 狀態檔讀不懂，照備份交給使用者 | False | 全部（不確定時 None；合約已結算 0） | 1 |
    | 狀態檔讀不懂，備份寫著沒有要平的（修好檔案） | False | 0 | 0 |
    | 狀態檔讀不懂，連備份都沒有 | False | None | 1 |
    | 不確定，拒絕出場 | False | 不知道（None） | 1 |

    `exited` 只有**全部平掉**才是 True。部分成交不算——標成 True 的話，
    隔日對帳會以為一切正常，而殘留的口數還在帳上。
    """

    exited: bool
    remaining: int | None
    notified: bool
    exit_code: int
    failure: str | None = None
    skipped: bool = False


# 出場委託**確定沒送出去**（OrderFailed）時重試幾次、間隔幾秒——SPEC 第 25 條。
# 原本放在設定檔的 `quote.retry_*`，與進場共用；進場改用固定時間表之後（ADR-0006）
# 只剩這裡在用，2026-11-23 改成常數、從設定檔拿掉（舊設定檔留著那兩個鍵也不會出錯）。
# ⚠️ 間隔設成 0 等於取消整個機制——三次會在毫秒內燒完。間隔比次數重要。
EXIT_RETRY_ATTEMPTS = 3
EXIT_RETRY_SECONDS = 60


def run_exit(
    config: Config,
    today: date,
    broker,
    notify,
    *,
    now: clock,
    sleep=time.sleep,
    wall_clock=None,
    state_path: str,
) -> ExitOutcome:
    """出場流程：讀狀態檔 → 送出等量反向委託 → 更新狀態檔。

    刻意**不查商品清單**：下單代碼與最後交易日在早上進場時就寫進狀態檔了。
    13:40 再去連一次報價主機只是多一個會失敗的地方，而那時候失敗的代價是部位過夜。

    **只在日盤送單**（`DAY_SESSION_CLOSE`，ADR-0008）。其他時候發現 OS 的部位還沒平——
    日盤收盤後才補跑、或是前一個交易日留下的——一律不送單，發一則告警寫明要平幾口。

    `now` 是這班開始的時刻；`wall_clock` 同 `run_entry`（正式環境傳 `SystemClock()`，
    沒傳就從 `now` 開始、只有 `sleep` 會讓時間前進）。送單前看的是**當下**的時刻：
    送不出去的單隔 60 秒重試，13:43 開始的那一班，第三次就落在收盤後。
    """
    clk = wall_clock or _SteppedClock(datetime.combine(today, now), sleep)

    def _finish(payload=None, *, remaining, exited=False,
                failure=None, skipped=False) -> ExitOutcome:
        """**出場那班唯一的出口。**

        它代表一條規則：**有東西要講 ⟺ 非零結束碼**。
        每一個出口都滿足它（`tests/test_main_exit.py` 的情境表逐一列出），而在 2026-08-23 架構檢視之前，那條規則
        在程式裡沒有任何一處代表它——`ExitOutcome` 被直接建了 12 次，
        於是 `b6187c0`／`fd4bd04` 兩次改動都得挨個出口去對。

        ⚠️ 精確一點：不變量是「**有東西要講**」（`payload is not None`），
        不是「講成功了」。Discord 關閉時 `notified` 會是 False，
        但 `exit_code` 仍然是 1——那一天仍然有事情不對勁，
        只是使用者沒被通知到。寫成「notified ⟺ exit_code」的話，
        關掉 Discord 會讓所有異常的一天看起來都正常。

        2026-11-15～12-03 有過一個例外 `note`（講了但不算有事）：早上「收不到成交回報」
        那天 13:40 查到答案時回的「✅ 早上那筆查到了」。早上那則拿掉之後它也跟著拿掉。
        """
        return ExitOutcome(
            exited=exited,
            remaining=remaining,
            notified=(_notify_if_enabled(config, notify, payload)
                      if payload is not None else False),
            exit_code=0 if payload is None else 1,
            failure=failure,
            skipped=skipped,
        )

    def _quiet() -> ExitOutcome:
        """今天沒有事情要做，也沒有事情要講。"""
        return _finish(remaining=0, skipped=True)

    def _hand_over(payload, record, *, remaining, failure) -> ExitOutcome:
        """發出一則要使用者手動平倉的告警，**送到了**就把這些口數記成交給他（`handed_over`）。

        記下來之後，重跑出場不再送單、也不再叫他平一次，隔天早上也不再提醒——
        他照第一則平過，再平一次就是反向新倉（SPEC 使用者故事 46）。
        沒送到就不記：他不知道這件事，重跑或隔天早上的提醒還要能接手。

        寫檔失敗不往外拋：告警已經送出去了，那才是這一班最重要的事。
        """
        outcome = _finish(payload, remaining=remaining, failure=failure)
        if outcome.notified:
            try:
                write_position(replace(record, handed_over=True), path=state_path)
            except Exception as exc:  # noqa: BLE001
                logger.error("記不下「已交給使用者手動平」（%s）：%s——重跑出場可能再送一次單",
                             type(exc).__name__, exc)
        return outcome

    def _hand_over_if_day_session_closed(record) -> ExitOutcome | None:
        """日盤收了就不送單，發告警交給使用者並回傳結果（ADR-0008）；還沒收就回 `None`。"""
        at = clk.now().time()
        if at < DAY_SESSION_CLOSE:
            return None
        reason = f"{at.strftime('%H:%M:%S')} 才要平倉，日盤已收盤，未送單"
        logger.error("%s", reason)
        return _hand_over(build_exit_too_late_payload(record, at, today),
                          record, remaining=record.lots, failure=reason)

    try:
        record = read_position(path=state_path)
    except StateCorrupted as exc:
        # 讀不懂就**不送單**：正式檔壞了，就不確定備份還是不是現況，照它送單可能平掉
        # 不存在的東西（＝開出反向新倉）。交給人，用備份寫明要平幾口（2026-12-05）。
        reason = f"狀態檔異常，未出場：{exc}"
        last_good = exc.last_good
        if last_good is None:
            if not is_trading_day(today):
                # 非交易日不講：下一個交易日的兩班都會讀到同一個壞檔、照常告警。
                logger.error("%s；%s 非交易日，留給下一個交易日", reason, today)
                return _quiet()
            # 連備份都沒有：只能叫人回電腦前翻 log（重跑會再發，記不下「已交給使用者」）。
            logger.error("%s", reason)
            return _finish(build_exit_record_lost_payload(reason, today),
                           remaining=None, failure=reason)
        logger.error("%s", reason)
        if last_good.exited or last_good.handed_over:
            # 沒有要平的。用備份把狀態檔修好，明天早上的進場那班才不會又讀不懂、停手一天。
            logger.info("備份寫著沒有要平的部位，用它修好狀態檔")
            try:
                write_position(last_good, path=state_path)
            except Exception as write_exc:  # noqa: BLE001
                logger.error("狀態檔修不好（%s）：%s", type(write_exc).__name__, write_exc)
            return _quiet()
        # 送到了就照備份寫回、記成交給使用者：狀態檔順便修好，重跑也不會再叫人平一次。
        # 備份是前一個交易日的、而且已過 08:40，也由這一班講——不同於下面 1b 的交接
        # （ADR-0008）：進場那班讀到壞檔不看備份，只發不帶口數的「狀態檔讀不懂」，
        # 不會有兩則「只發一次」。非交易日也講，跟檔案正常時的「前一個交易日沒收掉」一樣。
        return _hand_over(build_exit_state_broken_payload(last_good, reason, today), last_good,
                          remaining=0 if last_good.settles_by(today) else last_good.lots,
                          failure=reason)

    if record is None:
        logger.info("沒有部位記錄，不做任何事")
        return _quiet()
    if record.handed_over:
        logger.info("部位已交給使用者手動平（告警已送出），不送單、不再告警")
        return _quiet()
    if record.exited:
        logger.info("部位已出場，不重複送單")
        return _quiet()

    if record.trading_day != to_yyyymmdd(today):
        # **前一個交易日的部位沒有收掉**（2026-12-03，ADR-0008）。那天 13:40 沒跑、
        # 這一班是過了半夜才開機補跑的，或是更晚的一班。不送單，講出來交給使用者——
        # 跟隔天早上進場那班的提醒是同一則，送到了就記成交給他（只發一次）。
        # 原本這裡只看「今天」的記錄：日期一換就什麼都不做，要等隔天 08:44 才講。
        # （比今天還晚的記錄只會來自調錯的電腦時鐘；跟進場那班一樣當成沒收掉的部位講出來。）
        if is_trading_day(today) and clk.now().time() >= LEFTOVER_HANDOFF_AT:
            # ⚠️ **交易日早上以後交給進場那班講，這一班不講。** 電腦從前一天 13:40 前一直關到
            #    今天 08:44 以後，開機時兩班一起補跑、同時讀到這筆，會各發一則「只發一次」——
            #    使用者照做兩次就是反向新倉。進場那班在交易日一定會跑，第一件事就是這個提醒。
            logger.info("%s 的部位沒有收掉；交易日 %s 以後由進場那班提醒，這一班不講",
                        record.trading_day, LEFTOVER_HANDOFF_AT.strftime("%H:%M"))
            return _quiet()
        reason = f"{record.trading_day} 的部位沒有收掉，未送單"
        logger.error("%s", reason)
        return _hand_over(build_stale_position_payload(record, today), record,
                          remaining=0 if record.has_been_settled(today) else record.lots,
                          failure=reason)

    if not is_trading_day(today):
        # 今天的記錄不會出現在非交易日（進場那班不交易）；留著守門。
        logger.info("%s 非交易日，靜默結束", today)
        return _quiet()

    if record.is_settlement_day(today):
        # **結算日不送出場委託。** 合約 13:30 就停止交易，13:40 這一班送什麼都會被拒，
        # 而未平倉部位本來就會由交易所以最後結算價現金交割——部位一定會平掉。
        #
        # 這一段刻意放在「不確定」與「開關關閉」的前面：那兩條的作用是**阻止送單**，
        # 而結算日本來就不送，走到那邊只會發出一則叫使用者去做一件做不到的事的告警
        # （「請立刻手動送出賣出 N 口」——合約已經不能交易了）。
        # 不確定的情況改由本則訊息一併講清楚。
        #
        # 代價是當日損益以現貨指數的結算價計算，與用期貨價的回測有落差。
        # 那是已知且有界的，不是風險——見 SPEC「結算日」。
        logger.info("今天是結算日，部位交由交易所現金結算，不送出場委託")
        # ⚠️ 那天的損益會與回測對不起來：最後結算價是 13:00–13:30 加權指數
        #    每筆成交價的簡單算術平均——**現貨指數，不是期貨價**。
        #    記進 log 與狀態檔的 close_reason，而**不發 Discord**：
        #    出場那班只有「有事不對勁」才推播（2026-08-21 定案），
        #    而結算日什麼都沒錯——合約到期、部位一定會被平掉、不需要人做任何事。
        logger.info("⚠️ 結算價為現貨指數平均，當日損益會與用期貨價的回測有落差")
        write_position(
            replace(record, exited=True, close_reason=BY_SETTLEMENT),
            path=state_path,
        )
        if record.is_uncertain:
            # **但這一種要講。** 部位會照樣被結算，可是早上不知道成交幾口
            # 這件事結算不會補上——使用者仍然要去對那筆帳，
            # 否則那天的損益永遠是個謎。這不是「出場成功」，是「有事不對勁」。
            return _finish(build_settlement_uncertain_payload(record, today),
                           remaining=None, exited=True,
                           failure="結算日，但不知道持有幾口")
        return _finish(remaining=0, exited=True)

    if record.uncertain_exit:
        # ⚠️ **不確定的是出場那一筆——一張單都不准再送。**
        #
        # 那筆可能已經成交了。再送一次等量反向委託，就是在已經平掉的帳上
        # 繼續賣（或買），開出一個沒人管的反向新倉。
        #
        # 而且**查詢在這裡幫不上忙**：`order_seq` 記的是出場單的序號，
        # 拿去查只會查到出場單自己的成交——看起來像「早上成交了 N 口」，
        # 那正是危險的地方（2026-08-19 code-review 實測重現）。
        #
        # 這是 `broker/__init__.py` 的 `FillUnknown` docstring 寫死的規則：
        # 可能已經成交的單，絕不可以自動再送一次。
        reason = "出場委託的成交狀況不確定，未重複送單"
        logger.error("%s", reason)
        # 走到這裡代表告警上一次沒送到（送到了就記成交給使用者，在上面就回去了）。
        return _hand_over(build_exit_unknown_payload(record, reason, today,
                                                     exit_seq=record.order_seq),
                          record, remaining=None, failure=reason)

    if record.is_uncertain:
        # 走到這裡代表不確定的是**進場**那一筆（`uncertain_entry`）。
        # 舉手投降之前先問一次（ticket 09）——早上推播沒到不代表現在也查不到，
        # 券商主機的紀錄什麼時候問都在，而推播是一次性的。
        #
        # ⚠️ **開關關著就不查。** 查詢會登入並初始化下單元件
        #    （`_ensure_order_ready`），而 SPEC 使用者故事 38 要求
        #    「只發 Discord、不下單」的模式下**完全不呼叫任何下單 API**——
        #    使用者關掉開關通常正是想切斷程式與券商的連線。
        #    查不成就照舊發「不確定」那則，訊息本身不需要 broker。
        lots = (_resolve_uncertain(broker, record)
                if config.auto_order_enabled else None)
        if lots is None:
            # 查詢也答不出來 → 走 ticket 05 定的契約：不知道持有幾口就不准下單。
            reason = "不確定持有幾口，未自動出場"
            logger.error("%s", reason)
            return _hand_over(build_exit_blocked_payload(
                                  record, today, looked_up=config.auto_order_enabled),
                              record, remaining=None, failure=reason)
        if lots == 0:
            # **確定早上沒成交**——沒有部位，今天什麼都不用做，也不必打擾人。
            # 與「查不到」是完全不同的答案。
            # 刪掉那筆「不確定」的記錄，而不是改寫成 0 口——
            # `PositionRecord` 的不變量刻意規定 CONFIRMED 必須有口數 ≥ 1，
            # 「確定沒有部位」在這套設計裡就是**沒有記錄**（進場那條也是這樣）。
            # 留著它等於讓檔案說謊：它說「不知道」，但我們已經知道了。
            logger.info("成交查詢確認早上未成交，今日無部位")
            clear_position(path=state_path)
            return _finish(remaining=0, skipped=True)
        logger.info("成交查詢補上了答案：早上成交 %d 口，照常出場", lots)
        record = replace(record, lots=lots, status=CONFIRMED, uncertain_stage="")
        write_position(record, path=state_path)

    if not config.auto_order_enabled:
        # 開關關著時進場不會寫記錄，所以「有記錄 + 開關關著」代表有人中途關掉了。
        # 不自作主張送單（使用者剛把開關關掉），但**必須講出來**——
        # 靜默結束等於讓部位過夜而沒有人知道。
        reason = "自動下單已關閉，但帳上仍有今日部位記錄，未自動出場"
        logger.error("%s", reason)
        # 走到這裡的記錄一定是已確認的（不確定的在上面就回去了），口數是知道的。
        return _hand_over(build_exit_switched_off_payload(record, today),
                          record, remaining=record.lots, failure=reason)

    request = OrderRequest(
        product=record.product,
        order_code=record.order_code,
        contract_month=record.contract_month,
        side=record.exit_side,
        lots=record.lots,
    )
    # 結算日在上面就回去了，走到這裡一定是一般交易日。
    attempts = EXIT_RETRY_ATTEMPTS

    # 日盤收了就不送單（ADR-0008）。放在登入前：不送單就不必連線。
    # 不確定的那筆在上面已經查過了，走到這裡口數是知道的，告警寫得出確切口數。
    if (stopped := _hand_over_if_day_session_closed(record)) is not None:
        return stopped

    # 登入放在重試迴圈**外面**：重試的是委託，不是身分驗證。
    # 早上不確定、剛查過成交的話這裡已經登入過，`login()` 會直接回來（2026-11-30 以前會失敗）。
    try:
        broker.login()
    except Exception as exc:  # noqa: BLE001
        reason = f"出場登入失敗：{exc}"
        logger.error("%s", reason)
        return _hand_over(build_exit_failed_payload(record, str(exc), today),
                          record, remaining=record.lots, failure=reason)

    result, last_error = None, None
    for attempt in range(1, attempts + 1):
        # 每次送之前都看一次：送不出去的單隔 60 秒重試，13:43 開始的那一班，第三次就在收盤後。
        if (stopped := _hand_over_if_day_session_closed(record)) is not None:
            return stopped
        try:
            result = broker.place_order(request)
            break
        except FillUnknown as exc:
            # ⚠️ **絕不重試。** FillUnknown 的意思是「單送出去了，可能已經成交」。
            #    再送一筆同樣大小的反向單，若第一筆其實成交了，就是平完之後繼續賣——
            #    開出一個方向相反、沒人管的新倉。而出場倉別是「自動」，券商不會擋。
            #    這條規則寫在 broker/__init__.py 的 FillUnknown docstring 裡。
            reason = f"出場委託送出了但收不到回報：{exc}"
            logger.error("%s", reason)
            # 不知道平掉沒有 → 記成「不確定」。維持 CONFIRMED 的話，記錄上會是
            # 「有 N 口、還沒出場」，那是一個看起來很確定的錯誤。
            uncertain = replace(record, lots=None, status=UNCERTAIN,
                        # **標明不確定的是出場那一筆。** 少了它，重跑時會被當成
                        # 進場的不確定去查詢與復原，然後再送一次反向委託。
                        uncertain_stage=UNCERTAIN_EXIT,
                        # **只記出場單自己的序號，沒有就留空。** 原本沒有時會留著
                        # 早上進場單的序號（`or record.order_seq`）——重跑時的告警就
                        # 叫人拿進場單去查「委託減成交」，進場單全部成交，算出 0 口要補，
                        # 部位就這樣過夜（2026-11-15 拿掉）。
                        order_seq=exc.order_seq)
            write_position(uncertain, path=state_path)
            # 記錄寫好了，現在才問（與進場同一個順序，見 `_place_entry_order`）：
            # 查詢中途出事的話，留下的是「出場不確定」，重跑不會再送單。
            filled = _look_up_fill(broker, exc, requested_lots=request.lots,
                                   trading_day=to_yyyymmdd(today))
            if filled is not None:
                # 查到了 → 照「送單有回報」的路走：全平就了結，只平一部分就交給人。
                # **不會再送單**——迴圈到這裡就結束。
                result = OrderResult(filled_lots=filled, order_seq=exc.order_seq)
                break
            return _hand_over(build_exit_unknown_payload(record, str(exc), today,
                                                         exit_seq=exc.order_seq,
                                                         known_filled=exc.known_filled),
                              uncertain, remaining=None, failure=reason)
        except OrderFailed as exc:
            # 確定沒送出去 → 重試是安全的，而且應該做。
            last_error = exc
            logger.warning("第 %d/%d 次出場失敗：%s", attempt, attempts, exc)
            if attempt < attempts:
                clk.sleep(EXIT_RETRY_SECONDS)
        except Exception as exc:  # noqa: BLE001
            last_error = exc
            logger.error("出場時發生非預期錯誤（%s）：%s", type(exc).__name__, exc)
            break

    if result is None:
        reason = f"出場委託送出失敗：{last_error}"
        return _hand_over(build_exit_failed_payload(record, str(last_error), today),
                          record, remaining=record.lots, failure=reason)

    remaining = record.lots - result.filled_lots
    if remaining > 0:
        # 部分成交**不算出場成功**。狀態檔記下還剩幾口，隔日對帳才看得到真相。
        reason = f"出場只成交 {result.filled_lots} 口，還剩 {remaining} 口"
        logger.error("%s", reason)
        left = replace(record, lots=remaining)
        write_position(left, path=state_path)
        return _hand_over(build_partial_exit_payload(record, remaining, today),
                          left, remaining=remaining, failure=reason)

    logger.info("出場完成，平掉 %d 口", result.filled_lots)
    write_position(replace(record, exited=True, close_reason=BY_EXIT), path=state_path)

    # 📌 **這裡曾經比對進出場兩筆的倉別**（新倉／平倉），兩筆一樣就告警「下午那筆沒有平到倉」。
    #    2026-11-15 拿掉：倉別是券商看**整個帳戶的淨部位**判斷的，PTS 在同一個帳戶交易同一個
    #    微台合約之後，它的單夾在 OS 兩筆之間，一切正常也會兩筆都是新倉（誤報）、出事也可能
    #    一開一平（漏報）。本來就只在 1 口時比對（2 口以上的混合單讀不出來，2026-09-02 誤報過）。
    #    它防的「早上那口在盤中被手動平掉」改由使用規則擋：盤中不要手動平 OS 的口數。

    # 例行出場不發 Discord——使用者要求每天只有一則訊息（早上那則訊號）。
    # 早上不知道成交幾口、這一班查到了答案的那天也一樣（2026-12-03 起早上不再發告警）。
    return _finish(remaining=0, exited=True)


def run_account(broker, out=print) -> int:
    """查出可下單的帳號並印出來，讓使用者抄進 `.env`。

    ⚠️ **印完整帳號，不遮罩。** 這與 `tools/verify_login.py` 的取捨相反——
    那支工具預設遮罩，因為它的用途是「貼給別人求助」；這一支的唯一用途
    就是「抄進設定檔」，遮了就沒用。所以輸出本身要帶警告。

    ⚠️ **不需要憑證。** 那正好符合新使用者的處境：憑證是後面才辦的步驟，
    總不能要求他先有憑證才查得到要填進設定裡的帳號。

    回傳結束碼——這支是給人手動跑的，錯誤要用看得懂的話印出來，
    不可以用 traceback 收場（第一次跑它的人多半帳密還沒填對）。
    """
    try:
        broker.login()
        accounts = broker.list_accounts()
    except LoginFailed as exc:
        out(f"登入失敗：{exc}")
        out("請檢查 .env 裡的 CAPITAL_USER_ID 與 CAPITAL_PASSWORD。")
        return 1
    except Exception as exc:  # noqa: BLE001
        out(f"查詢帳號時發生非預期錯誤（{type(exc).__name__}）：{exc}")
        return 1

    if not accounts:
        out("查不到任何帳號。")
        out("")
        out("最可能的原因是**期貨 API 下單聲明書還沒簽**——沒簽的話群益不會")
        out("回傳期貨帳號。請登入群益的網站或洽營業員確認，簽完隔一個工作天再試。")
        return 1

    out("")
    out(f"  {'市場':<6}{'完整帳號':<16}姓名")
    for a in accounts:
        out(f"  {a.market:<6}{a.account:<16}{a.name}")
    out("")
    out("把【市場為 TF】那一筆的完整帳號，填進 .env 的 CAPITAL_FUTURES_ACCOUNT。")
    out("⚠️ 上面是完整帳號，**不要把這個畫面貼給任何人**。")
    return 0


def _build_runtime(require_account: bool = True):
    """組裝真實相依。**這裡是唯一建立真實 broker 與 Discord 連線的地方**——

    `run_entry` / `run_exit` 都不知道自己拿到的是真的還是假的，
    測試因此能在沒有 COM 的機器上驗證整條流程。

    回傳 `(config, broker, notify)`，或在設定不全時回傳 `None`。
    """
    import settings
    from broker.capital import CapitalBroker
    from notifiers.discord import send

    raw = settings.read_raw()
    config = settings.build(raw)
    leftover = settings.obsolete_keys(raw)
    if leftover:
        # 只提醒、不擋：留著也不會怎樣，但改了它不會有任何效果，使用者該知道。
        logger.warning("設定檔裡的 %s 已經不再使用，可以刪掉（見 docs/adr/0006）",
                       "、".join(sorted(leftover)))
    user_id = settings.read_env("CAPITAL_USER_ID")
    password = settings.read_env("CAPITAL_PASSWORD")
    if not user_id or not password:
        logger.error("找不到 CAPITAL_USER_ID / CAPITAL_PASSWORD，請檢查 .env")
        return None

    account = settings.read_env("CAPITAL_FUTURES_ACCOUNT")
    # ⚠️ 查帳號那條路**不能**要求帳號——那正是它要查的東西。
    #    少了這個條件，還沒填帳號的人會被擋在「請先填帳號」，
    #    而唯一告訴他怎麼查的工具就是這一支。
    if require_account and config.auto_order_enabled and not account:
        # 開著開關卻沒帳號，等於每天跑到最後一步才失敗。早點講。
        logger.error(
            "自動下單已開啟但找不到 CAPITAL_FUTURES_ACCOUNT，"
            "請執行 tools/verify_login.py --show-account 查出後填入 .env"
        )
        return None

    logger.info("自動下單=%s 標的=%s %d 口 進場界線=%s",
                "開啟" if config.auto_order_enabled else "關閉",
                config.order_product, config.order_lots,
                config.entry_cutoff.strftime("%H:%M")
                if config.entry_cutoff else "不設限")

    webhook = settings.read_env("DISCORD_WEBHOOK_URL")
    broker = CapitalBroker(user_id, password, account=account)
    return config, broker, (lambda payload: send(payload, webhook))


def main(argv=None) -> int:
    """排程的進入點。兩班各叫一次：

        python main.py entry    08:44 起跑，08:45:05 讀開盤價，08:46 進場
        python main.py exit     13:40 出場（結算日 13:30）
        python main.py account  查出可下單的帳號（第一次設定時用）

    ⚠️ **刻意做成兩個獨立的執行**（ADR-0001）。早上那班異常結束時，
    下午那班仍然會被排程觸發——部位不會因為早上出事就沒人管。
    """
    import argparse

    parser = argparse.ArgumentParser(description="OS 策略")
    parser.add_argument("stage", choices=("entry", "exit", "account"),
                        help="entry=08:44 起跑、08:46 進場，exit=13:40 出場，"
                             "account=查出可下單的帳號（給第一次設定的人用）")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    # ⚠️ **每次執行的第一行印出這是哪一個 build。**
    #    凍結後的 traceback 沒有原始碼行，只有行號——而 main.py 最近幾週在
    #    1005–1062 行之間跳動，同一個行號在不同版本是完全不同的東西。
    #    沒有這一行，使用者回報的錯誤對不回任何一次打包。
    #    開發時沒有這個檔案，跳過即可。
    build_file = os.path.join(paths.app_root(), "BUILD.txt")
    if os.path.exists(build_file):
        try:
            with open(build_file, encoding="utf-8") as fh:
                logger.info("版本 %s", fh.readline().strip())
        except OSError:
            pass          # 讀不到版本不該擋住交易

    runtime = _build_runtime(require_account=args.stage != "account")
    if runtime is None:
        return 1
    config, broker, notify = runtime
    try:
        return _run_stage(args.stage, config, broker, notify)
    finally:
        # 收尾的回報斷線（3002）是我們自己關的，先講好，免得記成 ERROR。
        broker.close()


def _run_stage(stage: str, config, broker, notify) -> int:
    if stage == "account":
        # 手動執行的查詢，不碰狀態檔、不發 Discord、不下單。
        return run_account(broker)

    # 日期與時刻**一起取**，而且只取這一次。分兩次呼叫的話，跨午夜那一瞬間
    # 會拿到互相矛盾的兩個值。日期與起跑時刻從這裡當參數傳進流程；
    # 兩班另外都需要一個會走的時鐘：進場要等到 08:45:05、重試到 entry_cutoff、等到 08:46 送單
    # （ADR-0006、0007），出場每次送單前要看日盤收了沒有（ADR-0008）。
    started = datetime.now()
    today = started.date()
    from broker.capital import SystemClock
    if stage == "entry":
        outcome = run_entry(config, today=today, broker=broker, notify=notify,
                            now=started.time(),
                            wall_clock=SystemClock(),
                            state_path=STATE_PATH,
                            observations_path=OBSERVATIONS_PATH)
        logger.info("進場結束：訊號=%s exit_code=%s", outcome.signal, outcome.exit_code)
    else:
        outcome = run_exit(config, today=today, broker=broker, notify=notify,
                           now=started.time(), wall_clock=SystemClock(),
                           state_path=STATE_PATH)
        logger.info("出場結束：已出場=%s 殘留=%s exit_code=%s",
                    outcome.exited, outcome.remaining, outcome.exit_code)
    return outcome.exit_code


if __name__ == "__main__":
    raise SystemExit(main())
