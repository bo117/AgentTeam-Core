"""微信状态查询不得每轮等待回环连接超时。"""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from wda import wechat

class FakePsutil:
    CONN_LISTEN = "LISTEN"
    def __init__(self, connections):
        self.connections = connections
    def net_connections(self, kind):
        return self.connections

listening = SimpleNamespace(status="LISTEN", laddr=SimpleNamespace(ip="127.0.0.1", port=18789))
with patch("psutil.net_connections", return_value=[listening]), patch("socket.create_connection", side_effect=AssertionError("不应连接")):
    assert wechat._gateway_up() is True
with patch("psutil.net_connections", return_value=[]), patch("socket.create_connection", side_effect=AssertionError("不应连接")):
    assert wechat._gateway_up() is False
with patch("psutil.net_connections", side_effect=OSError("unavailable")), patch("socket.create_connection", side_effect=OSError("refused")):
    assert wechat._gateway_up() is False
print("PASS 微信网关状态无回连等待 3/3")
