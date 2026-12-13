"""Optional Chromium check. Run explicitly with pytest on a development machine."""

import os
from collections import Counter
from unittest.mock import Mock
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient
from playwright.sync_api import sync_playwright

from ssh_hub_manager.config import load_config
from ssh_hub_manager.dashboard.app import create_app
from ssh_hub_manager.dashboard.service import DashboardService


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
    with TestClient(create_app(service, token), base_url=base, client=("127.0.0.1", 12345)) as http, \
            sync_playwright() as pw:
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
    with TestClient(create_app(service, token), base_url=base, client=("127.0.0.1", 12345)) as http, \
            sync_playwright() as pw:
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


@pytest.mark.parametrize("scheme", ["http", "https"])
def test_configuration_view(configured, scheme):
    path = configured[0]
    path.write_text(path.read_text().replace('"tmux"', '"dtach"') + r'''
[sessions.work]
target = "test"
init_profile = "work"
[sessions.empty]
target = "test"
init_profile = "empty"
[init_profiles.empty]
[init_profiles.work]
cwd = "~/workspace"
environment = { TAG = "<img src=x>" }
commands = ["echo hello\necho world", "echo 2"]
''')
    backend = Mock()
    backend.list_sessions.return_value = []
    service = DashboardService(load_config(path), backend)
    base = scheme + "://127.0.0.1:8780"
    token = "test-only-" + "a" * 32
    calls = []
    errors = []
    with TestClient(create_app(service, token), base_url=base, client=("127.0.0.1", 12345)) as http, \
            sync_playwright() as pw:
        def route(handler):
            request = handler.request
            assert request.method == "GET" and request.url.startswith(base + "/")
            calls.append(urlsplit(request.url).path)
            headers = {k: v for k, v in request.headers.items() if k in ("authorization", "origin")}
            response = http.get(request.url, headers=headers)
            handler.fulfill(status=response.status_code, headers=dict(response.headers), body=response.content)

        browser = pw.chromium.launch(executable_path=os.getenv("CHROMIUM_EXECUTABLE"))
        page = browser.new_page()
        page.set_default_timeout(8000)
        page.route("**/*", route)
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.goto(base)
        page.fill("#token", token)
        page.click("#login button")
        page.wait_for_selector("#sessions .empty")
        assert not any("/configurations/" in p for p in calls)
        assert page.locator("#views button").all_text_contents() == ["会话概览", "主机配置", "模板配置"]
        page.click("#hosts-tab")
        if scheme == "http":
            assert page.is_visible("#hosts-hint") and not page.is_visible("#hosts-panel")
            assert not page.is_visible("#new-host") and not page.locator("#content input[type=password]").count()
            assert "/static/enrollment.mjs" not in calls
            assert not any("/configurations/targets" in p for p in calls)
        else:
            page.wait_for_selector("#host-rows:has-text('test-default')")
            assert page.get_by_text("删除主机", exact=True).is_disabled()
            assert "3 个模板引用" in page.inner_text("#host-rows")
            page.locator("#host-rows button").first.click()
            page.wait_for_selector("#content:has-text('已填写私钥路径')")
            assert "未检查文件" in page.inner_text("#content")
            assert str(path.parent) not in page.inner_text("#content")
            page.click("#dismiss")
        page.click("#config-tab")
        assert not page.locator("#host-rows tr").count()
        page.wait_for_selector("#templates:has-text('work')")
        assert page.locator("#templates tr").count() == 3
        detail = page.locator("#templates button")
        if scheme == "http":
            assert page.is_visible("#https-hint") and not detail.count()
            assert not page.is_visible("#apply-gateway")
            assert "/api/v1/configurations/gateway" not in calls
            assert not any("/configurations/sessions/" in p for p in calls)
        else:
            detail.first.click()
            page.wait_for_selector("#content:has-text('无 InitProfile')")
            page.click("#dismiss")
            detail.nth(2).click()
            page.wait_for_selector("#content:has-text('无启动命令')")
            assert ".bashrc" in page.inner_text("#content")
            page.click("#dismiss")
            page.set_viewport_size({"width": 390, "height": 844})
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            original = detail.first.element_handle()
            path.write_text(path.read_text() + "\n# new revision\n")
            detail.nth(1).click()
            page.wait_for_selector("#content:has-text('已更改')")
            original.wait_for_element_state("hidden")
            page.click("#dismiss")
            detail.nth(1).click()
            page.wait_for_selector(".commands pre")
            assert page.locator(".commands pre").all_text_contents() == ["echo hello\necho world", "echo 2"]
            assert "<img src=x>" in page.inner_text("#content") and not page.locator("#content img").count()
            assert page.locator("dialog").evaluate("d => d.scrollWidth <= d.clientWidth")
            page.keyboard.press("Escape")
            page.wait_for_selector("#content pre", state="detached")
        page.click("#overview-tab")
        assert page.is_visible("#create")
        page.click("#logout")
        assert not page.locator("#templates tr").count() and not errors
        browser.close()


