"""VPN 客户端：命令构建、指纹解析、TOFU、缺失依赖降级、断开清理"""
import socket
import threading
from unittest.mock import MagicMock

import pytest

from src.vpn_client import (
    VpnClient, find_openconnect, is_reachable, parse_certificate_pin,
    parse_host_port, terminate_active_connections,
)


@pytest.fixture(autouse=True)
def _clear_active_procs():
    """全局进程注册表要在用例间清理，避免假进程影响 terminate 测试"""
    import src.vpn_client as mod
    with mod._ACTIVE_LOCK:
        mod._ACTIVE_PROCS.clear()
    yield
    with mod._ACTIVE_LOCK:
        mod._ACTIVE_PROCS.clear()


class TestParsers:
    def test_parse_host_port_variants(self):
        assert parse_host_port("10.10.3.67:8080") == ("10.10.3.67", 8080)
        assert parse_host_port("http://10.10.3.67:8080/index.php?m=bug") == (
            "10.10.3.67", 8080)
        assert parse_host_port("vpn.example.com") == ("vpn.example.com", 0)
        assert parse_host_port("") == ("", 0)

    def test_parse_certificate_pin(self):
        out = ("None of the 1 fingerprint(s) specified via --servercert match "
               "server's certificate: pin-sha256:LS2XrKkkw3qy5u8NLsW+qNi1N9"
               "vCMpKo2Cq+51OKxIY=\n")
        assert parse_certificate_pin(out) == (
            "pin-sha256:LS2XrKkkw3qy5u8NLsW+qNi1N9vCMpKo2Cq+51OKxIY=")
        assert parse_certificate_pin("no cert info") is None


class TestFindOpenconnect:
    def test_prefers_existing_path(self, monkeypatch):
        import src.vpn_client as mod
        monkeypatch.setattr(mod.os.path, "isfile",
                            lambda p: p.endswith("openconnect.exe"))
        assert find_openconnect().endswith("openconnect.exe")

    def test_missing_returns_none(self, monkeypatch):
        import src.vpn_client as mod
        monkeypatch.setattr(mod.os.path, "isfile", lambda p: False)
        monkeypatch.setattr(mod.shutil, "which", lambda n: None)
        assert find_openconnect() is None


class TestReachability:
    def test_reachable_with_local_server(self):
        srv = socket.socket()
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        port = srv.getsockname()[1]

        def accept_once():
            try:
                c, _ = srv.accept()
                c.close()
            except OSError:
                pass

        threading.Thread(target=accept_once, daemon=True).start()
        assert is_reachable("127.0.0.1", port, timeout=2) is True
        srv.close()

    def test_unreachable_port(self):
        assert is_reachable("127.0.0.1", 1, timeout=0.5) is False


# ── 用假进程验证命令构建与 TOFU ──────────────────────

class _FakeStdout:
    def __init__(self, lines):
        self._lines = [ln.encode("utf-8") + b"\n" for ln in lines]

    def readline(self):
        return self._lines.pop(0) if self._lines else b""


class _FakeStdin:
    def __init__(self):
        self.written = b""

    def write(self, data):
        self.written += data

    def flush(self):
        pass


class _FakeProc:
    def __init__(self, cmd, lines, exit_code=0, **kwargs):
        self.cmd = cmd
        self.stdin = _FakeStdin()
        self.stdout = _FakeStdout(lines)
        self._alive = True
        self._exit_code = exit_code
        self.terminated = False

    def poll(self):
        # 保持"运行中"直到被 terminate：测试用短超时控制失败分支，
        # 避免读取线程与断言之间的竞态
        return None if self._alive else self._exit_code

    def terminate(self):
        self.terminated = True
        self._alive = False

    def wait(self, timeout=None):
        return self._exit_code

    def kill(self):
        self._alive = False


def _client(**overrides):
    cfg = {
        "enabled": True,
        "server": "vpn.example.com",
        "port": 50443,
        "username": "u",
        "password": "secret-pw",
        "servercert": "",
        "probe_host": "10.0.0.5",
        "probe_port": 8080,
        "timeout": 3,
        "auto_trust_cert": True,
    }
    cfg.update(overrides)
    return VpnClient(cfg)


