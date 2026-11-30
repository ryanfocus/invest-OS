"""期交所取數 —— 對帳唯一的第三方真相。

HTTP 那一層用 monkeypatch 置換（SPEC 的接縫表：「外部 HTTP，比照 invest-hm
crawler 的 monkeypatch 手法」）。這裡測的是**組裝與把關**，不是連線本身：
連線是否成功由實機驗證，而下面這幾條連線正常時反而最危險——
它們守的是「拿到了東西，但那個東西不對」。
"""

import pytest

import taifex


def _ohlc(date_str: str, open_price: float) -> dict:
    return {"date": date_str, "month": "202608", "open": open_price,
            "high": 0.0, "low": 0.0, "close": 0.0, "volume": 0.0}


def _stub(monkeypatch, by_commodity):
    def fake(commodity, date_str, **_):
        value = by_commodity.get(commodity)
        return value(date_str) if callable(value) else value
    monkeypatch.setattr(taifex, "fetch_ohlc", fake)


def test_all_three_products_are_returned(monkeypatch):
    _stub(monkeypatch, {
        "TX": _ohlc("2026/08/17", 45850.0),
        "MTX": _ohlc("2026/08/17", 45812.0),
        "TMF": _ohlc("2026/08/17", 45863.0),
    })
    assert taifex.fetch_official_opens(20260817) == {
        "tx": 45850.0, "mtx": 45812.0, "tmf": 45863.0}


def test_a_missing_product_makes_the_whole_day_unavailable(monkeypatch):
    """**不可以只回兩個商品。**

    拿到兩個時無從判斷是「期交所還沒公布完」還是「格式變了」。
    前者該安靜跳過、後者該修程式——而只比兩個商品會讓後者看起來像前者。
    """
    _stub(monkeypatch, {
        "TX": _ohlc("2026/08/17", 45850.0),
        "MTX": None,
        "TMF": _ohlc("2026/08/17", 45863.0),
    })
    assert taifex.fetch_official_opens(20260817) is None


def test_data_for_the_wrong_day_is_refused(monkeypatch):
    """**查詢參數說要哪一天，回傳列也要真的是那一天。**

    只信參數的話，期交所改行為（忽略範圍、回最近一個交易日）時我們會拿
    別天的資料去跟這天的觀測比對——報出一個**看起來完全真實**的不一致，
    然後人會去查一個根本沒問題的日子。連線正常時這種錯最難察覺。
    """
    _stub(monkeypatch, {
        "TX": _ohlc("2026/08/14", 45850.0),      # ← 回了上一個交易日
        "MTX": _ohlc("2026/08/17", 45812.0),
        "TMF": _ohlc("2026/08/17", 45863.0),
    })
    assert taifex.fetch_official_opens(20260817) is None


def test_the_query_date_is_formatted_the_way_taifex_wants(monkeypatch):
    """`20260801` → `2026/08/01`。少補一個零就查不到，而查不到會被
    當成「還沒公布」而安靜跳過——對帳於是每天都沒跑。"""
    seen = []

    def fake(commodity, date_str, **_):
        seen.append(date_str)
        return _ohlc(date_str, 1.0)

    monkeypatch.setattr(taifex, "fetch_ohlc", fake)
    taifex.fetch_official_opens(20260801)
    assert seen == ["2026/08/01"] * 3


# --- 錯誤頁不是「查無資料」（2026-11-30）---
#
# 2026-10-14、10-21、10-22 對帳三次被當成「期交所還沒公布」而跳過，其實資料早就公布了：
# 期交所那幾次卡了約 40 秒才回、回的不是 CSV。原本這兩種都回 None，對帳分不出來。
# 2026-11-30 實測：真的查無資料（還沒公布、休市日）時回的是**只有標題列的 CSV**。

_HEADER = ("交易日期,契約,到期月份(週別),開盤價,最高價,最低價,收盤價,漲跌價,漲跌%,成交量,結算價,"
           "未沖銷契約數,最後最佳買價,最後最佳賣價,歷史最高價,歷史最低價,是否因訊息面暫停交易,"
           "交易時段,價差對單式委託成交量\r\n")


def _respond(monkeypatch, text: str):
    class _Resp:
        content = text.encode("ms950")

    monkeypatch.setattr(taifex.requests, "post", lambda *a, **kw: _Resp())


def test_a_header_only_answer_means_no_data_yet(monkeypatch):
    _respond(monkeypatch, _HEADER)
    assert taifex.fetch_ohlc("TMF", "2026/12/01") is None


def test_an_answer_that_is_not_the_csv_is_an_error_not_no_data(monkeypatch):
    """錯誤頁要拋例外——對帳把例外記成「取官方資料失敗」，隔天會再對那一天。"""
    _respond(monkeypatch, "<html><body>系統忙碌中</body></html>")
    with pytest.raises(taifex.TaifexUnavailable):
        taifex.fetch_ohlc("TMF", "2026/11/30")
