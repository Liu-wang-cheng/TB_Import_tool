# -*- coding: utf-8 -*-
"""钉钉发版通知：内容组装/加签/脱敏/调试与正式机器人选择"""
import base64
import hashlib
import hmac
import json
from urllib import parse

from tools import notify_release as nr


def test_brief_notes_strips_headings_and_limits_lines():
    notes = "### 新增\n\n- A\n### 修复\n- B\n- C\n- D"
    out = nr.brief_notes(notes, max_lines=3, max_chars=200)
    assert "###" not in out
    assert out.splitlines() == ["**新增**", "- A", "**修复**"]
    assert "B" not in out


def test_brief_notes_skips_dingtalk_skip_lines():
    notes = "\n".join([
        "- A",
        "- 登录界面改版 <!-- dingtalk-skip -->",
        "- B（不发钉钉）",
        "- C",
    ])
    out = nr.brief_notes(notes, max_lines=10)
    assert "A" in out and "B" not in out and "C" in out
    assert "登录界面" not in out


def test_brief_notes_truncates_long_text():
    out = nr.brief_notes("- " + "x" * 1000, max_lines=1, max_chars=20)
    assert len(out) <= 21 and out.endswith("…")


def test_build_markdown_matches_autotest_format():
    text = nr.build_markdown("2.0.57", "- 修复 A", "https://x/y.zip")
    assert "### 智能缺陷管理平台 v2.0.57 发布" in text
    assert "**版本号**：2.0.57" in text
    assert "**发布时间**：" in text and "（北京时间）" in text
    assert "**变更内容**" in text
    assert "- 修复 A" in text
    assert "[下载 v2.0.57](https://x/y.zip)" in text


def test_build_markdown_debug_prefix():
    text = nr.build_markdown("2.0.57", "- A", title_prefix="【调试】")
    assert text.startswith("### 【调试】智能缺陷管理平台 v2.0.57 发布")


def test_sign_url_matches_dingtalk_formula():
    secret = "SEC-test"
    ts = 1700000000000
    url = nr.sign_url(
        "https://oapi.dingtalk.com/robot/send?access_token=abc",
        secret, timestamp=ts)
    q = parse.parse_qs(parse.urlparse(url).query)
    assert q["timestamp"] == [str(ts)]
    expected = base64.b64encode(
        hmac.new(secret.encode(), ("%s\n%s" % (ts, secret)).encode(),
                 hashlib.sha256).digest()).decode()
    assert q["sign"] == [expected]


def test_sign_url_without_secret_unchanged():
    url = "https://oapi.dingtalk.com/robot/send?access_token=abc"
    assert nr.sign_url(url, "") == url


def test_redact_url_hides_token_and_sign():
    url = ("https://oapi.dingtalk.com/robot/send?access_token=secret123"
           "&timestamp=1&sign=XYZ")
    out = nr.redact_url(url)
    assert "secret123" not in out and "XYZ" not in out
    assert "access_token=***" in out


def test_changelog_section_from_readme(tmp_path):
    p = tmp_path / "README.md"
    p.write_text("# 履历\n\n### v2.0.57 (2026-12-04)\n\n- 甲\n- 乙\n\n"
                 "### v2.0.56 (2026-12-03)\n\n- 丙\n", encoding="utf-8")
    assert nr.changelog_section(str(p), "2.0.57").strip() == "- 甲\n- 乙"
    assert nr.changelog_section(str(p), "9.9.9") == ""


def _version_json(tmp_path, version="2.0.57", notes="- A",
                  url="https://x/y.zip", notify_notes=None):
    data = {"version": version, "release_notes": notes,
            "download_url": url}
    data["notify_notes"] = notes if notify_notes is None else notify_notes
    p = tmp_path / "version.json"
    p.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return str(p)