class TestConnect:
    def test_disabled_returns_ok(self):
        c = VpnClient({"enabled": False})
        assert c.connect() == (True, "未启用 VPN")

    def test_incomplete_config_returns_error(self):
        ok, msg = VpnClient({"enabled": True, "server": ""}).connect()
        assert ok is False and "不完整" in msg

    def test_missing_openconnect_graceful(self, monkeypatch):
        import src.vpn_client as mod
        monkeypatch.setattr(mod, "find_openconnect", lambda: None)
        monkeypatch.setattr(mod, "is_reachable", lambda *a, **k: False)
        ok, msg = _client().connect()
        assert ok is False
        assert "未检测到 OpenConnect" in msg
        assert "choco install openconnect" in msg

    def test_already_reachable_skips(self, monkeypatch):
        import src.vpn_client as mod
        monkeypatch.setattr(mod, "is_reachable", lambda *a, **k: True)
        ok, msg = _client().connect()
        assert ok is True and "已可达" in msg

    def test_password_not_in_argv_and_success(self, monkeypatch):
        import src.vpn_client as mod
        monkeypatch.setattr(mod, "find_openconnect", lambda: "oc.exe")
        monkeypatch.setattr(mod, "is_reachable", lambda *a, **k: True)
        procs = []

        def fake_popen(cmd, **kwargs):
            p = _FakeProc(cmd, ["Configured as 10.0.0.2, with SSL disconnected and DTLS established"],
                          exit_code=0, **kwargs)
            procs.append(p)
            return p

        monkeypatch.setattr(mod.subprocess, "Popen", fake_popen)
        ok, msg = _client(probe_host="", probe_port=0).connect()
        assert ok is True
        cmd = procs[0].cmd
        assert all("secret-pw" not in str(part) for part in cmd)  # 密码不入 argv
        assert b"secret-pw" in procs[0].stdin.written            # 密码走 stdin
        assert "--protocol=fortinet" in cmd
        assert "vpn.example.com:50443" in cmd
        assert "--non-inter" in cmd

    def test_tofu_retry_with_detected_pin(self, monkeypatch):
        import src.vpn_client as mod
        monkeypatch.setattr(mod, "find_openconnect", lambda: "oc.exe")
        monkeypatch.setattr(mod, "is_reachable", lambda *a, **k: True)
        mismatch = ("None of the 1 fingerprint(s) specified via --servercert "
                    "match server's certificate: pin-sha256:AAAA=")
        procs = []
        outputs = [[mismatch], ["Configured as 10.0.0.2, with SSL disconnected and DTLS established"]]

        def fake_popen(cmd, **kwargs):
            p = _FakeProc(cmd, outputs[len(procs)], exit_code=1, **kwargs)
            procs.append(p)
            return p

        monkeypatch.setattr(mod.subprocess, "Popen", fake_popen)
        client = _client(probe_host="", probe_port=0, timeout=1)
        # 第一次探测让循环快速退出：is_reachable True 但需先看到成功标记；
        # 首个输出无成功标记且进程退出 → 失败 → 解析指纹重试
        ok, msg = client.connect()
        assert ok is True
        assert client.servercert == "pin-sha256:AAAA="
        assert len(procs) == 2
        # 第一次用占位指纹探测真实指纹，第二次用探测到的指纹
        assert any("--servercert=pin-sha256:AAAAAAAAAAAA" in str(p.cmd)
                   for p in procs[:1])
        assert any("--servercert=pin-sha256:AAAA=" in p.cmd for p in procs)

    def test_no_dtls_flag_added(self, monkeypatch):
        import src.vpn_client as mod
        monkeypatch.setattr(mod, "find_openconnect", lambda: "oc.exe")
        monkeypatch.setattr(mod, "is_reachable", lambda *a, **k: True)
        procs = []

        def fake_popen(cmd, **kwargs):
            p = _FakeProc(cmd, ["Configured as 10.0.0.2"], **kwargs)
            procs.append(p)
            return p

        monkeypatch.setattr(mod.subprocess, "Popen", fake_popen)
        ok, _ = _client(probe_host="", probe_port=0,
                        no_dtls=True).connect()
        assert ok is True
        assert "--no-dtls" in procs[0].cmd

    def test_auto_fallback_to_tcp_on_dtls_failure(self, monkeypatch):
        import src.vpn_client as mod
        monkeypatch.setattr(mod, "find_openconnect", lambda: "oc.exe")
        mismatch = ("match server's certificate: "
                    "pin-sha256:AAAA=")
        outputs = [
            [mismatch],
            ['Detected dead peer!',
             'svrhello status was "fail" rather than "ok"',
             'Failed to connect DTLS tunnel; using HTTPS instead'],
            ["Configured as 10.0.0.2"],
        ]
        procs = []

        def fake_popen(cmd, **kwargs):
            p = _FakeProc(cmd, outputs[len(procs)], exit_code=1, **kwargs)
            procs.append(p)
            return p

        monkeypatch.setattr(mod.subprocess, "Popen", fake_popen)
        ok, msg = _client(probe_host="", probe_port=0,
                          timeout=1).connect()
        assert ok is True
        assert "自动回退 TCP" in msg
        assert len(procs) == 3
        assert "--no-dtls" not in procs[0].cmd
        assert "--no-dtls" not in procs[1].cmd
        assert "--no-dtls" in procs[2].cmd

    def test_no_tcp_fallback_on_auth_failure(self, monkeypatch):
        import src.vpn_client as mod
        monkeypatch.setattr(mod, "find_openconnect", lambda: "oc.exe")
        procs = []

        def fake_popen(cmd, **kwargs):
            p = _FakeProc(cmd, ["Failed to complete authentication"],
                          exit_code=1, **kwargs)
            procs.append(p)
            return p

        monkeypatch.setattr(mod.subprocess, "Popen", fake_popen)
        ok, msg = _client(servercert="pin-sha256:AAAA=", probe_host="",
                          probe_port=0, timeout=1).connect()
        assert ok is False
        assert "账号或密码" in msg
        assert len(procs) == 1
        assert "--no-dtls" not in procs[0].cmd

    def test_failure_message_hint_for_admin(self, monkeypatch):
        import src.vpn_client as mod
        monkeypatch.setattr(mod, "find_openconnect", lambda: "oc.exe")
        monkeypatch.setattr(mod, "is_reachable", lambda *a, **k: False)

        def fake_popen(cmd, **kwargs):
            return _FakeProc(cmd, ["Failed to create Wintun adapter",
                                   "Access is denied"], exit_code=1, **kwargs)

        monkeypatch.setattr(mod.subprocess, "Popen", fake_popen)
        ok, msg = _client(probe_host="", probe_port=0, timeout=1).connect()
        assert ok is False
        assert "管理员" in msg


