r"""群益策略王 COM 元件的 broker 實作。

⚠️ **本模組在載入時不碰 COM。** 所有 `comtypes` 的 import 與物件建立都在函式內，
   否則未註冊 COM 的機器連 `import` 都會失敗，測試一行都跑不了（見 tests/test_capital_broker.py）。
   群益官方範例在模組層級就建立物件，**不要照抄那部分**。

這裡的每一段幾乎都是踩過坑換來的，順序不能隨意調動：

  1. `GetModule` 必須用**絕對路徑**。用相對檔名 `"SKCOM.dll"` 會拿到
     `TYPE_E_CANTLOADLIBRARY (0x80029C4A)`，因為 DLL 不在執行目錄。
     路徑從註冊表 `CLSID\...\InprocServer32` 讀，不寫死 `C:\SKCOM`。
  2. **註冊公告事件（`OnReplyMessage`）必須在登入之前**，官方明訂。
  3. **`OnShowAgreement` 也必須註冊**，否則登入後查不到聲明書狀態，
     `EnterMonitorLONG` 會回 2018——訊息說「請先簽署」，但真正的原因是
     官方列的第三種「無法取得聲明書狀態」。
  4. 登入用 `SKCenterLib_LoginSetQuote(id, pw, "Y")`，第三個參數明確啟用報價元件。
  5. `EnterMonitorLONG` 之後要等 `OnConnection` 回 `STOCKS_READY`，
     商品資料沒下載完就查詢會拿不到即時欄位。
  6. **先 `RequestStocks` 訂閱才有即時報價**。未訂閱時 `GetStockByNoLONG`
     只回得到商品名稱、昨收這類靜態欄位——開盤價會是 0，看起來像「尚未成交」。
"""

from __future__ import annotations

import logging
import os
import sys
import time
import winreg

from broker import (
    FillUnknown,
    LoginFailed,
    OpenPrices,
    OrderFailed,
    OrderRequest,
    OrderResult,
    PRODUCT_CODES,
    ProductListUnavailable,
    Quote,
    QuoteNotReady,
    build_open_prices,
)

# 線路格式的解析住在隔壁——這個檔案只管 COM 生命週期。
# 分家的理由見 `capital_wire` 的模組說明（2026-08-23 架構檢視）。
from broker.capital_wire import (
    parse_account_row,
    FillSummary,
    build_future_order_fields,
    parse_filled_lots,
    parse_order_book_no,
    parse_product_list,
    summarize_fills,
)

logger = logging.getLogger(__name__)

# SKCenterLib 的 CLSID，用來從註冊表反查 SKCOM.dll 的實際位置
_SKCENTER_CLSID = "{AC30BAB5-194A-4515-A8D3-6260749F8577}"

# 報價主機的連線狀態代碼：收到它才代表商品資料下載完成
_STOCKS_READY = 3003

# 登入回 2003 SK_WARNING_LOGIN_ALREADY「ID已登入，無需重覆登入」：已經是登入狀態，不是被拒
_LOGIN_ALREADY = 2003

# 商品清單的市場別：0 上市、1 上櫃、2 期貨、3 選擇權
_MARKET_FUTURES = 2

# 群益的價格是整數且放大 100 倍
_PRICE_SCALE = 100.0


# 官方文件：「限制每次查詢間需間隔五秒」。多留 0.5 秒緩衝。
_QUERY_INTERVAL_SECONDS = 5.5


__all__ = ["CapitalBroker", "SystemClock"]


def _resolve_dll_path() -> str:
    """從註冊表取得 SKCOM.dll 的絕對路徑。"""
    key_path = rf"CLSID\{_SKCENTER_CLSID}\InprocServer32"
    try:
        with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, key_path) as key:
            return winreg.QueryValueEx(key, "")[0]
    except FileNotFoundError as exc:
        raise LoginFailed(
            "SKCOM 元件尚未註冊。請依 docs/LOGIN_SETUP.md Step 4，"
            "以系統管理員身分執行 C:\\SKCOM\\install.bat"
        ) from exc


# `comtypes.gen` 這個套件本身，不是產生出來的說明書
_WRAPPER_PACKAGE_MARKER = "__init__.py"


def discard_generated_com_wrapper(directory: str) -> None:
    """丟掉上次產生的 SKCOM 介面定義，**逼它照這台機器的 dll 重新產生一份**。

    只有打包版需要這件事。一般執行時 comtypes 自己會比對 dll 的檔案時間，
    不合就重新產生——但那段檢查在打包版是關掉的：

        # comtypes/_tlib_version_checker.py
        if not hasattr(sys, "frozen"):      # ← 打包後整段跳過
            ...
            raise ImportError("Typelib different than module")

    ⚠️ **丟不掉就要拋例外，不可以安靜地繼續。**
       這與 `housekeeping.purge_old_logs`「絕不拋例外」刻意相反。
       清日誌失敗只是佔磁碟；帶著舊說明書繼續跑，代表可能拿對方機器的元件
       去填一個照**我們**機器格式配置的緩衝區——實測過 `SKSTOCKLONG`
       在 2.13.42 是 128 bytes、2.13.58 是 144 bytes，而取開盤價
       (`SKQuoteLib_GetStockByNoLONG`) 正是由元件寫入那個緩衝區的呼叫。
       用錯大小不會報錯，`nOpen` 在 offset 128 以下，**價格看起來完全正常**。

       拋出去會被上層接住並發 Discord，那天不交易——那是可以接受的。
       安靜地用錯的格式交易不是。
    """
    if not os.path.isdir(directory):
        return                              # 第一次執行，本來就還沒有
    for name in sorted(os.listdir(directory)):
        if name == _WRAPPER_PACKAGE_MARKER or not name.endswith(".py"):
            continue
        try:
            os.remove(os.path.join(directory, name))
        except OSError as exc:
            raise LoginFailed(
                f"丟不掉舊的 SKCOM 說明書（{name}）：{exc}。"
                "不確定它是不是照這台機器的元件產生的，因此不繼續——"
                "請關掉所有正在執行的本程式後重試。"
            ) from exc


