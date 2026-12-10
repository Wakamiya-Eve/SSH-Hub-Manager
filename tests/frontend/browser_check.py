"""Optional Chromium check. Run explicitly with pytest on a development machine."""

import os
from collections import Counter
from unittest.mock import Mock
from urllib.parse import urlsplit

from fastapi.testclient import TestClient
from playwright.sync_api import sync_playwright

from ssh_hub_manager.dashboard.app import create_app


def test_read_only_page():
    # Route browser requests through the real ASGI app with disposable session data.
    base = "http://127.0.0.1:8780"
    token = "test-only-" + "x" * 32
    service = Mock()
    rows = []
    for i, count in enumerate((0, 2)):
        sid = str(i) * 32
        rows.append(dict(
            runtime_name="runtime-" + sid, configured_session="lab", target="node",
            session_id=sid, session_ref="lab+" + sid, mode="dynamic", runtime_alive=True,
            attached_clients=count, logging_enabled=True, listen_port=2201,
            listen_hosts=["192.0.2.1"], resume_username="hub+" + sid,
        ))
    service.list_sessions.return_value = rows
    service.list_logs.return_value = [dict(
        **rows[0], log_id="archive:1", instance_id="instance", filename="session.txt",
        archived_at="2026-01-01T00:00:00+00:00", size_bytes=300000,
    )]
    service.read_log.return_value = dict(
        log_id="archive:1", size_bytes=300000, truncated=True, text="<img src=x> 中文",
    )
    calls = Counter()
    errors = []
    offline = False
    with TestClient(create_app(service, token), base_url=base) as http, sync_playwright() as pw:
        def route(handler):
            request = handler.request
            assert request.method == "GET" and request.url.startswith(base + "/")
            path = urlsplit(request.url).path
            calls[path] += 1
            if offline and path == "/api/v1/sessions":
                return handler.fulfill(status=503, body="unavailable")
            headers = {k: v for k, v in request.headers.items() if k in ("authorization", "origin")}
            response = http.get(request.url, headers=headers)
            handler.fulfill(status=response.status_code, headers=dict(response.headers), body=response.content)

        browser = pw.chromium.launch(executable_path=os.getenv("CHROMIUM_EXECUTABLE"))
        page = browser.new_page()
        page.set_default_timeout(8000)
        page.route("**/*", route)
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.goto(base)
        page.fill("#token", "wrong")
        page.click("#login button")
        page.wait_for_selector("#login-error:has-text('令牌无效')")
        page.fill("#token", token)
        page.click("#login button")
        page.wait_for_selector("#clients:has-text('2')")
        page.wait_for_selector("#files:has-text('1')")
        assert page.locator("#sessions tr").count() == 2
        assert page.locator("#attached tr").count() == 1
        page.locator("#sessions button:text('恢复信息')").first.click()
        assert "192.0.2.1" in page.inner_text("#content")
        page.keyboard.press("Escape")
        page.set_viewport_size({"width": 390, "height": 844})
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        page.fill("#filter", "absent")
        page.wait_for_selector("#logs .empty")
        page.fill("#filter", "session.txt")
        page.click("#logs button:text('查看 TXT')")
        page.wait_for_selector("pre:has-text('中文')")
        assert not page.locator("pre img").count()
        assert "截断" in page.inner_text("#content")
        page.click("#dismiss")
        log_reads = calls["/api/v1/logs"]
        offline = True
        page.wait_for_selector("#sessions-error:has-text('过期')")
        assert page.inner_text("#total") == "2"
        assert calls["/api/v1/logs"] == log_reads
        offline = False
        service.list_sessions.return_value = []
        page.click("#refresh")
        page.wait_for_selector("#sessions .empty")
        assert page.inner_text("#total") == "0"
        page.click("#logout")
        assert not page.input_value("#token") and not page.locator("#logs tr").count()
        assert not errors
        browser.close()
