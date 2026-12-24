"""egress 가드 — 이름 검사를 통과한 뒤 DNS 답이 바뀌어도(리바인딩) 연결한 주소로 다시 막는다."""
import asyncio
import ipaddress
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import httpx
import pytest

from app.core import http


@pytest.fixture
def server():
    hits = []

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://localhost:{srv.server_port}", hits
    srv.shutdown()


def _get(url, use_async):
    if not use_async:
        with http.sync_client(timeout=5) as c:
            return c.get(url)

    async def go():
        async with http.async_client(timeout=5) as c:
            return await c.get(url)
    return asyncio.run(go())


@pytest.mark.parametrize("use_async", [False, True])
def test_peer_rechecked_after_name_check(server, use_async, monkeypatch):
    url, hits = server
    assert _get(url + "/ok", use_async).text == "ok"
    # 이름 검사는 이미 통과(60초 캐시) — 연결된 주소(127.0.0.1)를 메타데이터 대역으로 취급해 리바인딩을 흉내 낸다
    monkeypatch.setitem(http._RESOLVED, "localhost", (http.time.monotonic(), False))
    monkeypatch.setattr(http, "_BLOCKED_NETS", (ipaddress.ip_network("127.0.0.0/8"),))
    with pytest.raises(httpx.ConnectError):
        _get(url + "/rebound", use_async)
    assert hits == ["/ok"]  # 요청은 나가지 않았다