class _ReplyEvents:
    """公告與委託回報的接收端。官方要求登入前註冊，且 OnReplyMessage 必須回傳 -1。

    **也負責記錄回報連線的真實狀態。** `SKReplyLib_ConnectByID` 回 0
    只代表「請求已受理」——連線結果是**非同步**回來的。

    ⚠️ **這個版本的回報走 Solace**，連線事件是 `OnSolaceReplyConnection` /
    `OnSolaceReplyDisconnect`（說明書 4-3-h、4-3-i），不是 `OnConnect` / `OnDisconnect`。
    2026-11-30 以前只掛了後兩個：每天都印「回報連線狀態未知」，盤中斷線也偵測不到。
    舊的兩個留著（同一個介面裡還有，元件換版時哪個會觸發說不準），行為相同。

    連線若靜默失敗，程式會照常送單、然後永遠等不到 `OnNewData`
    → 每一天都變成「不確定」→ 每天都要人介入。那正是 ticket 09 要消滅的處境。
    """

    def __init__(self) -> None:
        self.rows: list = []
        # `None` = 還不知道（事件還沒回來）。**預設不可以是 True**——
        # 樂觀的預設值等於沒有這個檢查。
        self.connected: bool | None = None
        self.connect_error = ""
        # 程式在收尾了（`CapitalBroker.close`）：之後的斷線是我們自己關的。
        self.closing = False

    def OnReplyMessage(self, bstrUserID, bstrMessages):
        return -1

    def OnNewData(self, bstrUserID, bstrData):
        self.rows.append(bstrData)

    def OnSolaceReplyConnection(self, bstrUserID, nErrorCode):
        self.connected = nErrorCode == 0
        if not self.connected:
            self.connect_error = f"回報連線失敗，代碼 {nErrorCode}"
            logger.error("%s", self.connect_error)
        else:
            logger.info("回報連線已建立")

    def OnSolaceReplyDisconnect(self, bstrUserID, nErrorCode):
        self.connected = False
        if self.closing:
            logger.info("回報連線已關閉（程式收尾，代碼 %s）", nErrorCode)
            return
        # 中途斷線與「從未連上」的後果一樣：收不到推播。
        self.connect_error = f"回報連線中斷，代碼 {nErrorCode}"
        logger.error("%s", self.connect_error)

    OnConnect = OnSolaceReplyConnection
    OnDisconnect = OnSolaceReplyDisconnect

    def OnComplete(self, bstrUserID):
        # 連上時伺服器會先補送過去的回報，補完送這個（2026-11-07 實測）。只記進 log。
        logger.info("回報回補完成")


class _CenterEvents:
    """聲明書狀態接收端。沒有它，EnterMonitorLONG 會回 2018。"""

    def OnShowAgreement(self, bstrData):
        logger.info("聲明書狀態：%s", bstrData)

    def OnTimer(self, nTime):
        pass

    def OnNotifySGXAPIOrderStatus(self, nStatus, bstrOFAccount):
        pass


class _QuoteEvents:
    """報價連線狀態與商品清單的接收端。"""

    def __init__(self) -> None:
        self.stocks_ready = False
        self.quote_updates = 0
        # 收到過報價的商品（索引）。訂閱後要等**三個都到**才讀——只等「任一個」的話，
        # 另外兩個的資料可能還在路上，讀到的開盤價是 0（2026-11-23 證實：
        # 08:50 讀到 0，同一時刻探測程式從 08:45:00.33 起就讀得到）。
        self.updated_indexes: set = set()
        self.commodity_chunks: list = []

    def OnConnection(self, nKind, nCode):
        if nKind == _STOCKS_READY:
            self.stocks_ready = True

    def OnNotifyQuoteLONG(self, sMarketNo, nIndex):
        self.quote_updates += 1
        self.updated_indexes.add(nIndex)

    def OnNotifyCommodityListWithTypeNo(self, sMarketNo, bstrCommodityData):
        # 清單很長（實測 46 萬字元），會分多次送來，全部接完再一起解析
        self.commodity_chunks.append(bstrCommodityData)

    def reset_connection(self) -> None:
        """離開報價主機後，連線與報價的狀態都要從頭來過（`reconnect_quotes` 用）。"""
        self.stocks_ready = False
        self.quote_updates = 0
        self.updated_indexes.clear()


