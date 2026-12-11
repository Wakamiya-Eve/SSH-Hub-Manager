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


def test_dashboard_actions():
    """Exercise every write via the real API router without touching live sessions."""
    base = "http://127.0.0.1:8780"
    token = "test-only-" + "x" * 32
    service = Mock()
    template = dict(configured_session="lab", target="node", listen_port=2201,
                    logging_enabled=True, can_create=True, unavailable_reason=None)
    blocked = dict(template, configured_session="agent", can_create=False,
                   unavailable_reason="requires_forwarded_agent")
    sid = "a" * 32
    ref = "lab+" + sid
    row = dict(runtime_name="runtime-" + sid, session_ref=ref, configured_session="lab",
               target="node", mode="dynamic", session_id=sid, runtime_alive=True,
               attached_clients=0, logging_enabled=True, listen_port=2201,
               listen_hosts=["192.0.2.1", "192.0.2.2"], resume_username="hub+" + sid)
    shared = dict(row, session_id=None, session_ref="lab+shared", runtime_name="lab",
                  mode="shared", resume_username="hub+shared", attached_clients=1)
    orphan = dict(row, runtime_name="retired", mode="unmapped", session_ref=None,
                  resume_username=None, session_id=None, configured_session=None, target=None)
    live = [shared, orphan]
    history = []
    service.list_sessions.return_value = live
    service.list_logs.return_value = history
    service.list_configured_sessions.return_value = [blocked, template]

    def create(name):
        assert name == "lab"
        live.append(row)
        return row

    def detach(selected):
        assert selected == ref
        row["attached_clients"] = 0
        return row

    def close(selected):
        assert selected == ref
        live.remove(row)
        history.append(dict(**row, log_id="test:1", instance_id="one", filename="partial.txt",
                            archived_at="2026-01-01T00:00:00+00:00", size_bytes=12))
        return dict(session_ref=ref, runtime_closed=True, archive_status="incomplete", archived_txt_count=1)

    service.create_session.side_effect = create
    service.detach_session.side_effect = detach
    service.close_and_archive.side_effect = close
    errors = []
    lose_response = False
    with TestClient(create_app(service, token), base_url=base) as http, sync_playwright() as pw:
        def route(handler):
            request = handler.request
            assert request.url.startswith(base + "/")
            headers = {k: v for k, v in request.headers.items()
                       if k in ("authorization", "origin", "content-type")}
            response = http.request(request.method, request.url, headers=headers, content=request.post_data_buffer)
            if lose_response and request.method == "POST":
                return handler.abort()
            handler.fulfill(status=response.status_code, headers=dict(response.headers), body=response.content)

        browser = pw.chromium.launch(executable_path=os.getenv("CHROMIUM_EXECUTABLE"))
        page = browser.new_page()
        page.set_default_timeout(8000)
        page.route("**/*", route)
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.goto(base)
        page.fill("#token", token)
        page.click("#login button")
        page.wait_for_selector("#total:has-text('2')")
        sessions = page.locator("#sessions tr")
        assert not sessions.filter(has_text="retired").locator("button").count()
        sessions.filter(has_text="+shared").get_by_text("关闭会话").click()
        assert "共享实例" in page.inner_text("#content")
        page.click("#content button:text('取消')")
        service.close_and_archive.assert_not_called()

        page.click("#create")
        page.wait_for_selector("#template")
        assert page.locator("#template option").first.is_disabled()
        assert page.input_value("#template") == "lab"
        # Submit twice in the same event turn, before the server response.
        page.locator(".confirm .primary").evaluate("(btn) => { btn.click(); btn.click() }")
        page.wait_for_selector("#title:has-text('连接已创建')")
        service.create_session.assert_called_once_with("lab")
        assert sid in page.inner_text("#content") and "192.0.2.2" in page.inner_text("#content")
        page.click("#dismiss")
        selected = sessions.filter(has_text=sid)
        detach_button = selected.get_by_text("断开客户端")
        assert detach_button.is_disabled()
        row["attached_clients"] = 2
        page.click("#refresh")
        detach_button.click()
        assert ref in page.inner_text("#content")
        assert "2 个客户端" in page.inner_text("#content")
        row["attached_clients"] = 1
        page.wait_for_selector("#title:has-text('会话状态已变化')")
        assert not page.locator(".confirm").count()
        service.detach_session.assert_not_called()
        page.click("#dismiss")
        detach_button.click()
        page.click(".confirm .primary")
        page.wait_for_selector("#title:has-text('仍在保活')")
        service.detach_session.assert_called_once_with(ref)
        page.click("#dismiss")

        page.set_viewport_size({"width": 390, "height": 844})
        selected.get_by_text("关闭会话").click()
        assert "原 Session ID 将失效" in page.inner_text("#content")
        assert page.evaluate("document.querySelector('dialog').scrollWidth <= document.querySelector('dialog').clientWidth")
        page.click(".confirm .danger")
        page.wait_for_selector("#title:has-text('会话已关闭')")
        assert "不完整" in page.inner_text("#content") and "1 个" in page.inner_text("#content")
        service.close_and_archive.assert_called_once_with(ref)
        page.click("#dismiss")
        page.wait_for_selector("#logs:has-text('partial.txt')")
        assert selected.count() == 0 and len(live) == 2

        # A successful server-side create can still lose its HTTP response.
        lose_response = True
        page.click("#create")
        page.click(".confirm .primary")
        page.wait_for_selector("#title:has-text('未能确认')")
        page.click("#dismiss")
        selected.wait_for()
        assert service.create_session.call_count == 2
        assert not errors
        browser.close()
