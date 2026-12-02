"""真實 broker 的可測部分。

COM 呼叫本身沒辦法在測試環境驗證——那正是 broker 接縫存在的理由。
但有一件事一定要守住而且測得了：**載入模組不可以碰 COM**。
群益官方範例在模組層級就建立 COM 物件，照抄的話未註冊 COM 的機器連
`pytest` 收集測試都會失敗，整個專案在拿到憑證之前一行都測不了。
"""

import logging
import os
import subprocess
import sys
import textwrap

import pytest

from broker import LoginFailed
from conftest import REPO_ROOT


def test_capital_broker_imports_with_comtypes_unavailable(tmp_path):
    """在 `comtypes` 根本無法匯入的環境下，`broker.capital` 仍要 import 得起來。

    做法是在 PYTHONPATH 前面放一個一 import 就爆的假 comtypes，然後開子行程試。
    刻意**不用** `importorskip` 或 monkeypatch——那兩種寫法在沒裝 comtypes 的機器上
    會直接跳過，而那正是這條驗收條件唯一在乎的機器（SPEC user story 49、50）。
    """
    (tmp_path / "comtypes").mkdir()
    (tmp_path / "comtypes" / "__init__.py").write_text(
        "raise ImportError('模擬未安裝 comtypes')", encoding="utf-8"
    )
    (tmp_path / "comtypes" / "client.py").write_text(
        "raise ImportError('模擬未安裝 comtypes')", encoding="utf-8"
    )

    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join([str(tmp_path), REPO_ROOT])
    result = subprocess.run(
        [sys.executable, "-c", textwrap.dedent("""
            import comtypes_probe_should_fail  # noqa: F401
        """).strip().replace("comtypes_probe_should_fail", "broker.capital")],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, (
        "broker.capital 在沒有 comtypes 的環境下 import 失敗——"
        f"代表 COM 初始化不是延遲的。\n{result.stderr}"
    )


def test_capital_broker_exposes_the_expected_entry_point():
    """對外只暴露 CapitalBroker 與它的時鐘；商品代碼從 broker 套件取，不從這裡再匯出一份。

    `SystemClock` 是 2026-11-23 加的（ADR-0006）：進場要等到 08:45:05，而睡覺時得跑
    COM 訊息幫浦——那是群益元件的事，所以跟 CapitalBroker 住在一起，由 main 拿去用。
    """
    import broker.capital as capital

    assert capital.__all__ == ["CapitalBroker", "SystemClock"]
    assert hasattr(capital, "CapitalBroker")
    assert hasattr(capital, "SystemClock")


# --- 登入可以叫第二次（2026-11-30 架構檢視抓到）---
#
# 出場那班在「早上不確定」的日子會登入兩次：先為了查成交（`main._resolve_uncertain`），
# 查到口數之後送單前又一次。群益對第二次回 2003 SK_WARNING_LOGIN_ALREADY
# 「ID已登入，無需重覆登入」（說明書 3.登入），原本非 0 一律 LoginFailed——
# 本來查到答案就能自動平倉的一天，變成「出場登入失敗」、交給使用者手動平。
# 假 broker 叫幾次都沒事，所以流程測試全綠；這裡直接打真的 adapter。


class _StubCenter:
    """群益的登入元件：依序回 `codes`，用完重複最後一個。"""

    def __init__(self, *codes, agreement_error=None):
        self._codes = list(codes)
        self._agreement_error = agreement_error
        self.login_calls = 0
        self.agreement_calls = 0

    def SKCenterLib_LoginSetQuote(self, user_id, password, quote):
        self.login_calls += 1
        return self._codes.pop(0) if len(self._codes) > 1 else self._codes[0]

    def SKCenterLib_RequestAgreement(self, user_id):
        self.agreement_calls += 1
        if self._agreement_error is not None:
            error, self._agreement_error = self._agreement_error, None
            raise error
        return 0

    def SKCenterLib_GetReturnCodeMessage(self, code):
        return {2003: "SK_WARNING_LOGIN_ALREADY", 1097: "SK_ERROR_TELNET_LOGINSERVER_FAIL"}.get(code, "")


def _login_broker(center):
    from broker.capital import CapitalBroker

    broker = CapitalBroker("U1234", "pw")
    broker._center = center                     # 已建好 COM，`_ensure_com` 直接跳過
    broker._pump_for = lambda seconds: None
    return broker


def test_a_second_login_returns_without_going_back_to_the_broker():
    """**查完成交再送單**的那條出場路徑就是這樣叫的。
    再驗一次只會拿到 2003，還要多等一次聲明書。"""
    center = _StubCenter(0)
    broker = _login_broker(center)

    broker.login()
    broker.login()

    assert center.login_calls == 1


def test_already_logged_in_counts_as_logged_in():
    """2003 的意思是「這個連線已經是登入狀態」，不是登入被拒。"""
    broker = _login_broker(_StubCenter(2003))

    broker.login()


def test_a_rejected_login_still_fails_and_is_tried_again_next_time():
    """被拒照舊 `LoginFailed`；而且**失敗不能被記成已登入**，下一次要真的再登入。"""
    center = _StubCenter(1097, 0)
    broker = _login_broker(center)

    with pytest.raises(LoginFailed, match="1097"):
        broker.login()
    broker.login()

    assert center.login_calls == 2


def test_a_login_interrupted_after_the_broker_said_yes_is_finished_next_time():
    """驗證過了、查聲明書時出錯 → 下一次從頭做：群益回 2003 照樣算成功，聲明書再查一次。

    在查完聲明書之前就記成已登入的話，下一次會直接回來，沒等聲明書就去連報價主機（2018）。
    """
    center = _StubCenter(0, 2003, agreement_error=OSError("COM 呼叫失敗"))
    broker = _login_broker(center)

    with pytest.raises(OSError):
        broker.login()
    broker.login()

    assert center.login_calls == 2
    assert center.agreement_calls == 2


def test_methods_that_need_a_login_refuse_after_a_rejected_one():
    """「尚未登入」看的是真的登入成功了沒有，不是 COM 物件建好了沒有——
    被拒之後元件已經建好，只看那個的話會一路往下走。"""
    from broker import QuoteNotReady

    broker = _login_broker(_StubCenter(1097))
    with pytest.raises(LoginFailed):
        broker.login()

    with pytest.raises(QuoteNotReady, match="尚未登入"):
        broker.subscribe_quotes()


# --- 群益元件的 log 導到 logs/capital/（2026-11-30）---
#
# 元件的 log 含身分證字號。不設定的話它寫進「執行檔所在目錄」——用 venv 跑時是 Python 的
# 安裝目錄，那裡沒人清（2026-08-06 起累積了 376 個檔）。說明書 4-1-1：`SKCenterLib_SetLogPath`
# 要最先呼叫。


class _FakeCom:
    """假的 comtypes：讓 `login()` 從頭走完（建元件、註冊事件、登入），記下每一步的先後。"""

    def __init__(self, set_log_path_code=0):
        self.calls: list = []
        self._code = set_log_path_code
        com = self

        class _Center:
            def SKCenterLib_SetLogPath(self, path):
                com.calls.append(("SetLogPath", path))
                return com._code

            def SKCenterLib_LoginSetQuote(self, user_id, password, quote):
                com.calls.append(("Login",))
                return 0

            def SKCenterLib_RequestAgreement(self, user_id):
                return 0

            def SKCenterLib_GetReturnCodeMessage(self, code):
                return ""

        self.center = _Center()

    def install(self, monkeypatch):
        import types

        import broker.capital as capital

        def create(kind, interface=None):
            self.calls.append(("Create", kind))
            return self.center if kind == "SKCenterLib" else object()

        client = types.ModuleType("comtypes.client")
        client.gen_dir = ""
        client.GetModule = lambda path: None
        client.CreateObject = create
        client.GetEvents = lambda source, sink: object()
        sk = types.ModuleType("comtypes.gen.SKCOMLib")
        for name in ("SKCenterLib", "SKReplyLib", "SKQuoteLib", "SKOrderLib"):
            setattr(sk, name, name)
            setattr(sk, "I" + name, None)
        gen = types.ModuleType("comtypes.gen")
        gen.SKCOMLib = sk
        comtypes = types.ModuleType("comtypes")
        comtypes.client, comtypes.gen = client, gen
        for name, module in (("comtypes", comtypes), ("comtypes.client", client),
                             ("comtypes.gen", gen), ("comtypes.gen.SKCOMLib", sk)):
            monkeypatch.setitem(sys.modules, name, module)
        monkeypatch.setattr(capital, "_resolve_dll_path", lambda: "SKCOM.dll")


def _broker_on(fake, monkeypatch):
    from broker.capital import CapitalBroker

    fake.install(monkeypatch)
    broker = CapitalBroker("U1234", "pw")
    broker._pump_for = lambda seconds: None
    return broker


def test_logging_in_points_the_component_logs_at_logs_capital_before_anything_else(monkeypatch):
    """說明書 4-1-1：`SKCenterLib_SetLogPath` 要最先呼叫——建好登入元件之後、
    建其他元件與登入之前。資料夾要先建好，元件不一定會自己建。"""
    import housekeeping

    fake = _FakeCom()
    _broker_on(fake, monkeypatch).login()

    expected = os.path.join(housekeeping.LOGS_PATH, "capital")
    assert fake.calls[:3] == [("Create", "SKCenterLib"), ("SetLogPath", expected),
                              ("Create", "SKReplyLib")]
    assert ("Login",) in fake.calls
    assert os.path.isdir(expected)


def test_a_redirect_the_component_refuses_does_not_stop_the_login(monkeypatch):
    """log 寫錯地方是個資保存期限的問題，不會讓交易出錯——為它賠掉整天不成比例。"""
    fake = _FakeCom(set_log_path_code=999)
    broker = _broker_on(fake, monkeypatch)
    broker.login()
    assert ("Login",) in fake.calls


# --- 程式收尾的回報斷線（2026-12-03）---
#
# 群益元件被放掉時會斷開回報連線，送來 `OnSolaceReplyDisconnect` 代碼 3002
# （說明書錯誤碼表：SK_SUBJECT_CONNECTION_DISCONNECT「斷線」）。在 `close()` 以前，
# 每班 log 的最後一行都是「[ERROR] 回報連線中斷，代碼 3002」——每天一行假的 ERROR，
# 會讓人習慣忽略真的斷線。3002 本身分不出是誰關的，所以由 `close()` 先講好。


def _logged_in_broker(monkeypatch):
    broker = _broker_on(_FakeCom(), monkeypatch)
    broker.login()
    return broker


def test_the_disconnect_after_close_is_logged_as_a_normal_shutdown(monkeypatch, caplog):
    broker = _logged_in_broker(monkeypatch)
    broker.close()
    with caplog.at_level(logging.INFO, logger="broker.capital"):
        broker._reply_events.OnSolaceReplyDisconnect("U1234", 3002)
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert "3002" in caplog.text


def test_a_disconnect_before_close_is_still_an_error(monkeypatch, caplog):
    """收尾以前的斷線是真的斷線：收不到成交推播。"""
    broker = _logged_in_broker(monkeypatch)
    with caplog.at_level(logging.INFO, logger="broker.capital"):
        broker._reply_events.OnSolaceReplyDisconnect("U1234", 3002)
    assert [r.levelno for r in caplog.records if "3002" in r.getMessage()] == [logging.ERROR]


def test_closing_a_broker_that_never_logged_in_does_nothing():
    """登入失敗的那天，`main` 收尾時照樣會叫 `close()`。"""
    from broker.capital import CapitalBroker
    CapitalBroker("U1234", "pw").close()
