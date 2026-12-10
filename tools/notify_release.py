# -*- coding: utf-8 -*-
"""发版成功后给钉钉群机器人发版本变更通知。

内容格式与 AutoTest 项目保持一致：
  工具名称 + 版本号 + 北京时间 + 简要变更 + 下载链接。

凭据只从环境变量读取（不落盘、不打印，与 AutoTest 一致）：
  正式发版：DINGTALK_WEBHOOK_RELEASE / DINGTALK_SECRET_RELEASE
  调试预览：DINGTALK_WEBHOOK / DINGTALK_SECRET
  ★ 不再回退到 configs/dingtalk.yaml（那是工具同步通知群，不是发版群）
"""
import argparse
import base64
import hashlib
import hmac
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib import parse, request

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

TOOL_NAME = "智能缺陷管理平台"
CST = timezone(timedelta(hours=8))

_HEADING_RE = re.compile(r"^#{1,6}\s*")
_TOKEN_RE = re.compile(r"(access_token=)[^&]+")


def force_utf8_stdout():
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass


def load_version_info(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f) or {}
    except Exception:
        return {}


def changelog_section(path, version):
    """从 README.md 的 `### vX.Y.Z` 节取正文（AutoTest 用 CHANGELOG，本项目用 README）"""
    try:
        text = Path(path).read_text(encoding="utf-8")
    except Exception:
        return ""
    ver = re.escape(str(version).lstrip("v"))
    pat = re.compile(r"^###\s*v%s\b[^\n]*\n(.*?)(?=^###\s|\Z)"
                     % ver, re.S | re.M)
    m = pat.search(text)
    return (m.group(1).strip() if m else "")