def test_edit_configuration(configured, monkeypatch):
    path = configured[0]
    path.write_text(path.read_text().replace('"tmux"', '"dtach"') + '''
init_profile = "shared"
[sessions.other]
target = "test"
init_profile = "shared"
[init_profiles.shared]
commands = ["first", "second"]
''')
    path.chmod(0o600)
    backend = Mock()
    backend.list_sessions.return_value = []
    service = DashboardService(load_config(path), backend, path=path)
    base = "https://127.0.0.1:8780"
    token = "test-only-" + "a" * 32
    errors = []
    with TestClient(create_app(service, token), base_url=base, client=("127.0.0.1", 12345)) as http, \
            sync_playwright() as pw:
        def route(handler):
            request = handler.request
            headers = {k: v for k, v in request.headers.items()
                       if k in ("authorization", "origin", "content-type", "if-match")}
            res = http.request(request.method, request.url, headers=headers, content=request.post_data_buffer)
            handler.fulfill(status=res.status_code, headers=dict(res.headers), body=res.content)

        browser = pw.chromium.launch(executable_path=os.getenv("CHROMIUM_EXECUTABLE"))
        page = browser.new_page()
        page.set_default_timeout(6000)
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.route("**/*", route)
        page.goto(base)
        page.fill("#token", token)
        page.click("#login button")
        page.click("#config-tab")
        page.click("#apply-gateway")
        page.wait_for_selector("#config-error:has-text('ssh-hub-gateway.service')")
        assert "状态未知" in page.inner_text("#templates")
        page.locator("#templates button").first.click()
        page.get_by_text("编辑初始化", exact=True).click()
        page.get_by_label("新配置名称").fill("own")
        page.get_by_text("添加变量").click()
        page.get_by_label("变量名").fill("MODE")
        page.get_by_label("变量值").fill("<test>")
        page.get_by_text("下移").first.click()
        page.get_by_text("保存修改").click()
        page.wait_for_selector("#title:has-text('配置已保存')")
        config = load_config(path)
        assert config.init_profiles["own"].commands == ("second", "first")
        assert config.init_profiles["own"].environment == {"MODE": "<test>"}
        assert config.sessions["other"].init_profile == "shared"
        page.get_by_text("重新查看详情").click()
        page.get_by_text("编辑模板", exact=True).click()
        page.get_by_label("记录新终端日志").uncheck()
        page.get_by_text("保存修改").click()
        page.wait_for_selector("#title:has-text('配置已保存')")
        assert not load_config(path).sessions["test-default"].logging
        page.get_by_text("重新查看详情").click()
        page.get_by_text("编辑模板", exact=True).click()
        assert page.get_by_label("模板名称").is_disabled()
        assert page.get_by_label("Gateway 监听端口").is_disabled()
        assert "保存不重启" in page.inner_text("#content")
        page.click("#dismiss")
        page.click("#hosts-tab")
        page.locator("#host-rows button").first.click()
        page.get_by_text("编辑主机", exact=True).click()
        page.get_by_label("启用主机").uncheck()
        path.write_text(path.read_text() + "\n# external change\n")
        page.get_by_text("保存修改").click()
        page.wait_for_selector(".editor [role=alert]:has-text('配置已变化')")
        assert not page.get_by_label("启用主机").is_checked()
        assert load_config(path).targets["test"].enabled
        page.click("#dismiss")
        page.click("#config-tab")
        page.locator("#templates button").last.click()
        page.get_by_text("编辑模板", exact=True).click()
        page.get_by_label("启用模板").uncheck()
        page.get_by_text("保存修改").click()
        page.get_by_text("重新查看详情").click()
        page.get_by_text("编辑模板", exact=True).click()
        page.get_by_label("模板名称").fill("second")
        page.get_by_label("确认单独改名").check()
        page.get_by_text("保存修改").click()
        page.wait_for_selector("#content:has-text('other → second')")
        page.get_by_text("重新查看详情").click()
        page.wait_for_selector("#title:has-text('second')")
        page.get_by_text("删除模板", exact=True).click()
        page.get_by_text("确认删除", exact=True).click()
        page.wait_for_selector("#title:has-text('已删除模板')")
        assert load_config(path).retired_sessions == {"other": "test", "second": "test"}
        page.click("#dismiss")
        page.click("#resources")
        page.wait_for_selector("#content:has-text('shared')")
        assert "删除主机" not in page.inner_text("#content")
        page.locator("button:enabled", has_text="删除初始化配置").click()
        page.get_by_text("确认删除", exact=True).click()
        page.wait_for_selector("#title:has-text('已删除初始化配置')")
        assert set(load_config(path).init_profiles) == {"own"}
        page.click("#dismiss")
        page.click("#new-template")
        page.get_by_label("模板名称").fill("other")
        page.get_by_role("combobox", name="初始化配置").select_option("own")
        page.get_by_text("保存模板", exact=True).click()
        page.wait_for_selector(".editor [role=alert]:has-text('已退役')")
        assert page.get_by_label("模板名称").input_value() == "other"
        page.get_by_label("模板名称").fill("extra-lab")
        page.get_by_text("保存模板", exact=True).click()
        page.wait_for_selector("#title:has-text('配置已保存')")
        new = load_config(path).sessions["extra-lab"]
        assert new.target == "test" and new.init_profile == "own" and new.listen_port >= 2201
        assert "未确认统一 Gateway" in page.locator("#detail").inner_text()
        assert "无需重复保存" in page.locator("#detail").inner_text()
        page.get_by_text("重新查看详情").click()
        page.wait_for_selector("#title:has-text('extra-lab')")
        backend.coordinator.ensure_session.assert_not_called()
        monkeypatch.setattr("ssh_hub_manager.dashboard.edits._require_inactive_unit", Mock())
        page.get_by_text("编辑模板", exact=True).click()
        page.get_by_label("启用模板").uncheck()
        page.get_by_text("保存修改").click()
        page.get_by_text("重新查看详情").click()
        page.get_by_text("编辑模板", exact=True).click()
        page.get_by_label("模板名称").fill("extra-renamed")
        page.get_by_label("确认单独改名").check()
        page.get_by_text("保存修改").click()
        page.wait_for_selector("#content:has-text('extra-lab → extra-renamed')")
        assert "统一 Gateway 才会开放新入口" in page.inner_text("#content")
        assert "systemctl" not in page.inner_text("#content")
        page.click("#dismiss")
        path.write_text(path.read_text() + """
[targets.unused]
enabled = false
identity_file = "private-example"
""")
        page.click("#hosts-tab")
        unused = page.locator("#host-rows tr", has_text="unused")
        unused.wait_for()
        assert "待补全" in unused.inner_text() and "已填写私钥路径" in unused.inner_text()
        unused.get_by_text("查看详情").click()
        page.get_by_text("编辑主机", exact=True).click()
        page.get_by_label("主机地址").fill("lab.example")
        page.get_by_label("SSH 用户").fill("ops")
        page.get_by_text("保存修改").click()
        page.get_by_text("重新查看详情").click()
        page.wait_for_selector("#content:has-text('lab.example')")
        assert load_config(path).targets["unused"].host == "lab.example"
        page.click("#dismiss")
        unused.get_by_text("删除主机").click()
        page.get_by_text("确认删除").click()
        page.wait_for_selector("#title:has-text('已删除主机')")
        unused.wait_for(state="detached")
        assert "unused" not in load_config(path).targets
        page.click("#dismiss")
        page.locator("#host-rows button").first.click()
        page.get_by_text("编辑主机", exact=True).click()
        alias = page.get_by_label("主机别名")
        assert alias.is_enabled() and alias.input_value() == "test"
        assert page.get_by_label("启用主机").is_checked()
        alias.fill("renamed-host")
        page.get_by_text("保存修改", exact=True).click()
        page.wait_for_selector("#content:has-text('test → renamed-host')")
        page.get_by_text("重新查看详情").click()
        page.wait_for_selector("#title:has-text('renamed-host')")
        assert all(row.target == "renamed-host" for row in load_config(path).sessions.values())
        page.click("#dismiss")
        page.wait_for_selector("#host-rows:has-text('renamed-host')")
        page.click("#logout")
        assert not page.locator("#host-rows tr").count()
        assert not errors
        browser.close()