class SystemClock:
    """正式環境給進出場流程用的時鐘：牆上時間，與**會處理 COM 事件**的睡眠。

    放在這裡而不是 `main`：broker 是群益元件唯一的出入口（SPEC 模組劃分），
    而「睡覺時要跑訊息幫浦」是 COM 的事。`main` 只知道它有 `now()` 與 `sleep()`。

    ⚠️ 睡覺時不可以只是 `time.sleep`。群益的報價、回報都是 COM 事件，
       要有人跑訊息幫浦才會被處理——開盤前那一分多鐘若完全不處理，
       事件會在佇列裡堆積，讀開盤價的那一刻才一口氣湧進來。
    """

    def now(self):
        from datetime import datetime
        return datetime.now()

    def sleep(self, seconds: float) -> None:
        if seconds <= 0:
            return
        try:
            import pythoncom
        except ImportError:          # 沒有 pywin32 的機器（只會是開發機）
            time.sleep(seconds)
            return
        deadline = time.monotonic() + seconds
        while True:
            pythoncom.PumpWaitingMessages()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            time.sleep(min(remaining, 0.05))


class CapitalBroker:
    """群益 COM 的 broker 實作。與 `broker.fake.FakeBroker` 同契約。"""

    def __init__(
        self,
        user_id: str,
        password: str,
        account: str = "",
        connect_timeout: float = 30.0,
        # 30 秒：等推播的時間。逾時**不是放棄**——會改用查詢管道補問，
        # 而且下午出場前還會再問一次（見 main._resolve_uncertain）。
        fill_timeout: float = 30.0,
    ):
        self._user_id = user_id
        self._password = password
        self._connect_timeout = connect_timeout
        self._fill_timeout = fill_timeout
        self._sk = None
        self._center = None
        self._quote = None
        self._order = None
        self._quote_events = None
        self._reply_events = None
        # 期貨帳號由 .env 明確指定，不從 OnAccount 自動挑——
        # 有多個帳號時「自動挑一個」會把單下到使用者沒預期的帳戶上。
        # 查法見 tools/verify_login.py。
        self._account = account
        self._handlers: list = []      # 事件 handler 要留著，被回收就收不到事件了
        self._logged_in = False
        self._monitoring = False
        self._subscribed = False
        self._order_ready = False
        # 下單準備的每一步各自記住做完沒有。開盤前做一次、送單時再補做時，
        # 只從失敗的那一步接著做——已經讀過的憑證再讀一次，群益回的是
        # 2005「驗章已過」，照「非 0 就是失敗」的規則會被當成失敗。
        self._order_initialized = False
        self._cert_read = False
        self._reply_requested = False
        # `logs/`：券商回覆的原始存檔寫在這裡，群益元件自己的 log 寫在底下的 `capital/`。
        # 可覆寫，讓測試用 tmp_path。
        # ⚠️ 內容未遮罩（期貨帳號、身分證字號）——`logs/` 在 .gitignore 內，
        #    且由 housekeeping.purge_old_logs 於 30 天後清除。
        from housekeeping import LOGS_PATH
        self._logs_dir = LOGS_PATH

    # --- 內部：COM 生命週期 ---

    def _ensure_com(self) -> None:
        """建立 COM 物件並註冊事件。刻意延遲到這裡，模組載入時不執行。"""
        if self._center is not None:
            return

        import comtypes.client

        if getattr(sys, "frozen", False):
            # 打包版：每次都重新產生介面定義。成本約 0.1 秒，換掉的是
            # 「拿別台機器的格式去讀這台的開盤價」那個無聲的錯誤。
            # 理由見 `discard_generated_com_wrapper`。
            discard_generated_com_wrapper(comtypes.client.gen_dir)

        comtypes.client.GetModule(_resolve_dll_path())
        import comtypes.gen.SKCOMLib as sk

        self._sk = sk
        self._center = comtypes.client.CreateObject(sk.SKCenterLib, interface=sk.ISKCenterLib)
        # 最先做（說明書 4-1-1）：元件的 log 含身分證字號，導到會被清理的 logs/capital/。
        self._redirect_component_logs()
        reply = comtypes.client.CreateObject(sk.SKReplyLib, interface=sk.ISKReplyLib)
        self._quote = comtypes.client.CreateObject(sk.SKQuoteLib, interface=sk.ISKQuoteLib)
        self._order = comtypes.client.CreateObject(sk.SKOrderLib, interface=sk.ISKOrderLib)
        self._quote_events = _QuoteEvents()
        self._reply_events = _ReplyEvents()

        # 📌 **刻意不呼叫 SKCenterLib_SetAuthority。** 不呼叫就是正式環境，
        #    那是它的預設值。
        #
        #    這裡曾經有一個 `environment` 參數可以切到「測試環境」，2026-09-03
        #    拿掉。官方文件對 SetAuthority 的說明是「(SGX 專線only)…一般客戶
        #    可忽略此部分」，而 SGX 專線要另向營業員申請——**那不是一般帳戶的
        #    模擬環境**。留著它的真正危險是「以為切到測試環境所以很安全」，
        #    而那比根本不切更糟。要驗下單就用 1 口微台在正式環境打。

        # 順序有意義：公告與聲明書都必須在登入前就有接收端
        self._handlers = [
            comtypes.client.GetEvents(reply, self._reply_events),
            comtypes.client.GetEvents(self._center, _CenterEvents()),
            comtypes.client.GetEvents(self._quote, self._quote_events),
        ]
        self._reply = reply

    def _redirect_component_logs(self) -> None:
        """把群益元件自己寫的 log 導到 `logs/capital/`（2026-11-30，照 invest-PTS 的做法）。

        不設定的話它寫進「執行檔所在目錄」的 `CapitalLog\\`——用 venv 跑時是 Python 的安裝目錄，
        不在 `logs/` 底下，從 2026-08-06 起沒人清過。導進 `logs/` 之後就跟著 30 天清理走
        （元件可能在底下再建一層，`housekeeping.purge_old_logs` 會往下找）。

        失敗只記 error、不擋登入：log 寫錯地方是個資保存期限的問題，不會讓交易出錯。
        """
        log_dir = os.path.join(self._logs_dir, "capital")
        try:
            os.makedirs(log_dir, exist_ok=True)
            code = self._center.SKCenterLib_SetLogPath(log_dir)
        except Exception as exc:  # noqa: BLE001
            logger.error("群益元件的 log 導不到 %s（%s：%s），它會寫回執行檔所在目錄",
                         log_dir, type(exc).__name__, exc)
            return
        if code != 0:
            logger.error("群益元件的 log 路徑設定失敗（%s），它會寫回執行檔所在目錄",
                         self._message(code))

    def _pump_until(self, predicate, seconds: float) -> bool:
        """COM 事件需要訊息幫浦才會觸發。官方範例靠 tkinter 的 mainloop，我們自己打。"""
        import pythoncom

        deadline = time.time() + seconds
        while time.time() < deadline:
            pythoncom.PumpWaitingMessages()
            if predicate():
                return True
            time.sleep(0.05)
        return False

    def _pump_for(self, seconds: float) -> None:
        """單純打滿指定秒數的訊息幫浦，不等待任何條件。"""
        self._pump_until(lambda: False, seconds)

    def _message(self, code: int) -> str:
        return f"代碼 {code}：{self._center.SKCenterLib_GetReturnCodeMessage(code)}"

    # --- 對外契約 ---

    def close(self) -> None:
        """這支程式用完 broker 了。之後的回報斷線記成正常關閉，不是錯誤。

        群益元件在 Python 回收它的時候（`main()` 結束那一刻）斷開回報連線，送來
        `OnSolaceReplyDisconnect` 代碼 3002（SK_SUBJECT_CONNECTION_DISCONNECT「斷線」）。
        2026-12-03 以前沒有這一步，每班 log 的最後一行都是「[ERROR] 回報連線中斷，代碼 3002」
        ——每天一行假的 ERROR，會讓人習慣忽略真的斷線。3002 本身分不出是誰關的，
        所以要先講好。元件本身照舊交給 Python 回收：放掉的時機與順序跟以前完全一樣。
        """
        if self._reply_events is not None:
            self._reply_events.closing = True

    def login(self) -> None:
        """**只做身分驗證**。失敗一律 raise LoginFailed（重試無用，要人處理）。

        **可以叫第二次**：已經登入就直接回來。出場那班在「早上不確定」的日子會叫兩次——
        先為了查成交（`main._resolve_uncertain`），查到口數後送單前又一次。
        群益對第二次回 2003 SK_WARNING_LOGIN_ALREADY「ID已登入，無需重覆登入」
        （說明書 3.登入）；在 2026-11-30 以前它被當成失敗，查到答案的那天反而變成
        「出場登入失敗」、交給使用者手動平。假 broker 本來就可以重複登入。

        ⚠️ 報價主機的連線**刻意不放在這裡**。那是會暫時性失敗的東西
        （主機忙、網路抖動），歸類成 LoginFailed 會讓它跳過重試階梯直接以錯誤結束——
        一次小抖動就會賠掉整天的訊號。它屬於報價那一側的可重試範圍
        （`QuoteNotReady`，由 `main` 的取商品清單與取開盤價兩段重試）。
        """
        if self._logged_in:
            return
        self._ensure_com()

        # 第三個參數 "Y" 才會啟用報價元件
        code = self._center.SKCenterLib_LoginSetQuote(self._user_id, self._password, "Y")
        if code not in (0, _LOGIN_ALREADY):
            raise LoginFailed(self._message(code))
        if code == _LOGIN_ALREADY:
            logger.info("群益已是登入狀態（%s）", self._message(code))
        else:
            logger.info("群益登入成功")

        # 聲明書狀態是登入後非同步查回來的，沒等它就連報價主機會拿到 2018
        self._center.SKCenterLib_RequestAgreement(self._user_id)
        self._pump_for(2.0)
        # 最後才記：上面任何一步拋出例外，下一次 login() 會從頭再做一次
        # （那時群益回 2003，照樣算登入成功，聲明書也會再查一次）。
        self._logged_in = True

    def _ensure_quote_connection(self) -> None:
        """連上報價主機並訂閱三個商品。失敗一律 QuoteNotReady——這些都值得重試。"""
        if self._monitoring:
            return

        code = self._quote.SKQuoteLib_EnterMonitorLONG()
        if code != 0:
            raise QuoteNotReady(f"連線報價主機失敗，{self._message(code)}")
        if not self._pump_until(lambda: self._quote_events.stocks_ready, self._connect_timeout):
            raise QuoteNotReady(f"{self._connect_timeout:.0f} 秒內未收到商品資料就緒通知")
        logger.info("報價主機連線完成")
        self._monitoring = True

    def get_contracts(self, wait: float = 8.0) -> dict:
        """查商品清單，取出三個商品的近月合約與最後交易日。

        近月連續代碼（`TX00AM` 等）在清單裡本身就帶最後交易日，不必自己挑月份。
        結算日當天它仍指向即將到期的那個合約——那正是我們要的，因為該合約
        當天 13:30 才停止交易，出場必須用它。

        市場別 2 = 期貨（0 上市、1 上櫃、3 選擇權）。
        """
        if not self._logged_in:
            raise ProductListUnavailable("尚未登入")

        self._ensure_quote_connection()
        self._quote_events.commodity_chunks.clear()

        code = self._quote.SKQuoteLib_RequestStockList(_MARKET_FUTURES)
        if code != 0:
            raise ProductListUnavailable(f"查詢商品清單失敗，{self._message(code)}")

        # 清單分多次送達。用「解析得出來」當停止條件，而不是「字串裡看得到代碼」——
        # 後者在分塊邊界剛好切在某一列中間時會誤判成收齊，拿到截斷的資料。
        parsed: dict = {}

        def _parsed_ok() -> bool:
            nonlocal parsed
            try:
                parsed = parse_product_list("".join(self._quote_events.commodity_chunks))
                return True
            except ProductListUnavailable:
                return False

        if not self._pump_until(_parsed_ok, wait):
            raise ProductListUnavailable(f"{wait:.0f} 秒內未取得完整商品清單")
        return parsed

    def query_filled_lots(
        self, *, order_seq: str, trading_day: int, requested_lots: int,
        sleep=time.sleep,
    ) -> int | None:
        """推播收不到時的後備管道：**主動問券商主機**這筆委託成交了幾口。

        回 `None` 代表「還是不知道」——上層維持「不確定」的處理（發 Discord
        要人看帳戶）。**絕不可以把 `None` 當成 0。**

        走兩段是被迫的（2026-08-19 實測）：委託序號只在 `GetOrderReport` 裡，
        `GetFulfillReport` 沒有。所以先用序號換出委託書號，再拿它去比對成交。

        ⚠️ **中間一定要隔五秒**，官方文件明載「限制每次查詢間需間隔五秒」。
        這條後備路徑因此最少要 5 秒——進場那班（08:46 下單，界線 08:50）還很寬裕，但別搬到更緊的時窗。

        **這個函式不拋例外。** 它是失敗路徑上的補救措施，自己再炸一次的話，
        原本只是「不確定」的一天會變成整班掛掉。
        """
        try:
            self._ensure_order_ready()
            if not self._account:
                logger.warning("沒有期貨帳號，無法查詢成交")
                return None

            raw = self._order.GetOrderReport(self._user_id, self._account, 1)
            book_no = parse_order_book_no(raw or "", order_seq, trading_day)
            if not book_no:
                logger.info("委託查詢找不到序號 %s 的委託書號", order_seq)
                return None
            logger.info("委託 %s 的委託書號為 %s", order_seq, book_no)

            sleep(_QUERY_INTERVAL_SECONDS)

            raw = self._order.GetFulfillReport(self._user_id, self._account, 1)
            lots = parse_filled_lots(raw or "", book_no, trading_day, requested_lots)
            if lots is None:
                logger.info("成交查詢認不出委託書號 %s 的成交列", book_no)
            else:
                logger.info("成交查詢：委託書號 %s 成交 %d 口", book_no, lots)
            return lots
        except Exception as exc:  # noqa: BLE001
            logger.error("成交查詢失敗（%s）：%s", type(exc).__name__, exc)
            return None

    def list_accounts(self) -> list:
        """查出這個登入帳號底下有哪些可下單的帳戶。

        給**還沒填 `CAPITAL_FUTURES_ACCOUNT`** 的人用。在 2026-09-02 之前，
        取得那個值的唯一指引是 `tools/verify_login.py --show-account`——
        而那支程式不在交付包裡，等於把收到程式的人導進死路。

        ⚠️ **不讀憑證。** 查帳號不需要它（`verify_login` 一直都是這樣做的），
        而那正好符合新使用者的處境：憑證是後面才辦的步驟，總不能要求他
        先有憑證才查得到要填進設定裡的帳號。

        ⚠️ **事件接收端用完就放掉。** 它只在這條路上存在，不會留在每天下單的
        那條路徑上——那條路是唯一會動到錢的地方，不該為了一個查詢功能多掛東西。
        """
        if not self._logged_in:
            raise LoginFailed("尚未登入")

        import comtypes.client

        class _AccountSink:
            def __init__(self):
                self.rows: list[str] = []

            def OnAccount(self, bstrLogInID, bstrAccountData):
                self.rows.append(bstrAccountData)

        sink = _AccountSink()
        handler = comtypes.client.GetEvents(self._order, sink)
        try:
            code = self._order.SKOrderLib_Initialize()
            if code != 0:
                raise LoginFailed(f"下單元件初始化失敗，{self._message(code)}")
            code = self._order.GetUserAccount()
            if code != 0:
                raise LoginFailed(f"查詢帳號失敗，{self._message(code)}")
            self._pump_until(lambda: bool(sink.rows), 5.0)
        finally:
            del handler

        accounts = [a for a in (parse_account_row(r) for r in sink.rows) if a]
        logger.info("查到 %d 個帳號（原始 %d 列）", len(accounts), len(sink.rows))
        return accounts

    def _ensure_order_ready(self) -> None:
        """初始化下單元件、連上回報、取得期貨帳號。

        ⚠️ **刻意不在 `login()` 裡做。** 自動下單關閉時整條路徑都不該被走到——
        下單元件初始化失敗會變成致命錯誤，而那天其實只需要發訊號。
        """
        if self._order_ready:
            return

        if not self._order_initialized:
            code = self._order.SKOrderLib_Initialize()
            if code != 0:
                raise OrderFailed(f"下單元件初始化失敗，{self._message(code)}")
            self._order_initialized = True

        # ⚠️ **讀憑證。少了這一步，送出委託會被回 1038 SK_ERROR_CERT_NOT_VERIFIED。**
        #
        # 2026-08-21 實機里程碑第一次真的送出委託時就是被這個擋下的。憑證本身
        # 完全正常——裝了、沒過期、有私鑰、CN 與登入 ID 相符、電腦裡只有一張。
        # 純粹是程式漏了這一行。
        #
        # 為什麼之前沒發現：**看報價、查商品清單、查委託成交都不需要憑證，
        # 只有送出委託需要。** 所以這個洞在真的下單之前不可能浮出來。
        #
        # 在這裡失敗比在送單時失敗好得多：1038 的訊息是「Cert Not Verified」，
        # 要人自己去猜是哪一步漏了；這裡可以直接說「憑證讀取失敗」。
        if not self._cert_read:
            code = self._order.ReadCertByID(self._user_id)
            if code != 0:
                raise OrderFailed(f"憑證讀取失敗，{self._message(code)}")
            self._cert_read = True

        # 回報連線。沒有它就收不到 OnNewData，也就不知道成交幾口。
        if not self._reply_requested:
            code = self._reply.SKReplyLib_ConnectByID(self._user_id)
            if code != 0:
                raise OrderFailed(f"回報連線失敗，{self._message(code)}")
            self._reply_requested = True

            # ⚠️ **回 0 只代表「請求已受理」。** 連線結果由 OnSolaceReplyConnection
            #    非同步送回，所以要跑一下訊息幫浦讓事件有機會進來。
            #
            #    連不上**不擋下單**：ticket 09 的查詢是獨立的後備管道，
            #    推播壞掉時它還救得回來。擋下來反而是把「今天可能沒訊號」
            #    這個更大的代價換一個更小的。但一定要記進 log——
            #    等不到回報時，這一行是唯一告訴人「該往哪裡查」的東西。
            self._pump_for(1.0)
            if self._reply_events.connected is False:
                logger.error("%s。推播收不到時將改用成交查詢（ticket 09）",
                             self._reply_events.connect_error)
            elif self._reply_events.connected is None:
                logger.warning("回報連線狀態未知（連線事件 1 秒內沒有回來）")

        # 群益要求下單前先查過帳號，即使我們用的是 .env 指定的那一個
        code = self._order.GetUserAccount()
        if code != 0:
            raise OrderFailed(f"取得帳號失敗，{self._message(code)}")
        self._pump_for(2.0)

        self._order_ready = True

    def prepare_order(self) -> None:
        """開盤前先把下單要的東西準備好（約 3.3 秒，其中 3 秒是在等事件）。

        失敗一律 `OrderFailed`。呼叫端可以不理它：`place_order` 會從失敗的那一步
        再做一次，而那時失敗才是真正的「下單失敗」。
        """
        self._ensure_order_ready()

    def place_order(self, request: OrderRequest) -> OrderResult:
        """送出市價 IOC 委託，等成交回報後回傳**實際成交口數**。

        依 ADR-0003：市價、IOC、不標當沖。市價在群益是 `bstrPrice = "M"`，
        且官方文件註明只能搭配 IOC 或 FOK——與 ADR 的選擇剛好一致。

        ⚠️ **失敗的分類以「單有沒有送出去」為界：**

            送出之前失敗 → `OrderFailed`   確定沒有部位
            送出之後失敗 → `FillUnknown`   不知道結局，可能已經成交

        後者包含逾時、COM 壞掉、訊息幫浦拋例外——任何意外都算。
        說成「確定沒有部位」的話，上層不會寫狀態檔，13:40 那班會以為今天沒進場。
        見 tests/test_post_send_failures.py。
        """
        if not self._logged_in:
            raise OrderFailed("尚未登入")

        self._ensure_order_ready()
        if not self._account:
            raise OrderFailed(
                "未設定期貨帳號。請執行 tools/verify_login.py --show-account 查出，"
                "填入 .env 的 CAPITAL_FUTURES_ACCOUNT"
            )

        order = self._sk.FUTUREORDER()
        for field, value in build_future_order_fields(request, self._account).items():
            setattr(order, field, value)

        before = len(self._reply_events.rows)
        message, code = self._order.SendFutureOrderCLR(self._user_id, False, order)
        if code != 0:
            # 送出這一步就失敗 → 確定沒有部位產生，OrderFailed 名副其實。
            raise OrderFailed(f"委託送出失敗，{self._message(code)}（{message}）")

        # ⚠️ **過了這一行，單就在市場上了。** 之後任何一種失敗都必須是
        #    FillUnknown 而不是 OrderFailed——包括 COM 壞掉、訊息幫浦拋例外
        #    這種與委託本身無關的意外。說成「確定沒有部位」的話，
        #    上層就不會留下記錄，13:40 那班會以為今天沒進場。
        # ⚠️ `str(None)` 是 `"None"`——一個看起來很正常的非空字串。
        #    少了這個 `is None` 判斷，回傳 None 時會拿字面上的 "None" 當序號，
        #    它配不到任何一列，於是白等 10 秒才以「仍未結束」收場——
        #    那句話聽起來像市場沒成交，而真正的問題是我們根本沒有序號。
        seq = "" if message is None else str(message).strip()
        if not seq:
            # 送出成功（code == 0）卻拿不到序號。**單已經在市場上了**，
            # 但我們失去了辨識自己回報的唯一依據——回報事件是共用的，
            # 使用者的手動交易走同一條線（2026-08-19 實測：換倉的價差單
            # 就出現在這條串流上）。沒有序號就只能承認不知道，
            # 不能等 10 秒逾時再說——那 10 秒的訊息會是「仍未結束」，
            # 聽起來像市場沒成交，而真正的問題是我們認不出來。
            # 訊息會原封不動地印在 Discord 的「原因」那一行，所以只講發生什麼事，
            # 不下指示——要人做什麼由告警本身決定（「請人工確認帳戶實際部位」
            # 在 2026-11-15 拿掉：和告警叫人「現在不要平」互相矛盾）。
            raise FillUnknown(
                "委託已送出但未取得委託序號，無法辨識成交回報。",
                order_seq="",
            )
        logger.info("委託已送出，序號 %s", seq)
        try:
            return self._await_fill(seq=seq, since=before, requested_lots=request.lots)
        except (OrderFailed, FillUnknown):
            raise
        except Exception as exc:  # noqa: BLE001
            raise FillUnknown(
                f"等待委託 {seq} 的回報時發生非預期錯誤（{type(exc).__name__}）：{exc}",
                order_seq=seq,
            ) from exc
        finally:
            # 不管成功、失敗、還是不確定，都把券商回的原始內容留下來。
            # **收不到回報那天最需要它**——那正是要回頭查的時候，
            # 而只在成功時存的話，能查的都是不必查的。
            self._save_raw_replies(seq, since=before)

    def _save_raw_replies(self, seq: str, since: int) -> None:
        """把這次委託期間收到的回覆原封不動存成一個檔案。

        存**整個視窗**收到的全部內容，不只我們自己那筆——2026-08-19 就是靠
        「別人的單也在同一條線上」這個證據，才發現序號比對的漏洞。

        ⚠️ **這個函式跑在 `finally` 裡，所以它絕對不可以拋例外。**
        `finally` 拋出的東西會**取代**正在傳遞的那個例外，於是使用者收到的
        會是「寫檔失敗」而不是「收不到成交回報」——真正該處理的問題被蓋掉，
        而且蓋得無聲無息。同理，它也不可以把一筆成功的下單變成失敗。

        ⚠️ **內容未遮罩**（含期貨帳號）。`logs/` 已在 .gitignore 內，
        且由 `housekeeping.purge_old_logs` 於 30 天後清除。
        """
        try:
            rows = self._reply_events.rows[since:]
            if not rows:
                return
            directory = self._logs_dir
            os.makedirs(directory, exist_ok=True)
            stamp = time.strftime("%Y%m%d-%H%M%S")
            path = os.path.join(directory, f"replies-{stamp}-{seq}.txt")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(chr(10).join(rows) + chr(10))
            logger.info("已存下 %d 列原始回覆：%s", len(rows), os.path.basename(path))
        except Exception as exc:  # noqa: BLE001
            logger.warning("原始回覆存檔失敗（%s）：%s", type(exc).__name__, exc)

    def _await_fill(self, seq: str, since: int, requested_lots: int) -> OrderResult:
        """等到這筆委託確定結束為止，回傳實際成交口數。

        等的是 `is_settled()`，**不是「有沒有收到回報」**——委託回報（N）
        會在成交回報之前先到，拿它當結束條件的話，程式會在單還可能正在成交時收工。
        """

        def _summary() -> FillSummary:
            return summarize_fills(self._reply_events.rows[since:], seq)

        self._pump_until(
            lambda: _summary().is_settled(requested_lots), self._fill_timeout
        )
        summary = _summary()

        if not summary.is_settled(requested_lots):
            # 不知道結局。**這不等於沒有成交**——已知成交的部分也一併講出來，
            # 使用者去對帳時知道至少要看到幾口。
            known = (f"（目前已知成交 {summary.filled_lots} 口，"
                     f"委託 {requested_lots} 口）" if summary.filled_lots else "")
            raise FillUnknown(
                f"{self._fill_timeout:.0f} 秒內委託 {seq} 仍未結束{known}",
                order_seq=seq,
                known_filled=summary.filled_lots,
            )
        if summary.rejected:
            raise OrderFailed(f"委託被拒且無成交：{summary.reject_reason}")

        if summary.filled_lots == 0:
            logger.warning("委託 %s 未成交（市價 IOC 當下沒有對手價）", seq)
        return OrderResult(filled_lots=summary.filled_lots, order_seq=seq)

    def subscribe_quotes(self) -> None:
        """連上報價主機並訂閱三個商品，等三個商品都至少收到一次報價才回來。

        進場流程在**開盤前**呼叫它：訂閱好的報價會由群益一路推進本機元件，
        之後 `get_open_prices` 讀的就是元件裡的資料，不會再問伺服器。
        （2026-11-23 實測：每 0.2 秒讀一次、連讀 6 分鐘，沒有任何一次失敗；
        08:45:05 連讀三個商品總共 1 毫秒，不可能是伺服器來回。）

        等不到三個都到齊**不算失敗**：開盤前有的商品可能就是還沒有更新，
        讀到 0 時取開盤價那一段會重試。失敗（連不上、訂閱被拒）一律 QuoteNotReady。
        """
        if not self._logged_in:
            raise QuoteNotReady("尚未登入")
        self._ensure_quote_connection()
        if self._subscribed:
            return
        _, code = self._quote.SKQuoteLib_RequestStocks(0, ",".join(PRODUCT_CODES))
        if code != 0:
            raise QuoteNotReady(f"訂閱報價失敗，{self._message(code)}")
        # 實測每個商品在訂閱後約 0.07 秒內就收到第一則報價。15 秒是很寬的上限。
        got_all = self._pump_until(
            lambda: len(self._quote_events.updated_indexes) >= len(PRODUCT_CODES), 15.0)
        self._subscribed = True
        if got_all:
            logger.info("已訂閱三個商品的報價")
        else:
            logger.warning("已訂閱報價，但 15 秒內只收到 %d／%d 個商品的報價",
                           len(self._quote_events.updated_indexes), len(PRODUCT_CODES))

    def reconnect_quotes(self) -> None:
        """離開報價主機、重新連上、重新訂閱。

        用在開盤後一分鐘還拿不齊開盤價的時候——那時最可能的原因是報價連線
        斷了卻沒有人發現，而元件裡的資料停在斷線那一刻。失敗一律 QuoteNotReady。

        重連失敗時連線狀態維持「未連上」，之後每一次 `get_open_prices` 都會再試著連——
        連線真的斷了的時候，繼續試是對的。代價是每次最多卡住連線逾時加訂閱等待
        （約 45 秒），所以最後一次可能超過界線幾十秒才放棄；過了界線不下單，沒有資金風險。
        """
        if not self._logged_in:
            raise QuoteNotReady("尚未登入")
        try:
            self._quote.SKQuoteLib_LeaveMonitor()
        except Exception as exc:  # noqa: BLE001
            # 連線本來就斷了的時候，離開也可能失敗。那不影響接下來重新連。
            logger.warning("離開報價主機時出錯（%s），照樣重新連線", exc)
        self._pump_for(1.0)
        self._monitoring = False
        self._subscribed = False
        self._quote_events.reset_connection()
        self.subscribe_quotes()

    def get_open_prices(self, expected_trading_day: int | None = None) -> OpenPrices:
        """取三個商品的當日 AM 盤開盤價。

        未就緒或數值不合理時 raise QuoteNotReady——判定邏輯與假 broker 共用
        （`broker.build_open_prices`），所以兩者行為一致不靠自律。
        """
        if not self._logged_in:
            raise QuoteNotReady("尚未登入")

        if not self._subscribed:
            self.subscribe_quotes()
        else:
            # 處理排隊中的報價事件再讀。不必久等：重試之間的等待本身就在跑訊息幫浦
            # （`SystemClock.sleep`），這裡只是讀之前把最後一點清掉。
            self._pump_for(0.2)

        quotes = {}
        for code_str in PRODUCT_CODES:
            obj = self._sk.SKSTOCKLONG()
            obj, ret = self._quote.SKQuoteLib_GetStockByNoLONG(code_str, obj)
            if ret != 0:
                quotes[code_str] = None
                continue
            quotes[code_str] = Quote(
                code=code_str,
                open=obj.nOpen / _PRICE_SCALE,
                limit_up=obj.nUp / _PRICE_SCALE,
                limit_down=obj.nDown / _PRICE_SCALE,
                # 休市時群益會繼續給上一交易日的價格，且看起來完全正常。
                # 沒有這個欄位就分不出「今天的」與「上次的」。
                trading_day=obj.nTradingDay,
            )

        return build_open_prices(quotes, expected_trading_day=expected_trading_day)