class TestErrorHints:
    def test_success_output_not_misjudged_as_auth_failure(self):
        text = ("Configured as 10.0.0.2\n"
                "Session authentication will expire at 2026-11-04")
        assert VpnClient._error_hint(text) == ""

    def test_failed_authentication_hint(self):
        assert "账号或密码" in VpnClient._error_hint(
            "Failed to complete authentication")

    def test_session_terminated_hint(self):
        assert "会话" in VpnClient._error_hint("Session terminated by server")

    def test_wintun_failure_hint(self):
        assert "虚拟网卡" in VpnClient._error_hint(
            "Failed to create Wintun adapter")

    def test_wintun_success_plus_unrelated_failure_no_false_hint(self):
        """Using Wintun device + 其它失败行，不得误报虚拟网卡失败"""
        text = ("Using Wintun device 'vpn'\n"
                "Establishing PPP tunnel over TLS failed")
        assert "虚拟网卡" not in VpnClient._error_hint(text)

    def test_403_portal_hint(self):
        text = ("Got HTTP response: HTTP/1.1 403 Forbidden\n"
                "Unexpected 403 result from server")
        assert "403" in VpnClient._error_hint(text)

    def test_dtls_dead_peer_hint(self):
        assert "DTLS" in VpnClient._error_hint("Detected dead peer!")


