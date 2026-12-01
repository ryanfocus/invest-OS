"""隔日對帳 —— 拿前一交易日的觀測跟期交所官方資料比一次。

**它存在是為了抓一種其他地方全部抓不到的錯誤：開盤價取到錯誤的盤別。**

台指期一天有兩個盤。報價代碼少一個 `AM` 後綴就會拿到全盤（前一日 17:25 夜盤）
的開盤價，而程式**不會報錯**——它拿到的是一個完全合理的數字。
45850 跟 46200 一樣像個開盤價。結果是每天的訊號都錯，而且沒有任何跡象。

期交所是這條管線之外唯一的真相：群益的報價與策略的判斷都在同一條管線上，
管線本身錯了兩邊會一起錯。

## 兩條不可動搖的原則

**一、絕不礙事。** 對帳掛掉的代價是「少檢查一天」，進場那班掛掉的代價是
「整天沒有訊號」。所以 `run_reconciliation` **永遠不拋例外**——
壞掉的觀測檔、斷線的網路、500 的 webhook，一律記進 log 然後安靜結束。

**二、「沒東西可對」不是失敗。** 開機第一天、連假、上次沒跑、期交所還沒公布，
都會走到「安靜跳過」。把它們當成不一致的話，每天都會收到一則假警，
而假警收久了真的那則就會被忽略。

**三、跳過的日子改天補對**（2026-11-30）。原本每天只對「今天之前最近的那一筆」，
期交所剛好出錯的那天被跳過之後，隔天最近的那一筆就換成新的一天——10-13、10-20、
10-21 就這樣從來沒對過。現在對完的日子記在觀測檔旁邊的 `reconciled.txt`，
每天把最近 `_CATCH_UP_OBSERVATIONS` 筆觀測裡還沒對過的都對一次。
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass

from observations import read_observations

logger = logging.getLogger(__name__)

# 三個商品在訊息裡的中文名，順序固定為大台→小台→微台。
# 順序固定的理由：三個都不一致時（那正是取到錯誤盤別的樣子），
# 每次都用同樣的順序列出來，人一眼就認得出「又是全部」。
_PRODUCTS = (("tx", "大台"), ("mtx", "小台"), ("tmf", "微台"))

# 浮點數表示誤差的容許量。
#
# ⚠️ **這不是「容差」。** 指數點位的差異最小單位遠大於它——2026-08-10 那次
#    群益與期交所差 2 點，用這個值照樣會被報出來。
#    真正的容差問題（那 2 點是常態還是雜訊）證據還不足，**刻意不處理**：
#    預先加上容忍值會把真正的錯誤一起放過。累積幾週再決定。
_EPSILON = 1e-6

# 每天最多回頭看幾筆觀測。上限是為了「檔案剛建立、或停了很久才回來」那天不會一次問幾十天
# （每天三個請求，期交所出錯時一個請求可能卡 40 秒以上）。5 筆涵蓋一個連假加上幾次出錯。
_CATCH_UP_OBSERVATIONS = 5


@dataclass(frozen=True)
class Mismatch:
    """某個商品兩邊對不上。訊息要足以讓人不必自己去查就知道發生什麼事。"""

    product: str        # 中文名，直接進訊息
    ours: float         # 我們當天記下來的
    official: float     # 期交所的


@dataclass(frozen=True)
class ReconcileOutcome:
    """這一次對帳的結果。**沒有 exit_code**——對帳不改變程式的結束狀態。

    `checked_days` 是這一次對完的日子（由舊到新）；空的代表一天都沒對到，此時 `skipped`
    說明原因。跳過與「對完了、都一樣」是不同的事：前者什麼都沒驗，後者驗過了。
    `mismatches` 是這一次所有對不上的項目（每一天各自發過一則告警）。
    """

    checked_days: tuple = ()
    mismatches: tuple = ()
    notified: bool = False
    skipped: str = ""

    @property
    def checked_day(self) -> int | None:
        """最後對完的那一天；一天都沒對到時為 `None`。"""
        return self.checked_days[-1] if self.checked_days else None


def compare_opens(observation, official: dict) -> tuple[Mismatch, ...]:
    """純函式：比對三個開盤價，回傳對不上的那些。

    比對在**數值域**進行。比字串的話 `45850` 與 `45850.0` 會被判成不一致，
    每天都報假警。
    """
    missing = [key for key, _ in _PRODUCTS if key not in official]
    if missing:
        # 缺商品時整份放棄，不比剩下的——見 `taifex.fetch_official_opens` 的說明。
        raise ValueError(f"官方資料缺少商品：{missing}")

    results = []
    for key, label in _PRODUCTS:
        ours = float(getattr(observation, key))
        theirs = float(official[key])
        if abs(ours - theirs) > _EPSILON:
            results.append(Mismatch(product=label, ours=ours, official=theirs))
    return tuple(results)


def run_reconciliation(
    *,
    today: int,
    notify,
    fetch_official,
    path: str,
    discord_enabled: bool,
) -> ReconcileOutcome:
    """對一次帳。**這個函式永遠不拋例外。**

    `today` 是 yyyymmdd。對的是 `today` **之前**、最近 `_CATCH_UP_OBSERVATIONS` 筆觀測裡
    還沒對過的那些，由舊到新——今天的觀測早上進場時才寫進去，期交所還沒公布當日資料。

    期交所出錯（拋例外）或官方資料看不懂，今天就停在那一天，下次再從那裡對；
    查無資料（還沒公布）只跳過那一天。對完一天（一致或已發告警）就記進 `reconciled.txt`。

    `fetch_official` 傳進來而不是直接呼叫 `taifex`：那是網路 I/O，
    測試要能餵它壞東西（缺商品、拋例外、回 None）而不需要真的連線。
    """
    try:
        records, damaged = read_observations(path)
    except Exception as exc:  # noqa: BLE001
        # 檔案層級的問題（權限、磁碟）。行層級的問題不走這裡，見下面的 `damaged`。
        logger.error("對帳略過：觀測檔讀不到：%s", exc)
        return ReconcileOutcome(skipped=f"觀測檔讀不到：{exc}")

    if damaged:
        # ⚠️ **這一則一定要發。** 壞掉的行只會影響它自己那一天，其餘照常運作——
        #    正因為如此，不講的話沒有任何跡象：對帳照跑、觀測照寫，
        #    只是稽核歷史缺了幾天，而缺的那幾天看起來就像「那天沒跑」。
        #    這是 code-review 2026-08-18 抓到的：初版連這個都只寫 log。
        logger.error("觀測記錄有 %d 行讀不懂：%s", len(damaged), damaged)
        _notify(notify, discord_enabled, lambda: _damage_payload(path, damaged))

    # 同一天有兩筆（重跑）時只對一次，用第一筆（數字不同的話觀測檔寫入時就會拒絕）。
    by_day: dict = {}
    for r in records:
        if r.trading_day < today:
            by_day.setdefault(r.trading_day, r)
    if not by_day:
        logger.info("對帳略過：沒有 %s 之前的觀測記錄", today)
        return ReconcileOutcome(skipped="沒有可對帳的觀測記錄")

    done_path = reconciled_path(path)
    done = _read_reconciled(done_path)
    recent = sorted(by_day)[-_CATCH_UP_OBSERVATIONS:]
    pending = [day for day in recent if day not in done]
    if not pending:
        logger.info("對帳：最近 %d 筆觀測都對過了", len(recent))
        return ReconcileOutcome(skipped="最近的觀測都對過了")

    checked, found, notified, skipped = [], [], False, ""
    for day in pending:
        observation = by_day[day]
        try:
            official = fetch_official(day)
        except Exception as exc:  # noqa: BLE001
            logger.warning("對帳略過：取官方資料失敗（%s）：%s——今天先停在 %s，下次再對",
                           type(exc).__name__, exc, day)
            skipped = f"取官方資料失敗：{exc}"
            break

        if not official:
            # 期交所還沒公布那天的資料。**這不是不一致**，只是還沒到——下次再對。
            logger.info("對帳略過：期交所查無 %s 的資料", day)
            skipped = skipped or "期交所查無資料"
            continue

        try:
            mismatches = compare_opens(observation, official)
        except Exception as exc:  # noqa: BLE001
            # 缺商品、值不是數字（期交所改格式）。比一半比不比更糟——
            # 「兩個商品都對」看起來像沒事，其實根本沒驗完。格式壞了每一天都一樣，今天先停。
            logger.warning("對帳略過：官方資料看不懂（%s）：%s", type(exc).__name__, exc)
            skipped = f"官方資料看不懂：{exc}"
            break

        if mismatches:
            for m in mismatches:
                logger.error("對帳不一致：%s %s 我們=%s 期交所=%s",
                             day, m.product, m.ours, m.official)
            notified = _notify(notify, discord_enabled, lambda: _mismatch_payload(
                day, mismatches)) or notified
            found.extend(mismatches)
        else:
            logger.info("對帳一致：%s 大台=%s 小台=%s 微台=%s",
                        day, observation.tx, observation.mtx, observation.tmf)
        _mark_reconciled(done_path, day)
        checked.append(day)

    return ReconcileOutcome(checked_days=tuple(checked), mismatches=tuple(found),
                            notified=notified, skipped=skipped)


def reconciled_path(observations_path: str) -> str:
    """記錄「哪幾天對過了」的檔案，放在觀測檔旁邊——兩者是一對：一個記看到什麼、一個記驗過哪些。"""
    return os.path.join(os.path.dirname(os.path.abspath(observations_path)), "reconciled.txt")


def _read_reconciled(path: str) -> set:
    """讀不到就當作都沒對過——多對一次只是多問期交所幾次，不會出錯。"""
    try:
        with open(path, encoding="utf-8") as fh:
            return {int(line) for line in fh if line.strip().isdigit()}
    except FileNotFoundError:
        return set()
    except Exception as exc:  # noqa: BLE001
        logger.error("讀不到已對帳日期（%s）：%s——最近幾天會再對一次", type(exc).__name__, exc)
        return set()


def _mark_reconciled(path: str, day: int) -> None:
    """記下這天對過了。**寫不進去只記 log**——代價是下次再對一次（對不上的會再告警一次）。"""
    try:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(f"{day}\n")
    except Exception as exc:  # noqa: BLE001
        logger.error("記不下 %s 已對帳（%s）：%s", day, type(exc).__name__, exc)


def _notify(notify, enabled: bool, build) -> bool:
    """發一則告警。**任何環節出錯都只記 log。**

    ⚠️ `build` 是個函式而不是現成的 payload，因為組裝訊息需要 import
    `notifiers.discord`——那個 import 若失敗（相依缺失、模組寫壞），
    放在 try 外面就會冒出 `run_reconciliation`，而那時候單已經送出去了，
    整班會以 traceback 結束。初版正是這樣寫的（code-review 2026-08-18 抓到）：
    對 `taifex` 做對了延後 import 的保護，卻在同一個模組裡犯了同一類錯。
    """
    if not enabled:
        return False
    try:
        return bool(notify(build()))
    except Exception as exc:  # noqa: BLE001
        logger.error("對帳告警送不出去：%s", exc)
        return False


def _mismatch_payload(trading_day: int, mismatches):
    from notifiers.discord import build_reconciliation_payload
    return build_reconciliation_payload(trading_day, mismatches)


def _damage_payload(path: str, damaged):
    from notifiers.discord import build_observation_damaged_payload
    return build_observation_damaged_payload(path, damaged)