def test_cli_dry_run_prints_payload(tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("DINGTALK_WEBHOOK", raising=False)
    monkeypatch.delenv("DINGTALK_WEBHOOK_RELEASE", raising=False)
    vj = _version_json(tmp_path)
    assert nr.main(["--version", "2.0.57", "--dry-run",
                    "--version-json", vj]) == 0
    out = capsys.readouterr().out
    assert '"msgtype": "markdown"' in out
    assert "智能缺陷管理平台 v2.0.57 发布" in out


def test_cli_skips_without_webhook(tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("DINGTALK_WEBHOOK", raising=False)
    monkeypatch.delenv("DINGTALK_WEBHOOK_RELEASE", raising=False)
    vj = _version_json(tmp_path)
    assert nr.main(["--version", "2.0.57", "--version-json", vj,
                    "--webhook", ""]) == 0
    assert "跳过" in capsys.readouterr().out


def test_notify_notes_preferred_over_release_notes(tmp_path, capsys,
                                                   monkeypatch):
    monkeypatch.delenv("DINGTALK_WEBHOOK", raising=False)
    monkeypatch.delenv("DINGTALK_WEBHOOK_RELEASE", raising=False)
    vj = _version_json(tmp_path, notes="- 很长的内部说明",
                       notify_notes="- 简短变更")
    assert nr.main(["--version", "2.0.57", "--version-json", vj,
                    "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "简短变更" in out and "很长的内部说明" not in out


def test_missing_notify_notes_blocks_send(tmp_path, capsys, monkeypatch):
    """没有简洁摘要时绝不能把详细 release_notes 发到群里"""
    called = []
    monkeypatch.setattr(nr, "post_json",
                        lambda *a, **k: called.append(1) or {"errcode": 0})
    vj = _version_json(tmp_path, notes="- 很长的内部说明", notify_notes="")
    assert nr.main(["--version", "2.0.57", "--version-json", vj,
                    "--webhook", "https://x/robot?access_token=a"]) == 1
    assert called == []
    assert "缺少 notify_notes" in capsys.readouterr().out


def test_cli_sends_signed_payload(tmp_path, monkeypatch):
    seen = {}

    def fake_post(url, payload, timeout=10):
        seen["url"] = url
        seen["payload"] = payload
        return {"errcode": 0, "errmsg": "ok"}

    monkeypatch.setattr(nr, "post_json", fake_post)
    monkeypatch.delenv("DINGTALK_WEBHOOK", raising=False)
    monkeypatch.delenv("DINGTALK_WEBHOOK_RELEASE", raising=False)
    vj = _version_json(tmp_path)
    assert nr.main(["--version", "2.0.57", "--version-json", vj,
                    "--webhook", "https://oapi.dingtalk.com/robot/send?access_token=a",
                    "--secret", "SEC"]) == 0
    assert "timestamp=" in seen["url"] and "sign=" in seen["url"]
    assert seen["payload"]["msgtype"] == "markdown"
    assert "智能缺陷管理平台 v2.0.57" in seen["payload"]["markdown"]["text"]


def test_debug_uses_debug_webhook_not_formal(tmp_path, monkeypatch, capsys):
    seen = {}

    def fake_post(url, payload, timeout=10):
        seen["url"] = url
        seen["payload"] = payload
        return {"errcode": 0}

    monkeypatch.setattr(nr, "post_json", fake_post)
    monkeypatch.setenv("DINGTALK_WEBHOOK", "https://debug.example/robot?access_token=d")
    monkeypatch.setenv("DINGTALK_SECRET", "")
    monkeypatch.setenv("DINGTALK_WEBHOOK_RELEASE", "https://formal.example/robot?access_token=f")
    monkeypatch.setenv("DINGTALK_SECRET_RELEASE", "")
    vj = _version_json(tmp_path)
    assert nr.main(["--version", "2.0.57", "--version-json", vj,
                    "--debug"]) == 0
    assert seen["url"].startswith("https://debug.example/")
    assert seen["payload"]["markdown"]["title"].startswith("【调试】")


def test_formal_uses_release_webhook(tmp_path, monkeypatch):
    seen = {}

    def fake_post(url, payload, timeout=10):
        seen["url"] = url
        return {"errcode": 0}

    monkeypatch.setattr(nr, "post_json", fake_post)
    monkeypatch.setenv("DINGTALK_WEBHOOK", "https://debug.example/robot?access_token=d")
    monkeypatch.setenv("DINGTALK_WEBHOOK_RELEASE", "https://formal.example/robot?access_token=f")
    monkeypatch.setenv("DINGTALK_SECRET_RELEASE", "")
    vj = _version_json(tmp_path)
    assert nr.main(["--version", "2.0.57", "--version-json", vj]) == 0
    assert seen["url"].startswith("https://formal.example/")


def test_formal_does_not_fall_back_to_debug(tmp_path, monkeypatch, capsys):
    called = []
    monkeypatch.setattr(nr, "post_json",
                        lambda *a, **k: called.append(1) or {"errcode": 0})
    monkeypatch.setenv("DINGTALK_WEBHOOK", "https://debug.example/robot?access_token=d")
    monkeypatch.delenv("DINGTALK_WEBHOOK_RELEASE", raising=False)
    vj = _version_json(tmp_path)
    assert nr.main(["--version", "2.0.57", "--version-json", vj]) == 0
    assert called == []
    assert "跳过" in capsys.readouterr().out


def test_debug_does_not_fall_back_to_release(tmp_path, monkeypatch, capsys):
    called = []
    monkeypatch.setattr(nr, "post_json",
                        lambda *a, **k: called.append(1) or {"errcode": 0})
    monkeypatch.delenv("DINGTALK_WEBHOOK", raising=False)
    monkeypatch.setenv("DINGTALK_WEBHOOK_RELEASE", "https://formal.example/robot?access_token=f")
    vj = _version_json(tmp_path)
    assert nr.main(["--version", "2.0.57", "--version-json", vj,
                    "--debug"]) == 0
    assert called == []
    assert "跳过" in capsys.readouterr().out


def test_release_metadata_preserves_notify_notes():
    """release.py 重写 version.json 时不能丢掉 notify_notes"""
    from release import build_version_data
    old = {
        "version": "2.8.32", "notify_notes": "- 简短摘要",
        "min_version": "1.0", "custom_field": "keep",
    }
    data = build_version_data(old, "2.8.33", "sha", "url", "详细说明",
                              "2026-12-11")
    assert data["notify_notes"] == "- 简短摘要"
    assert data["min_version"] == "1.0"
    assert data["custom_field"] == "keep"
    assert data["version"] == "2.8.33"
    assert data["release_notes"] == "详细说明"


def test_cli_retries_then_succeeds(tmp_path, monkeypatch):
    calls = []

    def flaky_post(url, payload, timeout=10):
        calls.append(url)
        if len(calls) < 3:
            return {"errcode": 310000, "errmsg": "sign error"}
        return {"errcode": 0}

    monkeypatch.setattr(nr, "post_json", flaky_post)
    monkeypatch.delenv("DINGTALK_WEBHOOK", raising=False)
    monkeypatch.delenv("DINGTALK_WEBHOOK_RELEASE", raising=False)
    vj = _version_json(tmp_path)
    assert nr.main(["--version", "2.0.57", "--version-json", vj,
                    "--webhook", "https://x/robot?access_token=a",
                    "--retries", "3", "--retry-wait", "0"]) == 0
    assert len(calls) == 3