class TestProbeFailureMessage:
    def test_tunnel_up_but_probe_unreachable(self, monkeypatch):
        import src.vpn_client as mod
        monkeypatch.setattr(mod, "find_openconnect", lambda: "oc.exe")
        monkeypatch.setattr(mod, "is_reachable", lambda *a, **k: False)

        def fake_popen(cmd, **kwargs):
            return _FakeProc(cmd, [
                "Configured as 10.0.0.2, with SSL disconnected",
                "Session authentication will expire at 2026-11-04",
            ], exit_code=0, **kwargs)

        monkeypatch.setattr(mod.subprocess, "Popen", fake_popen)
        ok, msg = _client(timeout=1).connect()
        assert ok is False
        assert "隧道已建立" in msg
        assert "10.0.0.5:8080" in msg
        assert "账号或密码" not in msg


class TestLlmBypass:
    def test_collect_private_llm_host(self):
        from src.vpn_client import collect_llm_bypass_hosts
        assert collect_llm_bypass_hosts({
            "classifier": {"llm": {
                "base_url": "http://192.168.160.145:8081/v1"}}}
        ) == ["192.168.160.145"]

    def test_collect_nested_classifier(self):
        from src.vpn_client import collect_llm_bypass_hosts
        assert collect_llm_bypass_hosts({
            "classifier": {"classifier": {"llm": {
                "base_url": "http://10.1.2.3:8080/v1"}}}}
        ) == ["10.1.2.3"]

    def test_public_host_ignored(self):
        from src.vpn_client import collect_llm_bypass_hosts
        assert collect_llm_bypass_hosts({
            "classifier": {"llm": {
                "base_url": "https://api.example.com/v1"}}}
        ) == []

    def test_prepare_bypass_routes(self, monkeypatch):
        import src.vpn_client as mod
        monkeypatch.setattr(mod, "_find_net_route", lambda ip: {
            "NextHop": "192.168.10.1", "InterfaceIndex": 12,
            "DestinationPrefix": "0.0.0.0/0"})
        c = VpnClient({"enabled": True,
                       "bypass_hosts": ["192.168.160.145"]})
        c._prepare_bypass_routes()
        assert c._bypass_routes == [
            ("192.168.160.145", "192.168.10.1", 12)]

    def test_add_and_remove_routes(self, monkeypatch):
        import src.vpn_client as mod
        calls = []
        monkeypatch.setattr(mod, "_get_host_route", lambda ip: {})
        monkeypatch.setattr(
            mod, "_add_host_route",
            lambda ip, nh, idx: calls.append(("add", ip, nh, idx)) or (True, ""))
        monkeypatch.setattr(
            mod, "_remove_host_route",
            lambda ip: calls.append(("del", ip)) or True)
        c = VpnClient({"enabled": True, "bypass_hosts": []})
        c._bypass_routes = [("192.168.160.145", "192.168.10.1", 12)]
        c._add_bypass_routes()
        c._remove_bypass_routes()
        assert calls == [
            ("add", "192.168.160.145", "192.168.10.1", 12),
            ("del", "192.168.160.145"),
        ]

    def test_existing_correct_route_skipped(self, monkeypatch):
        """已存在的直连路由网关与当前网络一致 → 跳过不重复添加"""
        import src.vpn_client as mod
        calls = []
        monkeypatch.setattr(mod, "_get_host_route", lambda ip: {
            "NextHop": "192.168.252.1", "InterfaceIndex": 12})
        monkeypatch.setattr(
            mod, "_add_host_route",
            lambda ip, nh, idx: calls.append(("add", ip, nh, idx)) or (True, ""))
        monkeypatch.setattr(
            mod, "_remove_host_route",
            lambda ip: calls.append(("del", ip)) or True)
        c = VpnClient({"enabled": True, "bypass_hosts": []})
        c._bypass_routes = [("192.168.160.145", "192.168.252.1", 12)]
        c._add_bypass_routes()
        assert calls == []
        assert c._added_bypass_ips == []

    def test_stale_route_rebuilt(self, monkeypatch):
        """残留主机路由网关已失效（网络切换）→ 删除并用当前网关重建"""
        import src.vpn_client as mod
        calls = []
        monkeypatch.setattr(mod, "_get_host_route", lambda ip: {
            "NextHop": "192.168.10.1", "InterfaceIndex": 12})
        monkeypatch.setattr(
            mod, "_add_host_route",
            lambda ip, nh, idx: calls.append(("add", ip, nh, idx)) or (True, ""))
        monkeypatch.setattr(
            mod, "_remove_host_route",
            lambda ip: calls.append(("del", ip)) or True)
        c = VpnClient({"enabled": True, "bypass_hosts": []})
        c._bypass_routes = [("192.168.160.145", "192.168.252.1", 12)]
        c._add_bypass_routes()
        assert calls == [
            ("del", "192.168.160.145"),
            ("add", "192.168.160.145", "192.168.252.1", 12),
        ]
        c._remove_bypass_routes()
        assert calls[-1] == ("del", "192.168.160.145")


