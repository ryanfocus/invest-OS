"""`tools/` 底下會連真元件的工具。

它們不在每天的路徑上，所以壞了也不會有人發現：`tools/verify_order_path.py` 從
2026-09-03（設定檔瘦身）起一跑就 AttributeError，直到 11-30 才被發現——而 DEPLOY.md
拿它當換機器時的驗收步驟。這裡用假的 broker 把它跑到「建立 broker、開始登入」那一步。
"""

import importlib.util
import os
import sys

from broker import LoginFailed
from conftest import REPO_ROOT


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, os.path.join(REPO_ROOT, "tools", f"{name}.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_order_path_tool_builds_the_broker_and_gets_as_far_as_logging_in(monkeypatch, tmp_path):
    import broker.capital as capital
    import settings

    tool = _load("verify_order_path")
    # 工具的原始存檔預設寫進真的 `logs/`；假的 broker 哪天走得更遠，也不可以寫到那裡。
    monkeypatch.setattr(tool, "CAPTURE_DIR", str(tmp_path))
    monkeypatch.setattr(settings, "read_env",
                        lambda key: {"CAPITAL_USER_ID": "U1234", "CAPITAL_PASSWORD": "pw"}.get(key, ""))
    built = {}

    class _Broker:
        def __init__(self, *args, **kwargs):
            built.update(args=args, kwargs=kwargs)

        def login(self):
            built["login"] = True
            raise LoginFailed("測試：不連線")

    monkeypatch.setattr(capital, "CapitalBroker", _Broker)
    monkeypatch.setitem(sys.modules, "comtypes", type(sys)("comtypes"))
    monkeypatch.setitem(sys.modules, "comtypes.client", type(sys)("comtypes.client"))
    monkeypatch.setattr(sys, "argv", ["verify_order_path.py", "--listen", "0"])

    assert tool.main() == 1, "登入失敗要以錯誤結束"
    assert built["args"][:2] == ("U1234", "pw")
    assert built.get("login") is True, "沒走到登入——建立 broker 之前就掛了"
