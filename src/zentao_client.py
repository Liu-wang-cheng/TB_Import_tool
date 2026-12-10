"""禅道 API 客户端"""

import json
import logging
import re
import threading
import time
from typing import List, Optional, Tuple

import requests

from src.models import AttachmentFile, ZentaoBug

logger = logging.getLogger(__name__)


class ZentaoAPIError(Exception):
    def __init__(self, status_code: int, message: str, path: str):
        self.status_code = status_code
        self.message = message
        self.path = path
        super().__init__(f"禅道API错误 [{status_code}] {path}: {message}")


class ZentaoClient:
    def __init__(self, base_url: str, account: str, password: str,
                 api_delay: float = 0.5):
        self.base_url = base_url.rstrip("/")
        self.account = account
        self.password = password
        self.api_delay = api_delay
        self._token: Optional[str] = None
        self._session_id: Optional[str] = None
        self._session_logged_in = False
        self._clean_url = None  # None=未检测, True=伪静态, False=index.php模式
        # 下载路径偏好记忆：None=未探测（先试伪静态 clean URL）。
        # 自建实例若不支持伪静态路由，首次探测失败并回退成功后续记
        # "dynamic"，后续文件直接走可用路径，不再逐个文件白探一次
        self._download_mode: Optional[str] = None
        # session 下载认证失败缓存：token 可用但 session 不可用的实例上，
        # 避免每个文件的每次下载尝试都重复发起必失败的 session 请求
        self._session_auth_failed = False
        self._cloud_session_auth = False  # 禅道云版：用 session 代替 token 认证
        self._branch_id = 0  # 分支ID，云版 URL 解析时设置，自建版忽略
        self._http = requests.Session()
        # 同一个 bug_id 在一次同步过程中多处需要详情（VLNS 检查、详细同步、评论），
        # 这里缓存原始 raw 数据避免重复 GET /api.php/v1/bugs/{id}。
        self._bug_raw_cache: dict = {}
        self._bug_raw_cache_lock = threading.Lock()
        # 模块列表按产品ID缓存，避免 resolve_module_ids_by_name / resolve_module_name
        # 在同一会话内重复 GET /api.php/v1/products/{id}/modules
        self._product_modules_cache: dict = {}
        self._product_modules_cache_lock = threading.Lock()
        # 已确认只能用执行接口的项目/执行ID：后续分页/同步直接走
        # /executions/{id}/bugs，避免每页都先请求 /projects 再 400 回退
        self._execution_endpoint_ids = set()
        # 云端浏览页数据缓存（含 modules），避免 get_bug_raw 已拉过一套数据又拉一次
        self._cloud_browse_cache: dict = {}
        self._cloud_browse_cache_lock = threading.Lock()
        # 云版用户名映射：中文名 → 英文账号（从 browse JSON users 字段构建）
        self._cloud_user_name_to_account: dict = {}
        self._cloud_user_cache_lock = threading.Lock()
        # _normalize_users 结果缓存（按原始 users 数据 id 索引），
        # 避免 _get_bug_raw 每个 bug 重复 normalize 同一份 users 数据
        self._normalized_users_cache: dict = {}
        self._normalized_users_cache_lock = threading.Lock()
        # 文件 ID → 真实文件名缓存（探测 file-download 响应头，供备注占位符使用）
        self._file_name_cache: dict = {}
        self._file_name_cache_lock = threading.Lock()

    def invalidate_cloud_browse_cache(self):
        """清空所有禅道客户端缓存，确保下次拉取拿到最新数据。

        用于 GUI 列出/同步等用户主动操作前。覆盖：
        - _cloud_browse_cache: 浏览页 JSON（含 bugs/users/modules）
        - _cloud_user_name_to_account: 用户映射
        - _bug_raw_cache: 单 bug 详情
        - _product_modules_cache: 模块列表
        - _severity_labels_cache: 严重程度翻译（class-level）
        """
        with self._cloud_browse_cache_lock:
            if self._cloud_browse_cache:
                logger.debug("清空云版浏览页缓存 (%d entries)",
                             len(self._cloud_browse_cache))
                self._cloud_browse_cache.clear()
        with self._cloud_user_cache_lock:
            self._cloud_user_name_to_account.clear()
        with self._bug_raw_cache_lock:
            if self._bug_raw_cache:
                logger.debug("清空 bug 详情缓存 (%d entries)",
                             len(self._bug_raw_cache))
                self._bug_raw_cache.clear()
        with self._product_modules_cache_lock:
            if self._product_modules_cache:
                logger.debug("清空产品模块缓存 (%d entries)",
                             len(self._product_modules_cache))
                self._product_modules_cache.clear()
        # _normalize_users 结果缓存
        with self._normalized_users_cache_lock:
            self._normalized_users_cache.clear()
        # 文件真实名探测缓存
        with self._file_name_cache_lock:
            self._file_name_cache.clear()
        # class-level 严重程度翻译缓存：只清当前实例 key，不影响其他 client
        cache_key = (self.base_url, self.account)
        ZentaoClient._severity_labels_cache.pop(cache_key, None)

    # ── 认证 ──────────────────────────────────────────

    def close(self):
        if self._http:
            self._http.close()

    def set_branch_id(self, branch_id: int):
        """设置分支ID（云版 URL 解析时使用）"""
        self._branch_id = branch_id

    def _probe_clean_url(self) -> bool:
        """探测禅道实例是否启用 clean URL（伪静态）

        动态路径 /index.php?m=api&f=getsessionid 未登录时也可能返回 200，
        但内容是"重定向到登录页"的 HTML 而非 JSON。仅凭 status_code 会
        误判为动态模式，导致 _ensure_session 拿到 HTML 报"非JSON"。
        因此动态路径返回 200 时需校验响应体是否为有效 JSON。
        """
        if self._clean_url is not None:
            return self._clean_url
        try:
            resp = self._http.get(
                f"{self.base_url}/index.php?m=api&f=getsessionid",
                timeout=5)
            if resp.status_code != 200:
                self._clean_url = True
            else:
                try:
                    resp.json()
                    self._clean_url = False
                except Exception:
                    # 动态路径返回非JSON（如登录重定向HTML）→ 用 clean URL
                    self._clean_url = True
        except Exception:
            self._clean_url = False
        logger.debug("禅道 URL 模式: %s",
                     "伪静态(clean)" if self._clean_url else "index.php(动态)")
        return self._clean_url

    def _build_url(self, clean: str, dynamic: str) -> str:
        """根据 URL 模式构建正确的请求路径"""
        if self._cloud_session_auth:
            return clean
        if self._probe_clean_url():
            return clean
        return dynamic

    def authenticate(self):
        """认证并获取 token（公共接口）

        云版不支持 Token 认证时自动切换到 Session 认证并验证登录结果。
        """
        self._ensure_token()
        # 探测 URL 模式（clean/dynamic），后续文件下载需要
        if not self._cloud_session_auth:
            self._probe_clean_url()
        # 云版在 _ensure_token 中已标记 _cloud_session_auth，
        # 此处需额外调用 _ensure_session 验证账号密码是否正确，
        # 避免 credential 错误时静默返回"认证成功"
        if self._cloud_session_auth:
            self._ensure_session()

    def _ensure_token(self):
        if self._token:
            return
        url = f"{self.base_url}/api.php/v1/tokens"
        try:
            resp = self._http.post(url, json={
                "account": self.account,
                "password": self.password,
            }, timeout=30)
        except requests.exceptions.Timeout:
            raise ZentaoAPIError(
                0, "连接禅道服务器超时：请检查服务器地址/网络，"
                   "如需 VPN 请确认已连接", "/tokens")
        except requests.exceptions.RequestException as e:
            raise ZentaoAPIError(
                0, f"无法连接禅道服务器（{type(e).__name__}）："
                   f"请检查服务器地址/网络，如需 VPN 请确认已连接", "/tokens")
        if resp.status_code not in (200, 201):
            if resp.status_code in (400, 401, 403):
                detail = ""
                try:
                    body = resp.json()
                    if isinstance(body, dict):
                        detail = str(body.get("error")
                                     or body.get("message") or "")
                except ValueError:
                    pass
                msg = "禅道认证失败：账号或密码错误（或账号无 API 权限）"
                if detail:
                    msg += f"（服务器提示：{detail[:120]}）"
                raise ZentaoAPIError(resp.status_code, msg, "/tokens")
            if resp.status_code == 404:
                raise ZentaoAPIError(
                    404, "禅道 API 入口不存在：请检查服务器地址是否缺少 "
                         "/zentao 路径（如 https://host/zentao）", "/tokens")
            raise ZentaoAPIError(
                resp.status_code,
                f"禅道认证失败（HTTP {resp.status_code}）：{resp.text[:200]}",
                "/tokens")
        try:
            data = resp.json()
        except ValueError:
            raise ZentaoAPIError(
                resp.status_code,
                "禅道返回的不是 JSON：服务器地址可能不正确"
                "（指向了网页而非 API）", "/tokens")

        # 检测各种认证失败的响应格式
        if isinstance(data, dict):
            status = data.get("status", "")
            result = data.get("result", "")
            if status and str(status).lower() in ("fail", "failed"):
                reason = data.get("message", data.get("reason", str(data)))
                raise ZentaoAPIError(resp.status_code, f"认证失败: {reason}", "/tokens")
            if result and str(result).lower() in ("fail", "failed"):
                reason = data.get("message", data.get("reason", str(data)))
                raise ZentaoAPIError(resp.status_code, f"认证失败: {reason}", "/tokens")

        self._token = data.get("token")
        if not self._token:
            # 禅道云版返回 {"errcode":401,"errmsg":"缺少code参数"}，不支持 token 认证
            if isinstance(data, dict) and "errcode" in data:
                logger.info("检测到禅道云版，将使用 Session 认证代替 Token")
                self._cloud_session_auth = True
                return
            raise ZentaoAPIError(resp.status_code, "未获取到token", "/tokens")

        # 验证 token 是否有效（部分禅道版本对错误凭证也返回 token）
        try:
            verify_url = f"{self.base_url}/api.php/v1/user"
            verify_resp = self._http.get(verify_url, headers={"Token": self._token},
                                         timeout=10)
            if verify_resp.status_code == 403:
                self._token = None
                raise ZentaoAPIError(403, "认证失败：账号或密码错误", "/user")
            if verify_resp.status_code >= 400:
                self._token = None
                raise ZentaoAPIError(verify_resp.status_code,
                                    f"认证失败: {verify_resp.text[:200]}", "/user")
        except ZentaoAPIError:
            raise
        except Exception:
            logger.debug("token验证请求异常（忽略，后续请求会重试）", exc_info=True)
        logger.info("禅道 REST API 认证成功")

    def _ensure_session(self):
        if self._session_logged_in:
            return
        # 获取 session ID（兼容伪静态和动态URL）
        session_path = self._build_url(
            "/api-getsessionid.json",
            "/index.php?m=api&f=getsessionid")
        url = f"{self.base_url}{session_path}"
        try:
            resp = self._http.get(url, timeout=30)
        except requests.exceptions.Timeout:
            raise ZentaoAPIError(
                0, "连接禅道服务器超时：请检查服务器地址/网络，"
                   "如需 VPN 请确认已连接", session_path)
        except requests.exceptions.RequestException as e:
            raise ZentaoAPIError(
                0, f"无法连接禅道服务器（{type(e).__name__}）："
                   f"请检查服务器地址/网络，如需 VPN 请确认已连接",
                session_path)
        if resp.status_code != 200:
            if resp.status_code == 404:
                raise ZentaoAPIError(
                    404, "禅道 Session 入口不存在：请检查服务器地址是否缺少 "
                         "/zentao 路径", session_path)
            raise ZentaoAPIError(
                resp.status_code,
                f"获取 session 失败（HTTP {resp.status_code}）", session_path)
        try:
            data = resp.json()
        except Exception:
            raise ZentaoAPIError(
                resp.status_code,
                "禅道返回的不是 JSON：服务器地址可能不正确", session_path)
        # data["data"] 可能是 JSON 字符串或 dict
        inner = data.get("data", {})
        if isinstance(inner, str):
            import json as _json
            inner = _json.loads(inner)
        self._session_id = (
            inner.get("sessionID")
            or data.get("sessionID")
            or data.get("sessionid")
        )
        if not self._session_id:
            raise ZentaoAPIError(resp.status_code, f"未解析到sessionID: {resp.text[:200]}", "/api-getsessionid")

        # 用 session 登录（POST 避免密码暴露在 URL 参数中）
        login_path = self._build_url(
            "/user-login.json",
            "/index.php?m=user&f=login")
        url = f"{self.base_url}{login_path}"
        try:
            resp = self._http.post(url, data={
                "account": self.account,
                "password": self.password,
                "zentaosid": self._session_id,
            }, headers={"Content-Type": "application/x-www-form-urlencoded"},
                timeout=30)
        except requests.exceptions.RequestException as e:
            raise ZentaoAPIError(
                0, f"禅道登录请求失败（{type(e).__name__}）："
                   f"请检查网络/服务器地址", "/user-login")
        if resp.status_code != 200:
            if resp.status_code in (400, 401, 403):
                raise ZentaoAPIError(
                    resp.status_code,
                    "禅道登录失败：账号或密码错误", "/user-login")
            raise ZentaoAPIError(
                resp.status_code,
                f"禅道登录失败（HTTP {resp.status_code}）", "/user-login")

        # 云版登录失败时可能仍返回 HTTP 200，需检查响应体
        try:
            login_data = resp.json()
        except ValueError:
            raise ZentaoAPIError(
                resp.status_code,
                "禅道登录返回的不是 JSON：服务器地址可能不正确",
                "/user-login")
        if isinstance(login_data, dict):
            fail_reason = (
                login_data.get("message")
                or login_data.get("reason")
                or login_data.get("errmsg")
                or login_data.get("error")
                or ""
            )
            # 检查 result 字段
            result = login_data.get("result")
            if result is not None and str(result).lower() in ("fail", "failed"):
                raise ZentaoAPIError(resp.status_code,
                                    f"登录失败: {fail_reason or str(login_data)}", "/user-login")
            # 检查 status 字段
            status = login_data.get("status")
            if status is not None and str(status).lower() in ("fail", "failed"):
                raise ZentaoAPIError(resp.status_code,
                                    f"登录失败: {fail_reason or str(login_data)}", "/user-login")
            # 云版 errcode（如 {"errcode":401,"errmsg":"密码错误"}）
            if "errcode" in login_data and login_data["errcode"] != 0:
                raise ZentaoAPIError(resp.status_code,
                                    f"登录失败: [{login_data['errcode']}] {fail_reason or str(login_data)}",
                                    "/user-login")
            # result 为 null 但有错误消息（如 {"result":null,"message":"密码错误"}）
            if result is None and fail_reason:
                raise ZentaoAPIError(resp.status_code,
                                    f"登录失败: {fail_reason}", "/user-login")
        self._session_logged_in = True
        logger.info("禅道 Session 认证成功（用于文件下载）")

    # ── 云版 JSON 端点 ─────────────────────────────────

    def _cloud_json_get(self, path: str, params: dict = None) -> dict:
        """调用禅道云版 Web JSON 端点，返回内层 data dict。

        健壮性：服务器有时会在响应体中拼接多个 JSON（中间夹杂 user-deny 重定向），
        此时用 brace-count 截取第一个完整 JSON 对象解析，避免 _cloud_browse_cache
        被空 dict 污染后导致后续 fetch_bugs 拿到 0 条。
        """
        self._ensure_session()
        url = f"{self.base_url}/{path}"
        resp = self._http.get(url, params=params, timeout=30)
        if resp.status_code >= 400:
            raise ZentaoAPIError(resp.status_code, resp.text[:500], f"/{path}")
        if not resp.text:
            logger.error(
                "云版响应为空: %s params=%s status=%s（请检查登录状态/服务器地址）",
                path, params, resp.status_code)
            return {}
        time.sleep(self.api_delay)
        # 截取第一个完整 JSON 对象（应对响应体拼接多个 JSON 的情况）
        text = resp.text.strip()
        if text.startswith("{") and "}{" in text:
            # 用 brace 计数找第一个完整 JSON 对象的结束位置
            depth = 0
            for i, c in enumerate(text):
                if c == "{":
                    depth += 1
                elif c == "}":
                    depth -= 1
                    if depth == 0:
                        text = text[:i + 1]
                        break
        try:
            data = json.loads(text)
        except (ValueError, json.JSONDecodeError) as e:
            logger.error(
                "云版JSON解析失败: %s, body前200字: %s"
                "（请检查登录状态/服务器地址）",
                e, resp.text[:200])
            return {}
        inner = data.get("data", {})
        if isinstance(inner, str):
            inner = json.loads(inner)
        return inner

    def _cloud_json_post(self, path: str, data: dict = None) -> dict:
        """调用禅道云版 Web JSON 端点（POST），返回内层 data dict"""
        self._ensure_session()
        url = f"{self.base_url}/{path}"
        resp = self._http.post(url, data=data, timeout=30)
        if resp.status_code >= 400:
            raise ZentaoAPIError(resp.status_code, resp.text[:500], f"/{path}")
        time.sleep(self.api_delay)
        text = resp.text.strip()
        if text.startswith("{") and "}{" in text:
            depth = 0
            for i, c in enumerate(text):
                if c == "{":
                    depth += 1
                elif c == "}":
                    depth -= 1
                    if depth == 0:
                        text = text[:i + 1]
                        break
        try:
            inner = json.loads(text)
        except (ValueError, json.JSONDecodeError) as e:
            logger.error(
                "云版POST响应无法解析: %s path=/%s body前200字: %s"
                "（该操作可能未生效，请检查登录状态）",
                e, path, resp.text[:200])
            return {}
        result = inner.get("data", inner)
        if isinstance(result, str):
            result = json.loads(result)
        return result

    def _cloud_get_browse(self, product_id: int, params: dict = None) -> dict:
        """获取云版 Bug 浏览页 JSON 数据（含 bugs、modules、users 等），结果缓存

        缓存键包含 pageID/recPerPage，避免分页请求命中第 1 页缓存导致重复数据。
        users 和 modules 在各页之间共享，每次拉取时合并更新。
        """
        _params = params or {}
        page = _params.get("pageID", 1)
        per_page = _params.get("recPerPage", 50)
        cache_key = f"{product_id}_{self._branch_id}_{page}_{per_page}"
        with self._cloud_browse_cache_lock:
            if cache_key in self._cloud_browse_cache:
                return self._cloud_browse_cache[cache_key]
        data = self._cloud_json_get(f"bug-browse-{product_id}-{self._branch_id}.json", params=params)
        with self._cloud_browse_cache_lock:
            self._cloud_browse_cache[cache_key] = data
        # 同时更新用户名映射缓存和模块名映射
        self._update_user_mapping(data)
        ZentaoClient._register_cloud_modules(
            ZentaoClient._normalize_modules(data.get("modules")))
        return data

    def _normalize_users_cached(self, users_raw) -> dict:
        """带 id 缓存的 _normalize_users，避免同一份 users 反复重建。

        缓存按 id(users_raw) 索引；invalidate_cloud_browse_cache 会清空。
        """
        if not users_raw:
            return {}
        key = id(users_raw)
        with self._normalized_users_cache_lock:
            cached = self._normalized_users_cache.get(key)
            if cached is not None:
                return cached
        result = ZentaoClient._normalize_id_value_map(
            users_raw,
            id_keys=("account", "id", "username"),
            value_keys=("realname", "name", "displayName"),
            allow_empty_value=False,
        )
        with self._normalized_users_cache_lock:
            self._normalized_users_cache[key] = result
        return result

    @staticmethod
    def _normalize_users(users) -> dict:
        """统一 users 字段为 {account: realname} dict（无缓存版）。

        云版禅道不同版本/端点格式漂移：
          - 老版/自建版: {"u1": "张三", "u2": "李四"}
          - 新云版: [{"account": "u1", "realname": "张三"}, ...]
                   [{"id": "u1", "realname": "张三"}, ...]
                   [{"account": "u1", "name": "张三"}, ...]
        """
        return ZentaoClient._normalize_id_value_map(
            users,
            id_keys=("account", "id", "username"),
            value_keys=("realname", "name", "displayName"),
            allow_empty_value=False,
        )

    @staticmethod
    def _normalize_modules(modules) -> dict:
        """统一 modules 字段为 {id: name} dict。

        云版禅道格式漂移：
          - 老版/自建版: {"0": "", "123": "模块A", "456": "模块B"}
          - 新云版: [{"id": "123", "name": "模块A", "short": "..."}, ...]
                   [{"id": "123", "short": "模块A"}, ...]
        """
        return ZentaoClient._normalize_id_value_map(
            modules,
            id_keys=("id", "module"),
            value_keys=("name", "short", "title"),
            allow_empty_value=False,
        )

    @staticmethod
    def _normalize_id_value_map(data, id_keys: tuple, value_keys: tuple,
                                 allow_empty_value: bool = False) -> dict:
        """统一处理禅道云版 list/dict/嵌套 dict 三种格式 → 扁平 {id: value} dict。

        - dict: {k: v} 或 {k: {value_key: x, ...}}
        - list: [{id_key: k, value_key: v, ...}, ...]
        - id_keys / value_keys: 字段候选名，按顺序取首个非空
        - allow_empty_value: 是否允许 value 为空字符串
        """
        if not data:
            return {}
        result = {}
        if isinstance(data, dict):
            for k, v in data.items():
                if isinstance(v, dict):
                    val = next((v.get(k2) for k2 in value_keys if v.get(k2)), None)
                else:
                    val = v
                if k and (val if not allow_empty_value else True):
                    result[str(k)] = str(val) if val else ""
        elif isinstance(data, list):
            for entry in data:
                if not isinstance(entry, dict):
                    continue
                id_val = next((entry.get(k2) for k2 in id_keys if entry.get(k2)), None)
                val = next((entry.get(k2) for k2 in value_keys if entry.get(k2)), None)
                if id_val and (val if not allow_empty_value else True):
                    result[str(id_val)] = str(val) if val else ""
        return result

    def _update_user_mapping(self, browse_data: dict):
        """从云版浏览数据中提取用户名→中文名双向映射"""
        users = self._normalize_users(browse_data.get("users"))
        if not users:
            return
        with self._cloud_user_cache_lock:
            for account, realname in users.items():
                if account and realname and realname != account:
                    self._cloud_user_name_to_account[realname] = account

    @staticmethod
    def _strip_dept_prefix(name: str) -> str:
        """剥离部门前缀（仅白名单前缀），"IOT-陈斌" → "陈斌"。

        非白名单前缀（如账号名 "乐动开发-343"）保持完整，避免误拆。
        """
        from src.utils import extract_department_prefix
        if not name or not isinstance(name, str):
            return ""
        if extract_department_prefix(name):
            return name.split("-", 1)[1].strip()
        return name.strip()

    def _resolve_assigned_to_cloud(self, assigned_to: list) -> set:
        """云版指派人筛选集合。

        设计原则：
        - utils.resolve_assigned_to 已做配置侧前缀剥离 + 同名跨部门歧义保护
        - bug.assignedTo 由 _parse_bug 用云版 users map 转为中文实名；
          但 users map 可能不完整（用户禁用、分页遗漏），bug.assignedTo
          仍是英文账号时，需要保留 account 兜底匹配
        - 不做跨部门反向查找（"X-{name}" 形式），避免同名跨部门串号
        """
        if not assigned_to:
            return set()
        # 非云版/未认证：直接返回原始集合
        if not self._cloud_session_auth:
            return set(assigned_to)
        if not self._cloud_user_name_to_account:
            with self._cloud_browse_cache_lock:
                for data in self._cloud_browse_cache.values():
                    if data.get("users"):
                        self._update_user_mapping(data)
                        break
        result = set()
        for raw in assigned_to:
            name = self._strip_dept_prefix(raw)
            result.add(name)
            # 单向：配置名 → 英文账号（用于 bug.assignedTo 是英文账号时的兜底匹配）
            # 不做反向（账号→所有可能 realname），避免跨部门同名串号
            account = self._cloud_user_name_to_account.get(name)
            if account:
                result.add(account)
        return result

    # ── 状态枚举 ──────────────────────────────────────

    def fetch_status_groups(self) -> dict:
        """动态获取当前禅道版本的开放/关闭状态码分组。

        返回 {"open": [<code>, ...], "closed": [<code>, ...]}。
        GUI 三个固定选项（激活/已关闭/激活+已关闭）按以下规则映射：
        - "激活" = open 组
        - "已关闭" = closed 组
        - "激活+已关闭" = open + closed

        - 自建版：从 /api.php/v1/bugStatuses 读取所有状态，按 name/code 归类
        - 云版：扫描浏览页提取实际出现的 status，按 code 关键字归类
        - 兜底：open=["active", "confirmed"]，closed=["resolved", "closed"]
        """
        if self._cloud_session_auth:
            return self._fetch_status_groups_cloud()
        return self._fetch_status_groups_self_hosted()

    def _fetch_status_groups_self_hosted(self) -> dict:
        """自建版：从 bugStatuses API 归类，API 空时扫描实际 bugs 补全"""
        fallback = {"open": ["active", "confirmed"], "closed": ["resolved", "closed"]}
        open_codes = []
        closed_codes = []
        seen_codes = set()

        # 优先用 bugStatuses API
        try:
            data = self._request("GET", "/api.php/v1/bugStatuses")
            statuses = data.get("statuses", [])
            for s in statuses:
                code = s.get("code", "")
                name = s.get("name", "")
                if not code or code in seen_codes:
                    continue
                seen_codes.add(code)
                # 归类规则：name/code 包含 "关闭/closed" → closed；"解决/resolved" → closed；
                # 其他（含未识别如 delay 延期、pending 待处理）默认归 open
                cn_lower = (name or "").lower()
                if "关闭" in name or "closed" in cn_lower or "解决" in name or "resolved" in cn_lower:
                    closed_codes.append(code)
                else:
                    open_codes.append(code)
        except Exception as e:
            logger.debug("获取 bugStatuses 失败: %s", e)

        # API 没拿到足够数据（返回空或只有少数），扫描当前产品的 bugs 补全
        # 解决：禅道实例配置了自定义状态（如 delay）但 bugStatuses API 不返回
        if not open_codes and not closed_codes:
            scanned = self._scan_actual_statuses()
            for code in scanned:
                if code in seen_codes:
                    continue
                seen_codes.add(code)
                # 已知 closed 类，其他归 open
                if code in ("resolved", "closed"):
                    closed_codes.append(code)
                else:
                    open_codes.append(code)

        if not open_codes:
            open_codes = fallback["open"]
        if not closed_codes:
            closed_codes = fallback["closed"]
        return {"open": open_codes, "closed": closed_codes}

    def _scan_actual_statuses(self) -> list:
        """扫描最近一次 fetch_bugs 缓存中的实际 status（用于 bugStatuses API 返回空时兜底）。

        依赖 self._last_bug_status_cache（由 fetch_bugs 写入）。
        """
        cache = getattr(self, "_last_bug_status_cache", None)
        if not cache:
            return []
        return sorted(cache)

    def _fetch_status_groups_cloud(self) -> dict:
        """云版：扫描浏览页，提取实际出现的 status"""
        fallback = {"open": ["active", "confirmed"], "closed": ["resolved", "closed"]}

        # 仅从已有缓存的浏览数据中提取 status，不主动请求新接口
        # （避免连接产品 0 触发权限错误、也避免不必要的网络请求）
        seen = set()
        with self._cloud_browse_cache_lock:
            for data in self._cloud_browse_cache.values():
                for b in data.get("bugs", []):
                    st = b.get("status", "")
                    if st:
                        seen.add(st)

        if not seen:
            logger.debug("云版浏览页缓存为空，使用兜底状态码分组")
            return fallback

        # 按 code 关键字归类
        open_codes = []
        closed_codes = []
        for st in sorted(seen):
            if st in ("resolved", "closed"):
                closed_codes.append(st)
            else:
                # 其他状态（含未识别如 delay）默认归 open
                open_codes.append(st)

        if not open_codes:
            open_codes = fallback["open"]
        if not closed_codes:
            closed_codes = fallback["closed"]
        return {"open": open_codes, "closed": closed_codes}

    # ── 严重程度翻译 ──────────────────────────────────────

    _severity_labels_cache: dict = {}

    def fetch_severity_labels(self, product_id: int = None) -> dict:
        """获取禅道严重程度数字→页面显示翻译的映射。

        例如: {"1": "致命", "2": "严重", "3": "一般", "4": "建议"}
        或:   {"1": "A", "2": "B", "3": "C", "4": "D"}
        或:   {"1": "1", "2": "2", "3": "3", "4": "4"} (云版无翻译)

        结果按 (base_url, account) 缓存。
        """
        cache_key = (self.base_url, self.account)
        if cache_key in ZentaoClient._severity_labels_cache:
            return ZentaoClient._severity_labels_cache[cache_key]

        labels = self._fetch_severity_labels_impl(product_id)
        ZentaoClient._severity_labels_cache[cache_key] = labels
        return labels

    def _fetch_severity_labels_impl(self, product_id: int = None) -> dict:
        """实际获取严重程度翻译"""
        # 确定 product_id
        if not product_id:
            # 从已有 bug 数据推断，或使用 1
            product_id = 1

        if self._cloud_session_auth:
            return self._fetch_severity_labels_cloud(product_id)
        return self._fetch_severity_labels_self_hosted(product_id)

    def _fetch_severity_labels_self_hosted(self, product_id: int) -> dict:
        """自建版：从 bug-create 页面 HTML 提取 severity 选项"""
        try:
            self._ensure_token()
            headers = {"Token": self._token, "X-Requested-With": "XMLHttpRequest"}

            # 尝试 clean URL 和 dynamic URL
            for path in [
                f"/bug-create-{product_id}.html",
                f"/index.php?m=bug&f=create&productID={product_id}",
            ]:
                url = f"{self.base_url}{path}"
                resp = self._http.get(url, headers=headers, timeout=15)
                title_match = re.search(
                    r'<title>(.*?)</title>', resp.text[:5000] if resp.text else '',
                    re.IGNORECASE)
                title = title_match.group(1).strip() if title_match else ''

                if '提Bug' not in title and '创建' not in title:
                    continue

                sev_match = re.search(
                    r'name=["\']severity["\'][^>]*>(.*?)</select>',
                    resp.text, re.DOTALL)
                if sev_match:
                    options = re.findall(
                        r'<option[^>]*value=["\']([^"\'>]+)["\'][^>]*>(.*?)</option>',
                        sev_match.group(1))
                    if options:
                        labels = {v: re.sub(r'<[^>]+>', '', t).strip()
                                  for v, t in options}
                        logger.info("自建版严重程度翻译: %s", labels)
                        return labels
        except Exception as e:
            logger.debug("获取自建版严重程度翻译失败: %s", e)
        return {}

    def _fetch_severity_labels_cloud(self, product_id: int) -> dict:
        """云版：从 bug-create 页面 HTML 提取 severity 选项"""
        try:
            self._ensure_session()
            headers = {"X-Requested-With": "XMLHttpRequest"}

            for path in [
                f"/bug-create-{product_id}.html",
                f"/index.php?m=bug&f=create&productID={product_id}",
            ]:
                url = f"{self.base_url}{path}"
                resp = self._http.get(url, headers=headers, timeout=15)
                title_match = re.search(
                    r'<title>(.*?)</title>', resp.text[:5000] if resp.text else '',
                    re.IGNORECASE)
                title = title_match.group(1).strip() if title_match else ''

                if '提Bug' not in title and '创建' not in title:
                    continue

                sev_match = re.search(
                    r'name=["\']severity["\'][^>]*>(.*?)</select>',
                    resp.text, re.DOTALL)
                if sev_match:
                    options = re.findall(
                        r'<option[^>]*value=["\']([^"\'>]+)["\'][^>]*>(.*?)</option>',
                        sev_match.group(1))
                    if options:
                        labels = {v: re.sub(r'<[^>]+>', '', t).strip()
                                  for v, t in options}
                        logger.info("云版严重程度翻译: %s", labels)
                        return labels
        except Exception as e:
            logger.debug("获取云版严重程度翻译失败: %s", e)
        return {}

    # ── 通用请求 ──────────────────────────────────────

    def _request(self, method: str, path: str,
                 retry_on_401: bool = True, **kwargs) -> dict:
        if self._cloud_session_auth:
            self._ensure_session()
            headers = {}
        else:
            self._ensure_token()
            headers = {"Token": self._token}
        url = f"{self.base_url}{path}"

        for attempt in range(3):
            try:
                resp = self._http.request(method, url, headers=headers,
                                          timeout=30, **kwargs)
                if resp.status_code == 401 and retry_on_401:
                    if self._cloud_session_auth:
                        self._session_logged_in = False
                        self._ensure_session()
                    else:
                        self._token = None
                        self._ensure_token()
                        headers["Token"] = self._token
                    continue
                if resp.status_code >= 400:
                    raise ZentaoAPIError(resp.status_code, resp.text[:500], path)
                time.sleep(self.api_delay)
                try:
                    return resp.json()
                except (ValueError, json.JSONDecodeError):
                    logger.warning("禅道返回非JSON响应: %s", resp.text[:200])
                    return {}
            except ZentaoAPIError:
                raise
            except requests.exceptions.RequestException as e:
                if attempt == 2:
                    raise
                wait = 2 ** attempt
                logger.warning("请求失败，%d秒后重试: %s", wait, e)
                time.sleep(wait)
        # 3 次 401 重认证后仍失败：显式报错，避免认证/权限故障被当成
        # "0 条数据"静默吞掉
        raise ZentaoAPIError(401, "重新认证后仍返回 401", path)

    # ── Bug 操作 ──────────────────────────────────────

    def fetch_bugs(self, product_id: Optional[int] = None,
                   project_id: Optional[int] = None,
                   statuses: Optional[List[str]] = None,
                   date_from: Optional[str] = None,
                   date_to: Optional[str] = None,
                   assigned_to: Optional[List[str]] = None,
                   page: int = 1, limit: int = 50,
                   server_status: str = "") -> Tuple[List[ZentaoBug], int]:
        if not product_id and not project_id:
            raise ValueError("必须指定 product_id 或 project_id")

        if self._cloud_session_auth:
            return self._fetch_bugs_cloud(product_id, project_id, statuses,
                                          date_from, date_to, assigned_to,
                                          page, limit)

        # product+project 同传时优先项目维度：项目接口的 bug 属于该项目，
        # 再客户端按产品过滤，避免产品接口静默忽略项目造成假过滤
        if project_id and product_id:
            path = f"/api.php/v1/projects/{project_id}/bugs"
        elif product_id:
            path = f"/api.php/v1/products/{product_id}/bugs"
        else:
            path = f"/api.php/v1/projects/{project_id}/bugs"

        params = {"page": page, "limit": limit}
        if server_status:
            params["status"] = server_status
        if project_id and project_id in self._execution_endpoint_ids:
            path = f"/api.php/v1/executions/{project_id}/bugs"
            if product_id:
                params["product"] = product_id
        try:
            data = self._request("GET", path, params=params)
        except ZentaoAPIError as e:
            # 部分版本把项目/执行统一到 executions 端点：项目接口 400/403/404 时
            # 回退到 /executions/{id}/bugs（可按 product 过滤），避免漏拉缺陷
            if (project_id and path.startswith("/api.php/v1/projects/")
                    and e.status_code in (400, 403, 404)):
                self._execution_endpoint_ids.add(project_id)
                exec_path = f"/api.php/v1/executions/{project_id}/bugs"
                exec_params = dict(params)
                if product_id:
                    exec_params["product"] = product_id
                logger.info(
                    "ID %s 不是项目（按执行接口拉取）: %s",
                    project_id, exec_path)
                data = self._request("GET", exec_path, params=exec_params)
            else:
                raise

        bugs_data = data.get("bugs", [])
        total = data.get("total", 0)

        bugs = []
        for b in bugs_data:
            bug = self._parse_bug(b)
            # 缓存实际看到的 status，用于 bugStatuses API 返回空时兜底
            if bug.status:
                if not hasattr(self, "_last_bug_status_cache"):
                    self._last_bug_status_cache = set()
                self._last_bug_status_cache.add(bug.status)
            # 项目路径下按产品过滤（product+project 组合）
            if product_id and project_id \
                    and str(bug.product) not in (str(product_id), ""):
                continue
            if not self._passes_filters(bug, statuses, date_from, date_to, assigned_to):
                continue
            bugs.append(bug)

        return bugs, total

    def _fetch_bugs_cloud(self, product_id, project_id, statuses,
                          date_from, date_to, assigned_to, page, limit):
        """云版：通过 Web JSON 端点拉取 Bug 列表"""
        if not product_id:
            raise ValueError("云版必须指定 product_id，不支持按项目ID查询")
        data = self._cloud_get_browse(
            product_id,
            params={"recPerPage": limit, "pageID": page})
        bugs_data = data.get("bugs", [])
        pager = data.get("pager", {})
        total = pager.get("recTotal", len(bugs_data))

        # 浏览页数据已加载（含 users），现在可以解析中文名→英文账号
        if assigned_to and self._cloud_session_auth:
            resolved = self._resolve_assigned_to_cloud(assigned_to)
        else:
            resolved = set(assigned_to) if assigned_to else set()

        # 云版浏览页的 users：英文账号 → 中文实名（自动兼容 list/dict 格式）
        users_map = self._normalize_users_cached(data.get("users"))

        bugs = []
        for b in bugs_data:
            bug = self._parse_bug(b)
            # 用 users 映射将 assignedTo/openedBy 从英文账号替换为中文实名，
            # 确保后续 sync_engine._map_assignee 能匹配 TB 成员
            if users_map:
                if bug.assignedToAccount and bug.assignedToAccount in users_map:
                    bug.assignedTo = users_map[bug.assignedToAccount]
                if bug.openedBy and bug.openedBy in users_map:
                    bug.openedBy = users_map[bug.openedBy]
            if not self._passes_filters_with_assignees(
                    bug, statuses, date_from, date_to, resolved):
                continue
            bugs.append(bug)

        return bugs, total

    def _passes_filters(self, bug, statuses, date_from, date_to, assigned_to):
        """客户端筛选，自建版和云版共享"""
        if self._cloud_session_auth:
            return self._passes_filters_with_assignees(
                bug, statuses, date_from, date_to,
                set(assigned_to) if assigned_to else set())
        return self._passes_filters_with_assignees(
            bug, statuses, date_from, date_to, None,
            raw_assigned_to=assigned_to)

    def _passes_filters_with_assignees(self, bug, statuses, date_from, date_to,
                                        resolved_assignees, raw_assigned_to=None):
        """客户端筛选，自建版和云版共享"""
        if raw_assigned_to is not None and not self._cloud_session_auth:
            # 自建版路径：现在才把 assigned_to 转 resolved
            resolved_assignees = set()
            if raw_assigned_to:
                if isinstance(raw_assigned_to, str):
                    raw_assigned_to = [raw_assigned_to]
                for a in raw_assigned_to:
                    resolved_assignees.add(
                        self.account if str(a).lower() == "me" else a)

        if statuses and bug.status not in statuses:
            return False
        if date_from or date_to:
            if not bug.openedDate or len(bug.openedDate) < 10:
                return False
            bug_date = bug.openedDate[:10]
            if date_from and str(date_from) > bug_date:
                return False
            if date_to and str(date_to) < bug_date:
                return False
        if resolved_assignees:
            # 部门前缀已剥离，统一按纯名字比对
            bug_clean = self._strip_dept_prefix(bug.assignedTo or "")
            if (bug_clean in resolved_assignees
                    or bug.assignedToAccount in resolved_assignees):
                pass
            else:
                # 执行接口 /executions/{id}/bugs 的列表只返回英文账号
                # （如 lishenping），产品接口返回中文实名。配置筛选是中文名时，
                # 用拼音把账号与配置名对上，否则执行缺陷会被全部误过滤。
                account = re.sub(
                    r'[^a-z0-9]', '',
                    str(bug.assignedToAccount or bug.assignedTo or "").lower())
                matched = ""
                if account:
                    for name in resolved_assignees:
                        if account in self._pinyin_variants(str(name)):
                            matched = str(name)
                            break
                if matched:
                    logger.debug("指派人拼音匹配: %s → %s", account, matched)
                else:
                    return False
        return True

    def _pinyin_variants(self, name: str) -> set:
        """中文名 → 拼音轮转集合（用于执行接口英文账号的指派人匹配）。

        例如 李深平 → lishenping / shenpingli / pinglishen。
        pypinyin 未安装或非中文名时返回空集合（保持原有精确匹配行为）。
        """
        text = (name or "").strip()
        if not text or not any('一' <= c <= '鿿' for c in text):
            return set()
        cache = getattr(self, "_pinyin_variant_cache", None)
        if cache is None:
            cache = {}
            self._pinyin_variant_cache = cache
        if text in cache:
            return cache[text]
        try:
            import pypinyin
        except ImportError:
            cache[text] = set()
            return cache[text]
        syllables = [s.lower() for s in pypinyin.lazy_pinyin(text)]
        n = len(syllables)
        variants = {''.join(syllables[i:] + syllables[:i])
                    for i in range(n)} if n else set()
        cache[text] = variants
        return variants

    def _get_bug_raw(self, bug_id: int, retry_on_401: bool = True) -> Optional[dict]:
        """获取 Bug 的原始 JSON 数据并缓存，避免一次同步内重复 GET。"""
        with self._bug_raw_cache_lock:
            cached = self._bug_raw_cache.get(bug_id)
            if cached is not None:
                return cached

        if self._cloud_session_auth:
            data = self._cloud_json_get(f"bug-view-{bug_id}.json")
            bug_data = data.get("bug", data)
            # 云版 actions 是 dict，转为 list 以兼容自建版格式
            actions = data.get("actions", {})
            if isinstance(actions, dict):
                bug_data["actions"] = list(actions.values())
            elif isinstance(actions, list):
                bug_data["actions"] = actions
            # 注入 users map（自动兼容 list/dict 格式），转为中文实名
            users_map = self._normalize_users_cached(data.get("users"))
            # 将 assignedTo 从英文账号转为 {account, realname} 格式，
            # 确保 _parse_bug 输出的 assignedTo 为中文实名
            if users_map:
                raw_assigned = bug_data.get("assignedTo", "")
                if isinstance(raw_assigned, str) and raw_assigned in users_map:
                    bug_data["assignedTo"] = {
                        "account": raw_assigned,
                        "realname": users_map[raw_assigned],
                    }
                raw_opened = bug_data.get("openedBy", "")
                if isinstance(raw_opened, str) and raw_opened in users_map:
                    bug_data["openedBy"] = {
                        "account": raw_opened,
                        "realname": users_map[raw_opened],
                    }
            with self._bug_raw_cache_lock:
                self._bug_raw_cache[bug_id] = bug_data
            return bug_data

        path = f"/api.php/v1/bugs/{bug_id}"
        data = self._request("GET", path, retry_on_401=retry_on_401)
        bug_data = data.get("bug", data)
        with self._bug_raw_cache_lock:
            self._bug_raw_cache[bug_id] = bug_data
        return bug_data

    def fetch_bug_detail(self, bug_id: int,
                         include_media: bool = True) -> ZentaoBug:
        # include_media 仅为兼容统一接口，禅道详情 API 不返回/下载媒体
        bug_data = self._get_bug_raw(bug_id)
        return self._parse_bug(bug_data or {})

    def check_bug_has_vlns(self, bug_id: int) -> bool:
        """检查 Bug 的备注/历史记录中是否包含 VLNS 或 CPAX 文本"""
        return len(self.extract_vlns_numbers(bug_id)) > 0

    def extract_vlns_numbers(self, bug_id: int) -> List[str]:
        """从 Bug 当前标题和评论中提取 VLNS/CPAX 编号列表（去重）。

        不扫描 actions.history 的 old/new：复制缺陷后修改标题时，编辑历史
        会残留已从标题删除的旧 VLNS 标记，导致新缺陷被误判为已导入。
        """
        try:
            bug_data = self._get_bug_raw(bug_id, retry_on_401=False)
            if not bug_data:
                return []
            matches = re.findall(
                r'(?:VLNS|CPAX)-(\d+)', str(bug_data.get("title") or ""))
            actions = bug_data.get("actions", [])
            if isinstance(actions, list):
                for act in actions:
                    if not isinstance(act, dict):
                        continue
                    comment = act.get("comment") or ""
                    matches += re.findall(r'(?:VLNS|CPAX)-(\d+)', str(comment))
            return list(dict.fromkeys(matches))  # 去重保序
        except Exception as e:
            logger.warning(
                "提取 Bug#%d 的 VLNS/CPAX 编号失败，可能导致重复创建/去重误判：%s",
                bug_id, e)
        return []

    def fetch_bug_comments(self, bug_id: int) -> List[dict]:
        """获取 Bug 的备注/评论列表

        禅道 actions 中 action 为 "commented" 的记录即为评论/备注。
        返回列表，每项包含 actor, date, comment 等字段。
        """
        try:
            bug_data = self._get_bug_raw(bug_id, retry_on_401=False)
            if not bug_data:
                return []
            actions = bug_data.get("actions", [])
            if not isinstance(actions, list):
                return []
            comments = []
            for act in actions:
                if not isinstance(act, dict):
                    continue
                action_type = act.get("action", "")
                comment_text = act.get("comment", "") or ""
                # 禅道中 "commented" 是纯评论，其他 action 也可能附带 comment
                if action_type == "commented" or comment_text.strip():
                    comments.append({
                        "actor": act.get("actor", ""),
                        "date": act.get("date", ""),
                        "action": action_type,
                        "comment": comment_text.strip(),
                    })
            return comments
        except Exception as e:
            logger.warning("获取 Bug#%d 评论失败: %s", bug_id, e)
            return []

    def update_bug_title(self, bug_id: int, new_title: str):
        """更新 Bug 标题（云版用全量表单，自建版用 REST API）"""
        if self._cloud_session_auth:
            try:
                raw = self._get_bug_raw(bug_id, retry_on_401=False)
                if not raw:
                    raise ZentaoAPIError(0, "获取Bug原始数据失败", f"bug-{bug_id}")
                # 原样保存所有字段，只改 title
                data = {"title": new_title}
                for key in ("type", "product", "severity", "pri",
                            "openedBuild", "assignedTo", "module",
                            "steps", "status", "branch"):
                    val = raw.get(key)
                    if val is None:
                        continue
                    # assignedTo 可能是 dict {"account":"x","realname":"x"}
                    if key == "assignedTo" and isinstance(val, dict):
                        val = val.get("account", "")
                        if not val:
                            continue
                    # 空字符串跳过（云端会当"清除"重置字段）
                    if val == "":
                        continue
                    data[key] = val
                # openedBuild 去掉尾部逗号: "trunk," → "trunk"
                if isinstance(data.get("openedBuild"), str):
                    data["openedBuild"] = data["openedBuild"].rstrip(",")
                result = self._cloud_json_post(f"bug-edit-{bug_id}.json", data=data)
                if isinstance(result, dict) and result.get("result") == "fail":
                    msg = result.get("message", "")
                    logger.warning("云版 Bug#%d 标题更新被拒绝: %s", bug_id, msg)
                    return
                logger.info("云版 Bug#%d 标题已更新: %s", bug_id, new_title)
            except Exception as e:
                logger.warning("云版标题更新失败(Bug#%d): %s", bug_id, e)
            return
        path = f"/api.php/v1/bugs/{bug_id}"
        self._request("PUT", path, json={"title": new_title})
        logger.info("禅道 Bug#%d 标题已更新: %s", bug_id, new_title)

    def fetch_product_modules(self, product_id: int) -> List[dict]:
        """获取产品的完整模块列表（含子模块；按产品ID缓存）。

        部分禅道版本只返回根模块，不返回子模块。本函数策略:
          1) 顺序尝试多种端点拿到初始模块列表
          2) 探测一次：用首个根模块ID再请求 API
             - 若返回与原始相同的根集合 → API 不支持模块ID查询，跳过 BFS
             - 否则 → BFS 递归拉取所有子模块
        """
        with self._product_modules_cache_lock:
            cached = self._product_modules_cache.get(product_id)
            if cached is not None:
                return cached

        modules = self._fetch_modules_endpoint(product_id, "bug")
        if not modules:
            logger.warning("产品 %s 模块列表为空", product_id)
            with self._product_modules_cache_lock:
                self._product_modules_cache[product_id] = []
            return []

        initial_ids = {str(m.get("id")) for m in modules if m.get("id")}
        seen_ids = set(initial_ids)
        expanded = list(modules)

        # 云版：扁平模块结构（无 parent），不需要 BFS 探测子模块
        if self._cloud_session_auth:
            logger.debug("云版模块为扁平结构，跳过BFS探测")
            with self._product_modules_cache_lock:
                self._product_modules_cache[product_id] = expanded
            return expanded

        # 探测：API 是否支持按 module_id 查询子树（避免无谓的 N 次 BFS）
        probe_mid = next(iter(initial_ids), None)
        if probe_mid:
            probe_children = self._fetch_modules_endpoint(int(probe_mid), "bug")
            probe_ch_ids = {
                str(c.get("id")) for c in probe_children if c.get("id")
            }
            if not probe_children or probe_ch_ids.issubset(initial_ids):
                logger.debug("模块API不支持按模块ID查询子树，跳过BFS")
                with self._product_modules_cache_lock:
                    self._product_modules_cache[product_id] = expanded
                return expanded

            # 探测成功：处理首次响应里的新模块，并继续 BFS 其他根
            queue = [m for m in initial_ids if m != probe_mid]
            self._merge_module_children(probe_children, seen_ids,
                                         expanded, queue)
            api_calls = 1
            max_calls = 50
            while queue and api_calls < max_calls:
                mid = queue.pop()
                children = self._fetch_modules_endpoint(int(mid), "bug")
                api_calls += 1
                if not children:
                    continue
                self._merge_module_children(children, seen_ids,
                                             expanded, queue)

            if len(expanded) > len(initial_ids):
                logger.info(
                    "模块树扩展: %d 个根模块 → %d 个总模块（%d 次API调用）",
                    len(initial_ids), len(expanded), api_calls)

        with self._product_modules_cache_lock:
            self._product_modules_cache[product_id] = expanded
        return expanded

    @staticmethod
    def _merge_module_children(children: List[dict], seen_ids: set,
                               expanded: list, queue: list):
        """将 children 中的新模块合并到 expanded/seen/queue（仅接受 parent 在 seen 内的）。"""
        for c in children:
            cid = str(c.get("id"))
            if not cid or cid in seen_ids:
                continue
            cparent = str(
                c.get("parent")
                or c.get("parentID")
                or c.get("pid")
                or "0"
            )
            if cparent in seen_ids:
                seen_ids.add(cid)
                expanded.append(c)
                queue.append(cid)

    def _fetch_modules_endpoint(self, id_param: int,
                                type_: str = "bug") -> List[dict]:
        """单次模块 API 调用，依次尝试多种端点格式。"""
        # 云版：从浏览页 JSON 的 modules 字段获取
        if self._cloud_session_auth:
            try:
                data = self._cloud_get_browse(id_param)
                modules_dict = self._normalize_modules(data.get("modules"))
                if modules_dict:
                    return [{"id": k, "name": v, "parent": "0"}
                            for k, v in modules_dict.items() if k != "0"]
            except Exception as e:
                logger.debug("云版获取模块失败: %s", e)
            return []
        attempts = [
            ("/api.php/v1/modules",
             {"id": id_param, "type": type_, "limit": 200}),
            (f"/api.php/v1/products/{id_param}/modules", {"type": type_}),
            (f"/api.php/v1/products/{id_param}/modules", {}),
        ]
        for path, params in attempts:
            try:
                data = self._request("GET", path, params=params)
                cand = data.get("modules") or data.get("tree") or []
                if not cand and isinstance(data, list):
                    cand = data
                if cand and isinstance(cand, list):
                    return cand
            except Exception as e:
                logger.debug("模块API %s %s 失败: %s", path, params, e)
        return []

    def fetch_module_tree(self, product_id: int,
                          branch_id: int = 0) -> Optional[dict]:
        """获取产品完整模块树 {str(id): {"name", "parent", "path"}}。

        优先用模块 API（fetch_product_modules，含 BFS 展开子模块）；
        若 API 只返回根模块（无父子层级，常见于旧版禅道），回退抓
        浏览页 JSON 的 modules 字段（{id: "/完整路径"} 格式，含全部层级）。

        返回 None 表示无法获取完整树（调用方应回退到精确匹配）。
        """
        modules = self.fetch_product_modules(product_id)
        id_map = {}
        parent_map = {}
        for m in modules or []:
            mid = m.get("id")
            if mid is None:
                continue
            mid = str(mid)
            id_map[mid] = m.get("name", "")
            parent_map[mid] = str(
                m.get("parent") or m.get("parentID")
                or m.get("pid") or "0")
        has_hierarchy = any(p in id_map for p in parent_map.values())
        if has_hierarchy:
            return {
                mid: {"name": id_map[mid], "parent": parent_map[mid], "path": ""}
                for mid in id_map
            }

        # API 只有根模块 → 回退浏览页 JSON 的完整模块树
        tree = self._fetch_module_tree_from_browse(product_id, branch_id)
        if tree:
            return tree

        if modules:
            logger.warning(
                "模块API仅返回 %d 个根级模块且浏览页JSON不可用，无法构建完整模块树",
                len(modules))
        return None

    def _fetch_module_tree_from_browse(self, product_id: int,
                                       branch_id: int = 0) -> Optional[dict]:
        """从浏览页 JSON 的 modules 字段构建完整模块树。

        浏览页 JSON 结构: {"status":"success","data":"{...,\"modules\":{id:\"/路径\"}}"}
        模块路径唯一，据此推导父子关系。
        """
        if not self._cloud_session_auth:
            try:
                self._ensure_session()
            except Exception as e:
                logger.warning("Session 登录失败，无法抓取浏览页模块树: %s", e)
                return None
        path = self._build_url(
            f"bug-browse-{product_id}-{branch_id}.json",
            f"index.php?m=bug&f=browse&productID={product_id}"
            f"&branch={branch_id}")
        try:
            resp = self._http.get(f"{self.base_url}/{path}", timeout=30)
            if resp.status_code >= 400 or not resp.text.lstrip().startswith("{"):
                return None
            data = json.loads(resp.text)
            inner = data.get("data", {})
            if isinstance(inner, str):
                inner = json.loads(inner)
            modules = inner.get("modules", {})
            if not isinstance(modules, dict):
                return None
        except Exception as e:
            logger.warning("抓取浏览页模块树失败: %s", e)
            return None

        # id → 去 HTML 转义的完整路径（如 "/HS341/乐动方案/软件测试"）
        paths = {}
        for mid, p in modules.items():
            if str(mid) == "0":
                continue
            paths[str(mid)] = str(p).replace("&amp;", "&").rstrip("/")
        if not paths:
            return None
        path_to_id = {p: mid for mid, p in paths.items()}

        tree = {}
        for mid, p in paths.items():
            last = p.rfind("/")
            parent_path = p[:last] if last > 0 else ""
            tree[mid] = {
                "name": p[last + 1:],
                "parent": path_to_id.get(parent_path, "0"),
                "path": p,
            }
        logger.info("浏览页JSON构建模块树 %d 个模块（产品 %s）", len(tree), product_id)
        return tree

    def resolve_module_descendant_ids(self, product_id: int,
                                      module_id) -> Optional[set]:
        """模块 ID 及其全部后代 ID 集合（禅道网页 byModule 的递归语义）。

        - 返回 set：完整树可用；模块不在该产品树中时返回 {module_id}
          （即"精确匹配"语义，模块属于其他产品，属正常情况）
        - 返回 None：树不可用（网络/接口失败）→ 调用方按解析失败处理
        """
        try:
            tree = self.fetch_module_tree(product_id)
        except Exception as e:
            logger.warning("模块树解析失败(回退精确匹配): %s", e)
            return None
        if not tree:
            return None
        mid = str(module_id)
        if mid not in tree:
            # 树可用但模块不在其中：返回 {mid} 表达"精确匹配"，与 None
            # （真正的解析失败）区分开——多产品共用模块过滤时，模块往往
            # 只存在于部分产品，若按失败处理会把其余产品的缺陷全部拖进
            # 逐条比对慢路径
            logger.info("模块 %s 不在产品 %s 模块树中，按精确匹配处理", mid, product_id)
            return {mid}
        children = {}
        for cid, node in tree.items():
            children.setdefault(node.get("parent", "0"), []).append(cid)
        result = {mid}
        queue = [mid]
        while queue:
            cur = queue.pop()
            for c in children.get(cur, []):
                if c not in result:
                    result.add(c)
                    queue.append(c)
        logger.info("模块 %s(%s) 含子模块共 %d 个ID: %s",
                    mid, tree[mid]["name"], len(result),
                    ",".join(sorted(result))[:200])
        return result

    def resolve_module_ids_by_name(self, product_id: int,
                                    name: str) -> Optional[set]:
        """根据模块名称（子串匹配）解析为模块 ID 集合。

        利用模块树构建完整路径（如 "HS341/子模块"），与当前
        ``module_filter in full_bug.moduleName`` 行为一致。
        - 返回 set（含空 set）：API 调用成功且模块树完整，使用此集合做过滤
          （空集合 = 没有模块匹配名称 → 过滤后 0 条）
        - 返回 None：API 不可用、或模块树明显不完整（如只拿到根模块），
          调用方应回退到逐条取详情比对 moduleName
        """
        try:
            modules = self.fetch_product_modules(product_id)
            if not modules:
                logger.warning("产品 %s 模块列表为空，无法预解析名称 '%s'",
                               product_id, name)
                return None

            id_map = {}   # id → name
            parent_map = {}  # id → parent_id
            for m in modules:
                mid = m.get("id")
                if mid is None:
                    continue
                mid = str(mid)
                id_map[mid] = m.get("name", "")
                # 兼容多种父节点字段名
                parent_map[mid] = str(
                    m.get("parent")
                    or m.get("parentID")
                    or m.get("pid")
                    or "0"
                )

            def _full_path(mid):
                parts = []
                cur = mid
                seen = set()
                while cur and cur != "0" and cur not in seen:
                    seen.add(cur)
                    parts.append(id_map.get(cur, ""))
                    cur = parent_map.get(cur, "0")
                return "/".join(reversed(parts))

            matched = set()
            for mid in id_map:
                fp = _full_path(mid)
                # 同时匹配完整路径和单独的模块名，覆盖 parent 字段缺失等异常
                if name in fp or name in id_map.get(mid, ""):
                    matched.add(mid)

            # 完整性检测：若模块列表中没有任何父子关系（所有 parent 都是 "0"
            # 且不在 id_map 中），说明禅道API没返回子模块、BFS 也未展开成功。
            # 此时按 ID 集合过滤会漏掉所有子模块下的 Bug，应回退到 slow-path。
            has_hierarchy = any(
                pm in id_map for pm in parent_map.values()
            )
            if matched and not has_hierarchy:
                # 云版：扁平模块结构（无 parent），名称匹配即可，不用回退
                if self._cloud_session_auth:
                    logger.info("云版模块为扁平结构，按ID集合直接匹配 %d 个: %s",
                                len(matched), ",".join(sorted(matched))[:100])
                else:
                    logger.warning(
                        "模块API仅返回 %d 个根级模块、无父子层级，匹配 '%s' 的 "
                        "%d 个根模块下的子模块可能漏掉，回退到逐条比对 moduleName",
                        len(modules), name, len(matched))
                    return None

            if matched:
                logger.info("模块名称 '%s' 解析为 %d 个ID: %s",
                            name, len(matched),
                            ",".join(sorted(matched))[:200])
            else:
                logger.warning("模块名称 '%s' 在 %d 个模块中没有匹配，"
                               "将返回 0 条 Bug",
                               name, len(modules))
            return matched
        except Exception as e:
            logger.warning("模块名称解析失败(将回退到逐条取详情): %s", e)
            return None

    def resolve_module_name(self, product_id: int, module_id: int) -> str:
        """通过模块API查找模块ID对应的模块名称首段

        返回模块路径的首段（如 "HS341"），找不到返回空字符串。
        """
        try:
            modules = self.fetch_product_modules(product_id)
            if not modules:
                return ""
            id_map = {}
            parent_map = {}
            for m in modules:
                mid = str(m.get("id", ""))
                if not mid:
                    continue
                id_map[mid] = m.get("name", "")
                parent_map[mid] = str(m.get("parent") or "0")
            # 构建完整路径取首段
            parts = []
            cur = str(module_id)
            seen = set()
            while cur and cur != "0" and cur not in seen:
                seen.add(cur)
                parts.append(id_map.get(cur, ""))
                cur = parent_map.get(cur, "0")
            if parts:
                first = parts[-1]  # 最顶层
                logger.info("模块ID %s 解析为: %s", module_id, first)
                return first
        except Exception as e:
            logger.warning("解析模块ID %s 失败: %s", module_id, e)
        return ""

    def fetch_all_bugs(self, product_id=None, project_id=None,
                       statuses=None, date_from=None, date_to=None,
                       assigned_to=None, page_size: int = 200,
                       server_status: str = "") -> List[ZentaoBug]:
        """分页获取所有 Bug。

        page_size 默认 200（禅道通常上限），单次拉取更多 Bug 可减少
        分页次数与 api_delay 开销。比如 1000 条 Bug：
          - page_size=50  → 20 次请求 × 0.5s = 10s 延迟
          - page_size=200 →  5 次请求 × 0.5s = 2.5s 延迟

        server_status: 传递给禅道API的status参数（如\"all\"包含已关闭）
        """
        all_bugs = []
        page = 1
        raw_total = 0
        consecutive_empty = 0
        t0 = time.time()
        while True:
            bugs, total = self.fetch_bugs(
                product_id=product_id, project_id=project_id,
                statuses=statuses, date_from=date_from, date_to=date_to,
                assigned_to=assigned_to,
                page=page, limit=page_size,
                server_status=server_status,
            )
            all_bugs.extend(bugs)
            raw_total = total if total is not None else raw_total
            # 终止条件1：API 总数已全部拉取（按页码×页大小覆盖）
            if raw_total <= 0 or page * page_size >= raw_total:
                break
            # 终止条件2：连续3页客户端筛选后0条 → 后续页大概率也无数据
            if not bugs:
                consecutive_empty += 1
                if consecutive_empty >= 3:
                    break
            else:
                consecutive_empty = 0
            page += 1
        logger.debug(
            "从禅道获取到 %d 条Bug（API共 %d 条，筛选后 %d 条，耗时 %.1fs，%d 页 × %d）",
            len(all_bugs), raw_total, len(all_bugs),
            time.time() - t0, page, page_size)
        return all_bugs

    def search_product(self, name: str) -> Optional[int]:
        """根据产品名称搜索产品 ID"""
        if not name:
            return None
        try:
            data = self._request("GET", "/api.php/v1/products",
                                 params={"limit": 100})
            products = data.get("products", [])
            for p in products:
                if name == p.get("name", "") or name in p.get("name", ""):
                    pid = int(p.get("id", 0))
                    if pid:
                        logger.info("产品搜索匹配: '%s' → %d", name, pid)
                        return pid
        except Exception as e:
            logger.warning("搜索产品失败: %s - %s", name, e)
        return None

    def search_project(self, name: str) -> Optional[int]:
        """根据项目名称搜索项目 ID"""
        if not name:
            return None
        try:
            data = self._request("GET", "/api.php/v1/projects",
                                 params={"limit": 100})
            projects = data.get("projects", [])
            for p in projects:
                if name == p.get("name", "") or name in p.get("name", ""):
                    pid = int(p.get("id", 0))
                    if pid:
                        logger.info("项目搜索匹配: '%s' → %d", name, pid)
                        return pid
        except Exception as e:
            logger.warning("搜索项目失败: %s - %s", name, e)
        return None

    # ── 文件下载 ──────────────────────────────────────

    @staticmethod
    def _is_valid_file_response(resp) -> bool:
        """响应是否为真实文件（排除登录页/错误 HTML）"""
        if resp.status_code != 200:
            return False
        ct = resp.headers.get("Content-Type", "")
        if "text/html" in ct:
            return False
        # 有些服务器不返回正确的 Content-Type，检查文件头魔数
        head = (resp.content or b"")[:32].lstrip().lower()
        if head.startswith(b"<!doctype") or head.startswith(b"<html"):
            return False
        return True

    def _download_by_candidates(self, candidates: list,
                                timeout: int = 60) -> requests.Response:
        """按实例记忆的可用路径顺序尝试下载候选。

        每实例首次先试伪静态 clean URL；若该实例不支持（自建版常见
        404），回退成功后记住 "dynamic"，后续文件直接走可用路径。
        只在最后一个候选失败时告警，中间候选的探测失败仅记 debug，
        避免"回退成功却打出 文件下载失败"的误导性 WARNING。
        """
        paths = list(candidates)
        mode = getattr(self, "_download_mode", None)
        if mode == "dynamic":
            paths.sort(key=lambda p: 0 if "index.php" in p else 1)
        elif mode == "clean":
            paths.sort(key=lambda p: 0 if "index.php" not in p else 1)
        last = None
        for i, path in enumerate(paths):
            last = self._download_file(
                path, timeout=timeout,
                warn_on_fail=(i == len(paths) - 1))
            if self._is_valid_file_response(last):
                self._download_mode = (
                    "dynamic" if "index.php" in path else "clean")
                return last
        return last

    def _download_file(self, file_stem: str, timeout: int = 60,
                       warn_on_fail: bool = True) -> requests.Response:
        """下载文件，依次尝试 cookie / session / token / login-session / 无认证
        file_stem: 不含 base_url 的相对路径（由调用方通过 _build_url 构建）
        warn_on_fail: 是否在最终失败时打 WARNING（中间候选探测传 False）
        """
        # 云版：cookie 认证
        if self._cloud_session_auth:
            return self._http.get(f"{self.base_url}/{file_stem}", timeout=timeout)

        # 自建版：依次尝试多种认证方式
        tried = []
        # 1) /api-getsessionid 获取 session（失败一次后本实例内不再重试）
        if getattr(self, "_session_auth_failed", False):
            tried.append("session=skip")
        else:
            try:
                self._ensure_session()
                if self._session_id:
                    resp = self._http.get(
                        f"{self.base_url}/{file_stem}",
                        params={"zentaosid": self._session_id}, timeout=timeout)
                    if self._is_valid_file_response(resp):
                        return resp
                    tried.append(f"session={resp.status_code}")
            except ZentaoAPIError:
                self._session_auth_failed = True
                tried.append("session=fail")

        # 2) token 认证
        self._ensure_token()
        if self._token:
            resp = self._http.get(
                f"{self.base_url}/{file_stem}",
                headers={"Token": self._token}, timeout=timeout)
            if self._is_valid_file_response(resp):
                return resp
            tried.append(f"token={resp.status_code}")

        # 3) 登录页模拟获取 session cookie
        try:
            login_path = self._build_url(
                "/user-login.html",
                "/index.php?m=user&f=login")
            login_url = f"{self.base_url}{login_path}"
            login_resp = self._http.get(login_url, timeout=timeout)
            if login_resp.status_code == 200:
                login_resp2 = self._http.post(
                    login_url,
                    data={"account": self.account, "password": self.password},
                    timeout=timeout, allow_redirects=True)
                if login_resp2.status_code == 200:
                    resp = self._http.get(
                        f"{self.base_url}/{file_stem}", timeout=timeout)
                    if self._is_valid_file_response(resp):
                        return resp
                    tried.append(f"login-session={resp.status_code}")
        except Exception:
            tried.append("login-session=fail")

        # 4) 无认证兜底
        resp = self._http.get(f"{self.base_url}/{file_stem}", timeout=timeout)
        if not self._is_valid_file_response(resp):
            log = logger.warning if warn_on_fail else logger.debug
            log("文件下载失败 %s (尝试: %s)", file_stem, ", ".join(tried))
        return resp

    def download_attachment(self, file_id: int,
                            filename: str = "") -> AttachmentFile:
        # 路径顺序按实例记忆：首次试 clean URL，不支持则回退动态并记住
        clean_path = f"file-download-{file_id}.html"
        dynamic_path = f"index.php?m=file&f=download&fileID={file_id}"
        resp = self._download_by_candidates([clean_path, dynamic_path])
        if not self._is_valid_file_response(resp):
            raise ZentaoAPIError(resp.status_code, "下载附件失败",
                                 f"/file-download-{file_id}")

        content_type = resp.headers.get("Content-Type",
                                        "application/octet-stream")
        if not filename:
            cd = resp.headers.get("Content-Disposition", "")
            match = re.search(r'filename="?([^";\n]+)"?', cd)
            filename = match.group(1) if match else f"attachment_{file_id}"

        return AttachmentFile(
            filename=filename,
            content_type=content_type,
            data=resp.content,
            size=len(resp.content),
        )

    def fetch_file_name(self, file_id: int) -> str:
        """探测禅道文件的真实文件名（file-download 响应头 Content-Disposition）。

        部分禅道版本的 REST API 详情 files 字段为空（步骤内联图片拿不到
        元信息），备注占位符会 fallback 成 image_{id}.png。此方法用
        stream 方式只读响应头即关闭连接，结果按 file_id 缓存。
        """
        fid = str(file_id)
        with self._file_name_cache_lock:
            if fid in self._file_name_cache:
                return self._file_name_cache[fid]
        name = ""
        # clean URL 与动态路径都试（自建实例可能不支持伪静态路由，
        # 只探 clean 会拿不到真实文件名，占位符会退化成 image_{id}.png）
        paths = [f"file-download-{fid}.html",
                 f"index.php?m=file&f=download&fileID={fid}"]
        if getattr(self, "_download_mode", None) == "dynamic":
            paths.reverse()
        try:
            if self._cloud_session_auth:
                self._ensure_session()
            for path in paths:
                resp = self._http.get(f"{self.base_url}/{path}",
                                      stream=True, timeout=20)
                try:
                    if resp.status_code == 200:
                        cd = resp.headers.get("Content-Disposition", "")
                        match = re.search(
                            r'filename\*?=(?:UTF-8\'\')?"?([^";\n]+)"?',
                            cd, re.IGNORECASE)
                        if match:
                            name = match.group(1)
                finally:
                    resp.close()
                if name:
                    break
        except Exception as e:
            logger.warning("探测文件 %s 名称失败: %s", fid, e)
        with self._file_name_cache_lock:
            self._file_name_cache[fid] = name
        if name:
            logger.debug("文件 %s 真实名: %s", fid, name)
        return name

    def download_image(self, file_id: int) -> AttachmentFile:
        # 候选顺序按实例记忆：file-download clean URL → 动态路径 →
        # file-read（预览接口）兜底
        clean_path = f"file-download-{file_id}.html"
        dynamic_path = f"index.php?m=file&f=download&fileID={file_id}"
        read_path = f"file-read-{file_id}.html"
        resp = self._download_by_candidates(
            [clean_path, dynamic_path, read_path])
        if not self._is_valid_file_response(resp):
            raise ZentaoAPIError(resp.status_code, "下载图片失败",
                                 f"/file-download-{file_id}")
        # 从文件头魔数检测真实图片格式，避免硬编码 .png 导致 TB 显示异常
        ext, mime = ZentaoClient._detect_image_format(resp.content)
        content_type = resp.headers.get("Content-Type", "")
        if not content_type or content_type == "application/octet-stream":
            content_type = mime
        # 优先用 Content-Disposition 中的真实文件名（兼容 RFC 5987 filename*=UTF-8''）
        cd = resp.headers.get("Content-Disposition", "")
        match = re.search(
            r'filename\*?=(?:UTF-8\'\')?"?([^";\n]+)"?', cd, re.IGNORECASE
        )
        if match:
            filename = match.group(1)
        else:
            filename = f"image_{file_id}.{ext}"
        return AttachmentFile(
            filename=filename,
            content_type=content_type,
            data=resp.content,
            size=len(resp.content),
        )

    @staticmethod
    def _detect_image_format(data: bytes) -> tuple:
        """(extension, mime_type) e.g. ('jpg', 'image/jpeg')"""
        if not data:
            return ("png", "image/png")
        if data[:3] == b"\xff\xd8\xff":
            return ("jpg", "image/jpeg")
        if data[:8] == b"\x89PNG\r\n\x1a\n":
            return ("png", "image/png")
        if data[:6] in (b"GIF87a", b"GIF89a"):
            return ("gif", "image/gif")
        if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            return ("webp", "image/webp")
        if data[:2] == b"BM":
            return ("bmp", "image/bmp")
        return ("png", "image/png")

    # ── 内部解析 ──────────────────────────────────────

    @staticmethod
    def _parse_bug(data: dict) -> ZentaoBug:
        if not isinstance(data, dict):
            data = {}
        status = data.get("status", "")
        if isinstance(status, dict):
            status = status.get("code", "")
        assigned_raw = data.get("assignedTo", "")
        assigned_account = ""
        assigned_realname = ""
        if isinstance(assigned_raw, dict):
            assigned_account = assigned_raw.get("account", "")
            assigned_realname = assigned_raw.get("realname", "")
        elif isinstance(assigned_raw, str):
            assigned_account = assigned_raw
        assigned = assigned_realname or assigned_account

        opened_raw = data.get("openedBy", "")
        opened_account = ""
        opened_realname = ""
        if isinstance(opened_raw, dict):
            opened_account = opened_raw.get("account", "")
            opened_realname = opened_raw.get("realname", "")
        elif isinstance(opened_raw, str):
            opened_account = opened_raw
        opened_by = opened_realname or opened_account

        # 解析版本信息（openedBuild 是 [{id, title}] 列表）
        build_info = ""
        opened_build = data.get("openedBuild", [])
        if isinstance(opened_build, list) and opened_build:
            build_info = opened_build[0].get("title", "")
        elif isinstance(opened_build, dict):
            build_info = opened_build.get("title", "")

        # 提取 SN 编码（从标题、步骤、附件文件名中搜索）
        files = ZentaoClient._normalize_files(data.get("files", []))
        file_names = " ".join(
            f.get("title", "") for f in files if isinstance(f, dict)
        )
        sn_text = data.get("steps", "") + " " + data.get("title", "") + " " + file_names
        sn_code = ZentaoClient._extract_sn(sn_text)

        # 模块名：自建版直接读 moduleTitle/moduleName；云版只有 module id，
        # 需要从浏览页缓存的 modules 字段（id→name）反查
        module_id = str(data.get("module", ""))
        module_name = data.get("moduleTitle", "") or data.get("moduleName", "")
        if not module_name and module_id and module_id != "0":
            module_name = ZentaoClient._lookup_cloud_module_name(module_id)

        return ZentaoBug(
            id=int(data.get("id") or 0),
            title=data.get("title", ""),
            severity=str(data.get("severity", "")),
            pri=str(data.get("pri", "")),
            type=data.get("type", ""),
            status=status,
            steps=data.get("steps", ""),
            assignedTo=assigned,
            assignedToAccount=assigned_account,
            openedBy=opened_by,
            openedByAccount=opened_account,
            openedDate=data.get("openedDate", ""),
            product=str(data.get("product", "")),
            productName=data.get("productName", ""),
            project=str(data.get("project", "")),
            projectName=data.get("projectName", ""),
            module=module_id,
            moduleName=module_name,
            openedBuild=build_info,
            snCode=sn_code,
            frequency=str(data.get("frequency", "")),
            files=ZentaoClient._normalize_files(data.get("files", [])),
        )

    # 全局缓存：云版模块名查询
    _cloud_module_id_to_name: dict = {}
    _cloud_module_id_to_name_lock = threading.Lock()

    @staticmethod
    def _lookup_cloud_module_name(module_id: str) -> str:
        """从最近一次云版浏览页缓存中查询模块名"""
        # 浏览页缓存是按 product_id 索引的，module_id 是全局唯一的
        with ZentaoClient._cloud_module_id_to_name_lock:
            return ZentaoClient._cloud_module_id_to_name.get(module_id, "")

    @classmethod
    def _register_cloud_modules(cls, modules_dict: dict):
        """注册云版浏览页中的 modules 映射（id→name）"""
        if not modules_dict:
            return
        with cls._cloud_module_id_to_name_lock:
            for mid, mname in modules_dict.items():
                if mid and mname:
                    cls._cloud_module_id_to_name[str(mid)] = str(mname)

    @staticmethod
    def _extract_sn(text: str) -> str:
        """从文本中提取 SN 编码，如 SN：0004、SN:12345

        匹配优先级：
        1. SN/SN码/样机编号SN码 后跟冒号或空格
        2. HQ 开头 + 数字/字母（扫地机设备 SN 格式）
        3. 文件名中的 SN 模式（如 48HCNFBN0049X-2026-...）
        找不到时返回 '/'。
        """
        if not text:
            return "/"
        from src.extractor import clean_template_text
        clean = clean_template_text(text, strip_html=True)
        # 1. 匹配 SN/SN码/样机编号SN码 后跟冒号或空格
        # (?<![A-Za-z]) 防止 NSN/USN/PSN/SSN/BSN 等 3 字母缩写误匹配
        match = re.search(
            r'(?:样机编号(?:/SN码)?|设备SN|SN码|(?<![A-Za-z])SN)\s*[:：]\s*([A-Za-z0-9\-_]+)',
            clean, re.IGNORECASE)
        if match:
            return match.group(1)
        # 2. 匹配 HQ 开头的设备 SN（如 HQ5S00700002HC261300069）
        match = re.search(r'\b(HQ[0-9A-Z]{10,})\b', text, re.IGNORECASE)
        if match:
            return match.group(1).upper()
        # 3. 文件名中的 SN：数字开头+字母混合，后跟日期（如 48HCNFBN0049X-2026-...）
        match = re.search(
            r'\b([0-9]{2,}[A-Z]{3,}[0-9A-Z]{4,})[-_]\d{4}[-_]\d{2}',
            text, re.IGNORECASE)
        if match:
            return match.group(1).upper()
        # 4. DRC/附件文件名中的 SN：数字开头+字母混合（如 2026L014E403300002、48HCNFBN0049X）
        match = re.search(
            r'(?:^|[_\s\-.])'
            r'(\d{2,}[A-Z][A-Z0-9]{3,})'
            r'(?:[_\s\-.]|$)',
            text, re.IGNORECASE)
        if match:
            return match.group(1).upper()
        return "/"

    @staticmethod
    def _normalize_files(files):
        """v1 API 返回 dict 格式 {id: file_obj}，统一转为 list"""
        if isinstance(files, dict):
            return list(files.values())
        return files if isinstance(files, list) else []