def test_enrollment_wizard(configured, monkeypatch):
    import ipaddress
    from unittest.mock import AsyncMock

    import asyncssh
    from ssh_hub_manager.dashboard import enrollment
    from ssh_hub_manager.enrollment import Result

    path, _, _, hosts = configured
    monkeypatch.setenv("HOME", str(path.parent))
    hosts.write_text("")
    host_key = asyncssh.generate_private_key("ssh-ed25519").convert_to_public()
    monkeypatch.setattr(asyncssh, "get_server_host_key", AsyncMock(return_value=host_key))
    calls, errors = [], []

    def install(spec, *, bootstrap, **kwargs):
        assert spec.name == "lab" and spec.user == "owner"
        assert bootstrap.get_password() == "disposable"
        calls.append(spec.mode)
        return Result(spec.name, stage="save", verified=True, saved=True,
                      enabled=True, gateway="applied", installation="added",
                      key_fingerprint=host_key.get_fingerprint())

    monkeypatch.setattr(enrollment, "enroll", install)
    base = "https://127.0.0.1:8780"
    token = "browser-only-" + "a" * 32
    backend = Mock()
    backend.list_sessions.return_value = []
    app = create_app(DashboardService(load_config(path), backend), token,
                     enrollment_networks=[ipaddress.ip_network("192.0.2.0/24")])
    with TestClient(app, base_url=base, client=("127.0.0.1", 12345)) as http, sync_playwright() as pw:
        def route(handler):
            request = handler.request
            headers = {k: v for k, v in request.headers.items()
                       if k in ("authorization", "origin", "content-type", "if-match")}
            res = http.request(request.method, request.url, headers=headers, content=request.post_data_buffer)
            handler.fulfill(status=res.status_code, headers=dict(res.headers), body=res.content)

        browser = pw.chromium.launch(executable_path=os.getenv("CHROMIUM_EXECUTABLE"))
        page = browser.new_page(viewport={"width": 390, "height": 844})
        page.set_default_timeout(7000)
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.route("**/*", route)
        page.goto(base)
        page.fill("#token", token)
        page.click("#login button")
        page.click("#hosts-tab")
        page.click("#new-host")
        page.get_by_label("主机别名").fill("lab")
        page.get_by_label("主机 IPv4 地址").fill("192.0.2.11")
        page.get_by_label("SSH 用户").fill("owner")
        page.get_by_text("读取主机指纹", exact=True).click()
        page.get_by_label("独立核实的 SHA256 指纹").fill("wrong")
        page.get_by_text("确认指纹", exact=True).click()
        page.wait_for_selector("#content [role=alert]:has-text('指纹不一致')")
        assert not page.locator("#content input[type=password]").count() and not calls
        page.get_by_label("独立核实的 SHA256 指纹").fill(host_key.get_fingerprint())
        page.get_by_text("确认指纹", exact=True).click()
        page.get_by_label("临时登录密码").fill("-----BEGIN OPENSSH PRIVATE KEY-----")
        page.get_by_text("安装并验证", exact=True).click()
        page.wait_for_selector("#content [role=alert]:has-text('请勿粘贴私钥')")
        assert not calls and not page.get_by_label("临时登录密码").input_value()
        page.get_by_label("临时登录密码").fill("not-sent")
        page.get_by_label("临时登录方式").select_option("local_key")
        page.wait_for_selector("#content select:has-text('没有可用')")
        assert not page.locator("#content input[type=password]").count()
        page.get_by_label("临时登录方式").select_option("password")
        assert not page.get_by_label("临时登录密码").input_value()
        page.get_by_label("临时登录密码").fill("disposable")
        page.get_by_text("安装并验证", exact=True).click()
        page.wait_for_selector("#content:has-text('主机已保存')")
        assert page.evaluate("document.querySelector('dialog').scrollWidth <= document.querySelector('dialog').clientWidth")
        assert not page.locator("#content input[type=password]").count()
        assert not page.evaluate("localStorage.length + sessionStorage.length")
        assert calls == ["initialize"] and not errors
        browser.close()
