"""收尾：讓 `logs/` 不會無限長大。

## 為什麼這件事比「省空間」重要

`logs/` 裡有三種來源的東西，而我們只控制得了其中一種：

| 來源 | 例子 | 我們控制得了嗎 |
|------|------|--------------|
| 我們自己寫的執行紀錄 | `entry-20260821.log` | ✅ |
| 券商回覆的原始存檔 | `20260821-134301-GetFulfillReport.txt` | ✅ 但**含未遮罩的期貨帳號** |
| **群益元件自己寫的** | `Center.log`、`20260806_Reply.log` | ❌ **含使用者的身分證字號** |

最後那一種是 2026-08-21 才發現的：群益的 COM 元件會自己寫日誌，
檔名與內容我們都插不上手。它會一直長，而且帶著個資。

⚠️ 它原本寫在「執行檔所在目錄」的 `CapitalLog`——用 venv 跑時那是 **Python 的安裝目錄**，
不在 `logs/` 底下，從 2026-08-06 起一個都沒清過（2026-11-30 發現時有 376 個檔）。
現在 `CapitalBroker` 一建好元件就把它導到 `logs/capital/`（`SKCenterLib_SetLogPath`），
元件可能在底下再建一層，所以清理**在 `logs/` 裡往下層找**；舊的那個資料夾
（`LEGACY_CAPITAL_LOG_PATH`）正式執行時也一起清，直到裡面的舊檔清光。

所以清理的目的是**限制敏感資料留在磁碟上的時間**，省空間只是附帶。

## 兩條不可動搖的原則

**一、只刪檔案，不刪目錄。** 群益的元件會建子資料夾（`CapitalLog`）。
往下層找的是**檔案**；目錄一個都不刪，刪目錄的風險與收益完全不成比例。

**二、絕不拋例外。** 這件事跑在當日訊號、下單、對帳全部完成之後。
那時候拋例外只會讓一天原本成功的執行以 traceback 收場，而清理本身一點都不重要。
"""

from __future__ import annotations

import logging
import os
import sys
import time
import paths

logger = logging.getLogger(__name__)

_ROOT = paths.app_root()
LOGS_PATH = os.path.join(_ROOT, "logs")

def _legacy_capital_log_path() -> str:
    """2026-11-30 以前群益元件寫 log 的地方：執行檔所在目錄的 `CapitalLog`。

    打包版的執行檔就是 osmain.exe（`sys.executable`）；用 venv 跑時，真正的執行檔是
    Python 本體（`sys._base_executable`），所以是 Python 的安裝目錄。
    """
    if getattr(sys, "frozen", False):
        executable = sys.executable
    else:
        executable = getattr(sys, "_base_executable", None) or sys.executable
    return os.path.join(os.path.dirname(executable), "CapitalLog")


LEGACY_CAPITAL_LOG_PATH = _legacy_capital_log_path()

# 保留天數。2026-08-21 與使用者確認。
#
# 三十天的理由：出事回頭查通常不會查超過一個月，而超過一個月的個資
# 留著沒有任何用途。邊界刻意**留**不刪——「保留 30 天」的自然理解是
# 「30 天內的都在」，砍掉邊界會讓最舊、最難重建的那一天撲空。
LOG_RETENTION_DAYS = 30

_SECONDS_PER_DAY = 86400


def purge_logs(logs_path: str | None = None) -> int:
    """每天早上那班最後面的清理，回傳一共刪了幾個。**永遠不拋例外。**

    `logs_path` 沒給 = 正式執行：清 `LOGS_PATH`，再加上群益元件 2026-11-30 以前寫 log 的
    舊資料夾（`LEGACY_CAPITAL_LOG_PATH`，Python 安裝目錄下，含身分證字號）。導到
    `logs/capital/` 之後那裡不會再有新檔，舊的在 30 天內清光。
    給了 = 測試或指定目錄：只清那一個。

    ⚠️ 兩個路徑都在**呼叫時**才讀這個模組的全域變數，不綁在參數預設值上——
       測試（conftest）只要改這裡一處，就不會碰到這台機器上真的檔案。
    """
    if logs_path is not None:
        return purge_old_logs(logs_path)
    return purge_old_logs(LOGS_PATH) + purge_old_logs(LEGACY_CAPITAL_LOG_PATH)


def purge_old_logs(
    directory: str = LOGS_PATH,
    *,
    retention_days: int = LOG_RETENTION_DAYS,
    now: float | None = None,
) -> int:
    """刪掉 `directory` 底下（含子資料夾）超過保留期限的**檔案**，回傳刪了幾個。

    **這個函式永遠不拋例外。** 任何問題都只記進 log——它是收尾動作，
    不值得讓一天原本成功的執行以錯誤收場。

    ⚠️ **只碰傳進來的那一個目錄（與它底下）。** `state/` 與 `logs/` 是兄弟目錄，
    而 `state/observations.jsonl` 是累積型的稽核歷史——刪掉就重建不回來。
    往下層找是為了群益元件在 `logs/capital/` 底下自己建的資料夾（2026-11-30）。
    """
    try:
        return _purge(directory, retention_days, now)
    except Exception as exc:  # noqa: BLE001
        logger.warning("清理日誌 %s 時出錯（%s）：%s", directory, type(exc).__name__, exc)
        return 0


def _purge(directory: str, retention_days: int, now: float | None) -> int:
    cutoff = (now if now is not None else time.time()) - retention_days * _SECONDS_PER_DAY
    if not os.path.isdir(directory):
        # 第一次執行時 logs/ 可能還不存在；舊的元件 log 資料夾在新機器上本來就沒有。
        return 0

    def _skip(exc: OSError) -> None:
        logger.warning("清理日誌時列不出 %s（%s）：%s", exc.filename, type(exc).__name__, exc)

    removed = 0
    for folder, _dirs, names in os.walk(directory, onerror=_skip):
        for name in names:
            path = os.path.join(folder, name)
            try:
                # 只看檔案（不跟著捷徑走）。目錄是元件建的，不是我們的東西。
                if os.lstat(path).st_mtime >= cutoff or not os.path.isfile(path):
                    continue
                os.remove(path)
                removed += 1
            except Exception as exc:  # noqa: BLE001
                # Windows 上檔案被別的行程開著就刪不掉——群益的元件正是會這樣。
                # 一個刪不掉不該讓其餘的都留下來，所以繼續。
                logger.info("清理日誌：%s 刪不掉（%s），略過", name, type(exc).__name__)

    if removed:
        logger.info("清理日誌：%s 刪除 %d 個超過 %d 天的檔案", directory, removed, retention_days)
    return removed