class TestDisconnect:
    def test_disconnect_terminates_process(self, monkeypatch):
        import src.vpn_client as mod
        monkeypatch.setattr(mod, "is_reachable", lambda *a, **k: False)
        client = _client()
        proc = _FakeProc("oc.exe", ["x"], exit_code=0)
        client._proc = proc
        ok, msg = client.disconnect()
        assert ok is True
        assert proc.terminated is True
        assert client._proc is None


class TestWintunCleanupAndRetry:
    """快速重连残留 Wintun 网卡：清理 + 探测不可达重试一次"""

    def test_is_real_openconnect(self):
        import src.vpn_client as mod
        assert mod._is_real_openconnect(
            r"C:\x\_internal\tools\vpn\openconnect.exe")
        assert mod._is_real_openconnect(
            r"C:\Program Files\OpenConnect\openconnect.exe")
        assert not mod._is_real_openconnect("oc.exe")

    def test_cleanup_skips_when_openconnect_running(self, monkeypatch):
        import src.vpn_client as mod
        monkeypatch.setattr(mod, "_openconnect_running", lambda: True)
        called = []
        monkeypatch.setattr(mod.subprocess, "run",
                            lambda *a, **k: called.append(1))
        assert mod._cleanup_wintun_adapters("vpn.example.com:50443") == 0
        assert called == []

    def test_cleanup_removes_matching_wintun(self, monkeypatch):
        import src.vpn_client as mod
        monkeypatch.setattr(mod, "_openconnect_running", lambda: False)
        seen = {}

        class R:
            stdout = "1\n"
            returncode = 0

        def fake_run(args, **kwargs):
            seen["args"] = args
            seen["env"] = kwargs.get("env") or {}
            return R()

        monkeypatch.setattr(mod.subprocess, "run", fake_run)
        assert mod._cleanup_wintun_adapters("vpn.fsyxrobot.com:50443") == 1
        script = " ".join(seen["args"])
        assert "Wintun" in script and "Remove-NetAdapter" in script
        assert seen["env"]["TB_VPN_HOST"] == "vpn.fsyxrobot.com"

    def test_probe_unreachable_retries_once(self, monkeypatch):
        import src.vpn_client as mod
        monkeypatch.setattr(mod, "find_openconnect", lambda: "oc.exe")
        monkeypatch.setattr(mod, "is_reachable", lambda *a, **k: False)
        monkeypatch.setattr(mod.time, "sleep", lambda *_: None)
        calls = []

        def fake_try(self, exe, no_dtls=None):
            calls.append(no_dtls)
            if len(calls) == 1:
                return (False,
                        "VPN 隧道已建立，但探测目标 10.0.0.5:8080 不可达。"
                        "请确认该 VPN 账号有内网访问权限", None)
            return True, "VPN 已连接，目标可达", None

        monkeypatch.setattr(mod.VpnClient, "_try_connect", fake_try)
        ok, msg = _client(probe_host="10.0.0.5", probe_port=8080).connect()
        assert ok is True
        assert len(calls) == 2

    def test_probe_unreachable_retries_only_once(self, monkeypatch):
        import src.vpn_client as mod
        monkeypatch.setattr(mod, "find_openconnect", lambda: "oc.exe")
        monkeypatch.setattr(mod, "is_reachable", lambda *a, **k: False)
        monkeypatch.setattr(mod.time, "sleep", lambda *_: None)
        calls = []

        def fake_try(self, exe, no_dtls=None):
            calls.append(no_dtls)
            return (False,
                    "VPN 隧道已建立，但探测目标 10.0.0.5:8080 不可达。"
                    "请确认该 VPN 账号有内网访问权限", None)

        monkeypatch.setattr(mod.VpnClient, "_try_connect", fake_try)
        ok, msg = _client(probe_host="10.0.0.5", probe_port=8080).connect()
        assert ok is False
        assert len(calls) == 2