def brief_notes(notes, max_lines=6, max_chars=600):
    """压缩变更说明：去 markdown 标题符号，限制行数/字数。"""
    lines = []
    for raw in str(notes or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        # 标记了 dingtalk-skip 的条目只写进 GitHub 发布说明，不进钉钉摘要
        if "dingtalk-skip" in line or "不发钉钉" in line:
            continue
        m = _HEADING_RE.match(line)
        if m:
            line = "**%s**" % line[m.end():].strip()
        if not line or line == "****":
            continue
        lines.append(line)
        if len(lines) >= max(1, int(max_lines)):
            break
    out = "\n".join(lines)
    if len(out) > int(max_chars):
        out = out[:int(max_chars)].rstrip() + "…"
    return out


def build_markdown(version, notes, download_url="", now=None,
                   title_prefix=""):
    ts = (now or datetime.now(CST)).strftime("%Y-%m-%d %H:%M")
    parts = [
        "### %s%s v%s 发布" % (title_prefix, TOOL_NAME, version),
        "**版本号**：%s" % version,
        "**发布时间**：%s（北京时间）" % ts,
        "",
        "**变更内容**",
        notes or "- （无变更说明）",
    ]
    if download_url:
        parts.extend(["", "[下载 v%s](%s)" % (version, download_url)])
    return "\n".join(parts)


def sign_url(webhook, secret, timestamp=None):
    """钉钉加签：base64(HMAC-SHA256(secret, f"{ts}\\n{secret}"))。"""
    if not secret:
        return webhook
    ts = str(int(timestamp if timestamp is not None else time.time() * 1000))
    string_to_sign = "%s\n%s" % (ts, secret)
    digest = hmac.new(secret.encode("utf-8"),
                      string_to_sign.encode("utf-8"),
                      hashlib.sha256).digest()
    sign = base64.b64encode(digest).decode("ascii")
    sep = "&" if "?" in webhook else "?"
    return "%s%stimestamp=%s&sign=%s" % (
        webhook, sep, ts, parse.quote(sign, safe=""))


def redact_url(url):
    """日志脱敏：access_token / sign 不打印。"""
    url = _TOKEN_RE.sub(r"\1***", str(url or ""))
    url = re.sub(r"([?&]sign=)[^&]+", r"\1***", url)
    return url


def post_json(url, payload, timeout=10):
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = request.Request(
        url, data=data, method="POST",
        headers={"Content-Type": "application/json; charset=utf-8"})
    with request.urlopen(req, timeout=timeout) as resp:
        body = resp.read().decode("utf-8", "replace")
    return json.loads(body) if body else {}


def send_once(webhook, secret, payload):
    url = sign_url(webhook, secret)
    try:
        resp = post_json(url, payload)
    except Exception as e:
        print("[通知] 发送失败: %s (%s)" % (e, redact_url(url)))
        return False
    if int(resp.get("errcode", 0) or 0) != 0:
        print("[通知] 钉钉返回错误: %s" % resp)
        return False
    return True


def main(argv=None):
    force_utf8_stdout()
    ap = argparse.ArgumentParser()
    ap.add_argument("--version", required=True)
    ap.add_argument("--version-json", default=str(ROOT / "version.json"))
    ap.add_argument("--changelog", default=str(ROOT / "README.md"))
    ap.add_argument("--webhook", default="")
    ap.add_argument("--secret", default="")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--debug", action="store_true",
                    help="调试预览：优先使用 DINGTALK_WEBHOOK（调试群），"
                         "标题加【调试】前缀，不使用正式发版机器人")
    ap.add_argument("--max-lines", type=int, default=6)
    ap.add_argument("--max-chars", type=int, default=600)
    ap.add_argument("--retries", type=int, default=1)
    ap.add_argument("--retry-wait", type=float, default=10)
    args = ap.parse_args(argv)

    info = load_version_info(args.version_json)
    # 钉钉只发简洁摘要：优先 notify_notes；没有则用 release_notes
    notes = (info.get("notify_notes") or info.get("release_notes")
             or changelog_section(args.changelog, args.version))
    notes = brief_notes(notes, args.max_lines, args.max_chars)
    download_url = info.get("download_url") or ""
    if info.get("version") and str(info.get("version")) != str(args.version):
        print("[通知] version.json 版本 %s 与发布版本 %s 不一致，用 README 内容"
              % (info.get("version"), args.version))
        notes = brief_notes(changelog_section(args.changelog, args.version),
                            args.max_lines, args.max_chars)

    title_prefix = "【调试】" if args.debug else ""
    text = build_markdown(args.version, notes, download_url,
                          title_prefix=title_prefix)
    payload = {"msgtype": "markdown",
               "markdown": {
                   "title": "%s%s v%s 发布" % (title_prefix, TOOL_NAME,
                                              args.version),
                   "text": text}}
    if args.dry_run:
        print(json.dumps(payload, ensure_ascii=False, indent=1))
        return 0

    webhook, secret = args.webhook, args.secret
    if args.debug:
        # 调试只走调试群（AutoTest 同款 DINGTALK_WEBHOOK），绝不用正式机器人
        webhook = webhook or os.environ.get("DINGTALK_WEBHOOK", "")
        secret = secret or os.environ.get("DINGTALK_SECRET", "")
        missing_hint = "DINGTALK_WEBHOOK / DINGTALK_SECRET（调试群）"
    else:
        # 正式发版只走正式机器人，不回退到同步通知群
        webhook = webhook or os.environ.get("DINGTALK_WEBHOOK_RELEASE", "")
        secret = secret or os.environ.get("DINGTALK_SECRET_RELEASE", "")
        missing_hint = ("DINGTALK_WEBHOOK_RELEASE / DINGTALK_SECRET_RELEASE"
                        "（正式发版群）")
    if not webhook:
        print("[通知] 未配置%s，跳过" % missing_hint)
        return 0

    retries = max(1, int(args.retries))
    for attempt in range(1, retries + 1):
        if send_once(webhook, secret, payload):
            print("[通知] 已发送: %s v%s" % (TOOL_NAME, args.version))
            return 0
        if attempt < retries:
            print("[通知] 第 %d 次发送失败，%.0f 秒后重试" %
                  (attempt, args.retry_wait))
            time.sleep(max(0, args.retry_wait))
    print("[通知] 发送失败（已重试 %d 次）" % retries)
    return 1


if __name__ == "__main__":
    sys.exit(main())