class TestTerminateActiveConnections:
    """更新前必须结束残留 openconnect，否则 _internal 无法替换"""

    def test_kills_registered_running_procs(self, monkeypatch):
        import src.vpn_client as mod
        monkeypatch.setattr(mod, "_kill_bundled_openconnect", lambda d: 0)
        p1 = _FakeProc("oc.exe", ["x"])
        p2 = _FakeProc("oc.exe", ["x"])
        p2._alive = False  # 已退出，不应重复计数
        mod._register_proc(p1)
        mod._register_proc(p2)
        assert terminate_active_connections("") == 1
        assert p1._alive is False
        # 注册表已清空
        with mod._ACTIVE_LOCK:
            assert mod._ACTIVE_PROCS == set()

    def test_registry_cleared_by_disconnect(self, monkeypatch):
        import src.vpn_client as mod
        monkeypatch.setattr(mod, "is_reachable", lambda *a, **k: False)
        client = _client()
        proc = _FakeProc("oc.exe", ["x"], exit_code=0)
        client._proc = proc
        mod._register_proc(proc)
        client.disconnect()
        with mod._ACTIVE_LOCK:
            assert proc not in mod._ACTIVE_PROCS


class TestProbeTargetParsing:
    def test_https_without_port_defaults_443(self):
        from src.vpn_client import parse_probe_target
        assert parse_probe_target("https://zentao.example.com/zentao") == (
            "zentao.example.com", 443)

    def test_http_without_port_defaults_80(self):
        from src.vpn_client import parse_probe_target
        assert parse_probe_target("http://10.10.3.67/index.php") == (
            "10.10.3.67", 80)

    def test_explicit_port_kept(self):
        from src.vpn_client import parse_probe_target
        assert parse_probe_target("http://10.10.3.67:8080/x") == (
            "10.10.3.67", 8080)

    def test_no_scheme_keeps_zero(self):
        from src.vpn_client import parse_probe_target
        assert parse_probe_target("10.0.0.1") == ("10.0.0.1", 0)


class TestBundledScript:
    def test_script_passed_when_bundled(self, tmp_path, monkeypatch):
        import src.vpn_client as mod
        exe = tmp_path / "openconnect.exe"
        exe.write_text("", encoding="utf-8")
        script = tmp_path / "vpnc-script-win.js"
        script.write_text("// script", encoding="utf-8")
        monkeypatch.setattr(mod, "find_openconnect", lambda: str(exe))
        monkeypatch.setattr(mod, "is_reachable", lambda *a, **k: True)
        procs = []

        def fake_popen(cmd, **kwargs):
            p = _FakeProc(cmd, ["Configured as 10.0.0.2, with SSL disconnected and DTLS established"], **kwargs)
            procs.append(p)
            return p

        monkeypatch.setattr(mod.subprocess, "Popen", fake_popen)
        ok, _ = _client(probe_host="", probe_port=0).connect()
        assert ok is True
        assert any(f"--script={script}" in p.cmd for p in procs)
