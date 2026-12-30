"""同步引擎：核心同步逻辑"""

import difflib
import html
import json
import logging
import os
import re
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional

from bs4 import BeautifulSoup

from src.log_analysis_integration import LogAnalysisIntegration
from src.models import (BUG_TYPE_NAMES, SEVERITY_NAMES, SyncAction, SyncResult,
                        SyncStats, TeambitionTask, ZentaoBug)
from src.source_client import SourceClient
from src.teambition_client import TeambitionClient
from src.utils import apply_module_filter, resolve_assigned_to

logger = logging.getLogger(__name__)

# 旧版全量审核中断可能遗留上千条失败样本；超过该数量视为历史产物，
# 不再自动重审（后续自动审核只覆盖新增样本）
_MAX_REVIEW_RETRY_ITEMS = 300


def _is_uuid(s) -> bool:
    """判断是否为 TB 任务 UUID（24 位 hex 字符串）"""
    return (isinstance(s, str) and len(s) == 24
            and all(c in "0123456789abcdef" for c in s.lower()))


class SyncEngine:
    def __init__(self, config: dict, source: SourceClient,
                 teambition: TeambitionClient, dingtalk_bot=None):
        self.config = config
        self.source = source
        self.teambition = teambition
        self.dingtalk_bot = dingtalk_bot

        sync_cfg = config.get("sync", {})
        self.source_type = getattr(source, "source_type", "zentao")
        # 源平台标题标注前缀：禅道/Jira 用【禅道{id}】，外部 TB 用专属任务 ID【323A-24】
        if self.source_type == "teambition":
            self.source_tag_in_tb = sync_cfg.get(
                "teambition_tag_in_tb", "【{task_id}】")
        else:
            self.source_tag_in_tb = sync_cfg.get(
                "zentao_tag_in_tb", "【禅道{bug_id}】")
        self.tb_tag_in_zentao = sync_cfg.get("teambition_tag_in_zentao", "【TB-{task_id}】")
        self.dedup_threshold = sync_cfg.get("dedup_threshold", 0.8)
        self.loose_tag_dedup = sync_cfg.get("loose_tag_dedup", True)
        self.batch_size = sync_cfg.get("batch_size", 20)
        self.sync_attachments = sync_cfg.get("sync_attachments", True)
        self.dry_run = sync_cfg.get("dry_run", False)
        self.attachment_retries = sync_cfg.get("attachment_retries", 3)
        self.reactivate_closed = sync_cfg.get("reactivate_closed", False)
        self.sync_closed_status = sync_cfg.get("sync_closed_status", True)
        self.extraction_enabled = sync_cfg.get("extraction", {}).get("enabled", True)

        tb_cfg = config.get("teambition", {})
        self.user_mapping: Dict[str, str] = tb_cfg.get("user_mapping", {})
        self.severity_map: Dict[str, str] = tb_cfg.get("severity_map", {
            # 数字映射
            "1": "A", "2": "B", "3": "C", "4": "C",
            # 中文映射
            "致命": "S", "严重": "A", "一般": "B", "建议": "C", "轻微": "C",
            # 字母映射
            "A": "A", "B": "B", "C": "C", "D": "C",
        })
        self.severity_labels: Dict[str, str] = {}  # 禅道页面翻译: {"1": "致命", ...}
        self.type_category_map: Dict[str, str] = tb_cfg.get("type_category_map", {})
        self.default_reproduction = tb_cfg.get("default_reproduction", "中概率")
        self.cf_ids: dict = tb_cfg.get("customfield_ids", {})

        # project_name: 兼容 configs/ 多文件和旧 config.yaml 两种格式
        # 优先使用 belong_project_value（TB所属项目字段值），其次 project_name，最后 project.name
        project_cfg = tb_cfg.get("project", {})
        self.project_name: str = (
            tb_cfg.get("belong_project_value", "")
            or tb_cfg.get("project_name", "")
            or project_cfg.get("name", "")
        )

        zt_cfg = config.get("zentao", {})
        # 模块过滤：外部 TB 源无模块概念；禅道/Jira 从 zentao 读（兼容 int/str）
        if self.source_type == "teambition":
            self.module_filter: str = ""
        else:
            mf = zt_cfg.get("filters", {}).get("module_filter", "")
            self.module_filter = str(mf) if mf else ""

        # AI 缺陷分类器（可选）
        classifier_cfg = config.get("classifier", {})
        # 兼容双层嵌套：config_loader 用文件名作 key
        if "classifier" in classifier_cfg and "enabled" not in classifier_cfg:
            classifier_cfg = classifier_cfg["classifier"]
        if classifier_cfg.get("enabled", False):
            from src.classifier import BugClassifier
            self.classifier = BugClassifier(config)
            logger.info("AI 缺陷分类器已启用")
        else:
            self.classifier = None

        # Jira 英文名映射：{"jiansen shi": {"department": "IOT", "tb_user": "陈斌"}}
        jira_cfg = config.get("jira", {})
        self._jira_user_map: Dict[str, dict] = jira_cfg.get("user_map") or {}
        # 预构建小写索引，支持大小写不敏感匹配
        self._jira_user_map_lower: Dict[str, dict] = {}
        for name, info in self._jira_user_map.items():
            self._jira_user_map_lower[name.lower().strip()] = info

        # TB 任务流状态缓存（run() 启动时初始化）
        self._closed_status_ids: set = set()
        self._reopen_status_id: str = ""
        self._close_target_id: str = ""             # 关闭目标状态ID
        self._pending_regression_ids: set = set()    # 待回归/待复现状态ID

        # 拼音→成员ID 索引（preload_members 后构建）
        self._pinyin_member_index: Dict[str, str] = {}
        # 同步过程中动态学习：源平台经办人 → TB executorId
        self._learned_assignee_map: Dict[str, str] = {}

        # SN 模式学习缓存（按 TB 项目隔离，持久化到本地）
        self._tb_project_id: str = teambition.project_id or ""
        self._sn_patterns: list = None
        self._sn_patterns_loaded: bool = False
        if self._tb_project_id:
            self._load_sn_patterns_for_project(self._tb_project_id)

        # 参与者：配置中的中文名列表，运行时解析为 ID
        participant_str = tb_cfg.get("participant_names", "")
        self._participant_names = [n.strip() for n in participant_str.split(",")
                                    if n.strip()] if participant_str else []
        self._participant_ids: List[str] = []

        # 执行人模式: auto（自动从禅道匹配）| specified（统一指定）
        self.executor_mode = tb_cfg.get("executor_mode", "auto")
        self.executor_name = tb_cfg.get("executor_name", "")
        self._specified_executor_id: Optional[str] = None

        # AI 日志分析集成（可选）
        ai_cfg = config.get("ai_analysis", {})
        self.ai_analysis_enabled = ai_cfg.get("enabled", False)
        self.log_analyzer: Optional[LogAnalysisIntegration] = None
        if self.ai_analysis_enabled:
            try:
                web_cookies = tb_cfg.get("web_cookies", {})
                self.log_analyzer = LogAnalysisIntegration(
                    tb_client=teambition,
                    drc_server=ai_cfg.get("drc_server"),
                    drc_username=ai_cfg.get("drc_username"),
                    drc_password=ai_cfg.get("drc_password"),
                    drc_model=ai_cfg.get("drc_model") or tb_cfg.get("project", {}).get("name"),
                    zentao_client=source,
                    web_cookies=web_cookies if web_cookies else None,
                )
                logger.info("AI 日志分析集成已启用")
            except Exception as e:
                logger.warning("AI 日志分析初始化失败: %s", e)
                self.ai_analysis_enabled = False

    def run(self, dry_run: bool = False, progress_callback=None) -> SyncStats:
        """执行同步

        progress_callback: 可选回调 (current, total, message)，用于 GUI 进度条
        """
        start_time = time.time()
        stats = SyncStats()
        is_dry_run = dry_run or self.dry_run
        if is_dry_run:
            logger.info("===== 试运行模式（不会实际创建/修改）=====")

        # 获取禅道 Bug 列表
        if progress_callback:
            progress_callback(0, 0, "正在获取禅道 Bug 列表...")
        filters = self._get_source_filters()
        # 指派人配置公用（assignee.yaml），外部 TB 和禅道共用
        assignee_cfg = self.config.get("assignee", {})

        # 动态获取严重程度翻译（API返回数字，需转为页面显示的中文/字母）
        # 多产品时循环合并各产品的翻译表
        if getattr(self, "source_type", "zentao") == "teambition":
            # 外部TB：project_id 是 UUID 字符串，支持单值或列表。
            # 实际存放在 teambition_source 顶层（GUI/URL 解析写入），
            # filters 仅作兼容读取
            from src.utils import _as_str_list
            product_ids = []
            project_ids = _as_str_list(
                filters.get("project_ids") or filters.get("project_id")
                or self.config.get("teambition_source", {}).get("project_id"))
        else:
            product_ids = filters.get("product_ids") or (
                [int(filters["product_id"])] if filters.get("product_id") else [])
            project_ids = filters.get("project_ids") or (
                [int(filters["project_id"])] if filters.get("project_id") else [])
        self.severity_labels = {}
        for pid in product_ids:
            try:
                labels = self.source.fetch_severity_labels(pid)
            except Exception as e:
                logger.warning("获取产品 %s 严重程度翻译失败: %s", pid, e)
                continue
            if labels:
                # 首产品优先：key 冲突时保留先加载的翻译（各产品翻译表
                # 通常一致；无 per-bug 产品上下文，无法按产品分流）
                for k, v in labels.items():
                    self.severity_labels.setdefault(k, v)
        if self.severity_labels:
            logger.info("禅道严重程度翻译: %s", self.severity_labels)
        assigned_to = resolve_assigned_to(assignee_cfg, self.source.account)
        # 多产品/多项目：笛卡尔积循环拉取，按 bug.id 保序去重。
        # 单个组合失败不中断整体（记录后继续，保证已拉取数据正常同步）
        bugs = []
        failed_combos = []
        from src.utils import build_fetch_combos
        for pid, jid in build_fetch_combos(product_ids, project_ids):
            combo = (pid, jid)
            try:
                batch = self.source.fetch_all_bugs(
                    product_id=pid,
                    project_id=jid,
                    statuses=filters.get("statuses"),
                    date_from=filters.get("date_from"),
                    date_to=filters.get("date_to"),
                    assigned_to=assigned_to,
                )
            except Exception as e:
                logger.error("拉取失败 (产品=%s, 项目=%s): %s", pid, jid, e)
                failed_combos.append(combo)
                continue
            for b in batch:
                # 标记来源产品，供模块过滤在"部分产品解析失败"时保留其缺陷
                b._src_pid = pid
            bugs.extend(batch)
        if failed_combos:
            logger.warning("共 %d 个产品/项目组合拉取失败，其余继续同步",
                           len(failed_combos))
        if product_ids or project_ids:
            seen = set()
            dedup = []
            for b in bugs:
                if b.id not in seen:
                    seen.add(b.id)
                    dedup.append(b)
            bugs = dedup

        # 模块过滤预解析：通过模块API将名称解析为ID集合，
        # 避免在 _sync_single_bug 中为不匹配的 Bug 浪费一次详情请求。
        # 支持逗号分隔多值（如 "123,136"），多产品时合并各产品集合。
        self._module_id_set: Optional[set] = None
        if self.module_filter and bugs:
            from src.utils import resolve_module_filter_ids
            mf_list = [x.strip() for x in
                       self.module_filter.replace("，", ",").split(",")
                       if x.strip()]
            if mf_list:
                combined, api_ok, failed_pids = resolve_module_filter_ids(
                    self.source, product_ids, self.module_filter)
                if api_ok:
                    self._module_id_set = combined
                    before = len(bugs)
                    if failed_pids:
                        # 部分产品模块树解析失败：保留其缺陷并逐条比对，
                        # 避免整批静默丢弃（逐条在 _sync_single_bug 内执行）
                        logger.warning(
                            "产品 %s 模块解析失败，其缺陷将保留并逐条比对模块名",
                            ",".join(str(p) for p in sorted(failed_pids)))
                        bugs = [b for b in bugs
                                if str(b.module) in combined
                                or getattr(b, "_src_pid", None) in failed_pids]
                        for b in bugs:
                            if getattr(b, "_src_pid", None) in failed_pids:
                                b._module_unverified = True
                    else:
                        bugs = [b for b in bugs if str(b.module) in combined]
                    if self.sync_closed_status:
                        logger.debug("模块 '%s' 命中 %d 个ID，预过滤 %d→%d 条",
                                     self.module_filter, len(combined),
                                     before, len(bugs))
                    else:
                        logger.info("模块 '%s' 命中 %d 个ID，预过滤 %d→%d 条",
                                    self.module_filter, len(combined),
                                    before, len(bugs))
                elif len(mf_list) == 1:
                    # 树不可用（单值）：数字走精确匹配 + 名称子串兜底；名称留待逐条回退
                    mf = mf_list[0]
                    if mf.isdigit():
                        id_filtered = [b for b in bugs if str(b.module) == mf]
                        if id_filtered:
                            bugs = id_filtered
                            logger.info("模块ID '%s' 预过滤后剩余 %d 条", mf, len(bugs))
                        else:
                            bugs = apply_module_filter(
                                bugs, mf,
                                fetch_detail_fn=self.source.fetch_bug_detail,
                                treat_digit_as_name=True,
                            )
                            logger.info("模块ID '%s' 名称兜底过滤后剩余 %d 条", mf, len(bugs))
                    else:
                        logger.warning(
                            "模块API不可用，回退到 _sync_single_bug 中逐条 fetch_detail "
                            "比对 moduleName（每条约 0.6s 延迟）")
                else:
                    # 多值且树不可用：数字值精确匹配，名称值忽略（保守）
                    exact = {mf for mf in mf_list if mf.isdigit()}
                    if exact:
                        self._module_id_set = exact
                        before = len(bugs)
                        bugs = [b for b in bugs if str(b.module) in exact]
                        logger.warning(
                            "模块树不可用，多值 '%s' 按数字精确匹配 %d→%d 条",
                            self.module_filter, before, len(bugs))
                    else:
                        logger.warning(
                            "模块树不可用且多值为名称，跳过模块过滤: %s",
                            self.module_filter)

        stats.total = len(bugs)
        if not self.sync_closed_status:
            logger.info("待处理 Bug: %d 条", stats.total)

        # 打印各指派人的 Bug 数量统计（关闭同步时不显示）
        if bugs and not self.sync_closed_status:
            assignee_counter = Counter(b.assignedTo for b in bugs)
            summary = ", ".join(
                f"{name or '(未指派)'}({count})"
                for name, count in assignee_counter.most_common()
            )
            logger.info("指派人统计: %s", summary)

        if progress_callback:
            progress_callback(0, max(stats.total, 1),
                              f"待处理 {stats.total} 条 Bug")

        # 检测缺陷类型和自定义字段（试运行也执行，用于验证）
        self.teambition.get_defect_scenariofieldconfig_id()
        self._detect_custom_fields()

        # 一次性预加载 TB 成员索引，避免每条 Bug 都翻页搜索
        if progress_callback:
            progress_callback(0, max(stats.total, 1), "正在加载 Teambition 成员列表...")
        self.teambition.preload_members()

        # 构建拼音索引（英文名自动匹配 TB 中文成员）
        self._build_pinyin_member_index()

        # TB 权限兜底操作人（默认邢宏普；无权限时自动切换）
        self._configure_permission_operator()

        # 预解析指派人 → TB 执行人映射（拼音匹配）
        self._preload_assignee_mapping(bugs)

        # 解析参与者名称 → ID
        if self._participant_names:
            for name in self._participant_names:
                uid = self.teambition.search_member(name)
                if uid:
                    self._participant_ids.append(uid)
                    logger.info("参与者映射: %s → %s", name, uid)
                else:
                    logger.warning("参与者 '%s' 未找到对应 TB 用户", name)
            logger.info("共解析到 %d/%d 个参与者",
                         len(self._participant_ids), len(self._participant_names))

        # 解析指定执行人（executor_mode=specified 时生效）
        if self.executor_mode == "specified" and self.executor_name:
            self._specified_executor_id = self.teambition.search_member(self.executor_name)
            if self._specified_executor_id:
                logger.info("指定执行人: %s → %s", self.executor_name,
                            self._specified_executor_id)
            else:
                logger.warning("指定执行人 '%s' 未找到对应 TB 用户，"
                               "将回退到自动匹配", self.executor_name)

        # 初始化 TB 任务流状态映射（用于状态对比日志和重新激活）
        self._init_taskflow_status_map()

        # 初始化 AI 分类器
        if self.classifier:
            categories = self.classifier.get_category_names()
            if categories:
                self.classifier.set_valid_categories(categories)
                logger.info("分类器已加载 %d 个分类", len(categories))
            else:
                logger.warning("分类器无有效分类，已禁用")
                self.classifier = None

        # 学习 SN 格式模式（从 TB 已有缺陷任务中）
        if self.extraction_enabled:
            self._learn_sn_patterns(progress_callback)

        # 从 TB 已分类任务中学习训练 TF-IDF 模型。
        # 分类器准备失败（含 AI 审核/训练/保存异常）不得中断同步：
        # 记录告警后继续，分类走 LLM/部门兜底
        if self.classifier:
            try:
                self._train_similarity_classifier(progress_callback)
            except Exception as e:
                logger.warning("分类器准备失败（不影响同步，分类将走兜底）: %s", e)

        for i, bug in enumerate(bugs):
            if progress_callback:
                progress_callback(i, max(stats.total, 1),
                                  f"处理 [{i + 1}/{stats.total}] Bug#{bug.id}")
            if i > 0 and i % self.batch_size == 0:
                logger.info("已处理 %d/%d，暂停3秒...", i, stats.total)
                time.sleep(3)

            result = self._sync_single_bug(bug, is_dry_run)
            if result.action == SyncAction.CREATED:
                stats.created += 1
            elif result.action == SyncAction.REACTIVATED:
                stats.reactivated += 1
            elif result.action == SyncAction.SKIPPED_DEDUP:
                stats.skipped_dedup += 1
            elif result.action == SyncAction.SKIPPED_FILTERED:
                stats.skipped_filtered += 1
            elif result.action == SyncAction.ERROR:
                stats.errors += 1
            if is_dry_run:
                # dry-run 不需要暂停
                continue

        # 关闭同步阶段：独立查询已关闭Bug（不走指派人筛选）
        self._run_close_sync_phase(stats, is_dry_run, progress_callback)

        elapsed = time.time() - start_time
        logger.info(str(stats))
        if is_dry_run and (stats.created > 0 or stats.reactivated > 0 or stats.closed_synced > 0):
            logger.info("试运行汇总: 新建 %d 条, 重新激活 %d 条, 同步关闭 %d 条, 去重跳过 %d 条, 过滤跳过 %d 条, 错误 %d 条 (共 %d 条, 耗时 %.1fs)",
                         stats.created, stats.reactivated, stats.closed_synced,
                         stats.skipped_dedup, stats.skipped_filtered,
                         stats.errors, stats.total, elapsed)
        if progress_callback:
            progress_callback(max(stats.total, 1), max(stats.total, 1),
                              "同步完成")

        # 钉钉通知（关闭同步开启时，仅在有新建/重新激活时才发主同步通知；
        # 获取到的缺陷数量为 0 时不推送）
        if self.dingtalk_bot is None:
            logger.info("跳过钉钉通知：未配置 webhook 或机器人初始化失败")
        elif not (stats.total > 0 or stats.closed_synced > 0):
            logger.info("跳过钉钉通知：本次未获取到缺陷（total=0）")
        elif (self.sync_closed_status and stats.created == 0
              and stats.reactivated == 0):
            logger.info(
                "跳过钉钉主通知：关闭同步模式下无新建/重新激活"
                "（total=%d, closed=%d）",
                stats.total, stats.closed_synced)
        else:
            try:
                source_name = {"zentao": "禅道", "jira": "Jira",
                               "teambition": "外部TB"}.get(
                    getattr(self, "source_type", "zentao"), "禅道")
                ok = self.dingtalk_bot.send_sync_result(
                    stats, elapsed, dry_run=is_dry_run,
                    project_name=self.project_name,
                    source_name=source_name,
                )
                logger.info("钉钉同步通知发送%s", "成功" if ok else "失败")
            except Exception as e:
                logger.warning("钉钉通知发送失败: %s", e)

        return stats

    def _detect_custom_fields(self):
        required = ("severity", "reproduction", "category", "version", "found_time", "sn_code", "belong_project")
        if all(self.cf_ids.get(k) for k in required):
            return
        try:
            # 获取自定义字段列表
            all_fields = []
            page_token = ""
            while True:
                params = {"pageSize": 100}
                if page_token:
                    params["pageToken"] = page_token
                data = self.teambition._request(
                    "GET",
                    f"/v3/project/{self.teambition.project_id}/customfield/search",
                    params=params,
                )
                fields = data.get("result", [])
                all_fields.extend(fields)
                page_token = data.get("nextPageToken", "")
                if not page_token or not fields:
                    break

            # 自定义字段名 → 内部 key 的映射表
            # 容错：fname.strip() 容忍首尾空白；fname == 期望名 容忍变体字符。
            # 例外：原"复现步骤"被"复现"误匹配为"复现概率"的问题用 strip + 等值匹配解决
            cf_name_map = {
                "严重程度": "severity",
                "复现概率": "reproduction",
                "缺陷分类": "category",
                "所属版本": "version",
                "缺陷产生时间": "found_time",
                "SN编码": "sn_code",
                "所属项目": "belong_project",
                "日志附件": "attachment",
            }
            detected_names = set()
            for f in all_fields:
                fname = (f.get("name", "") or "").strip()
                fid = f.get("id", "")
                key = cf_name_map.get(fname)
                if key and not self.cf_ids.get(key):
                    self.cf_ids[key] = fid
                if key:
                    detected_names.add(fname)
            # 警告：配置期望但未检测到的字段（防止 TB 改名后静默失败）
            missing = set(cf_name_map.keys()) - detected_names
            if missing:
                logger.warning("以下自定义字段未在 TB 找到: %s（如已重命名请同步修改 cf_name_map）",
                               ", ".join(sorted(missing)))
            logger.info("自定义字段ID: %s", self.cf_ids)
        except Exception as e:
            logger.warning("检测自定义字段失败: %s", e)

    # ── AI 审核重试标记 ────────────────────────────────

    def _review_retry_flag_path(self) -> str:
        """AI 审核失败重试标记文件路径"""
        from src.utils import get_app_data_dir
        return os.path.join(get_app_data_dir(), "ai_review_retry.flag")

    def _read_failed_review_items(self) -> list:
        """读取重试标记中的失败样本明细，供定向重审。

        返回 [(title, category), ...]；文件为空/旧格式/损坏时返回 []，
        调用方回退为全量重审。
        """
        try:
            with open(self._review_retry_flag_path(), "r",
                      encoding="utf-8") as f:
                raw = f.read().strip()
            if not raw:
                return []
            data = json.loads(raw)
            if not isinstance(data, dict):
                return []
            result = []
            for item in data.get("failed_items") or []:
                if isinstance(item, (list, tuple)) and len(item) == 2:
                    result.append((str(item[0]), str(item[1])))
            return result
        except (OSError, ValueError):
            return []

    def _run_review(self, review_fn, progress_callback=None,
                    msg: str = "AI 审核训练数据..."):
        """执行 AI 审核并按结果维护重试标记。

        审核存在失败批次 → 写标记（含失败样本明细，下次同步定向重试）；
        审核完整 → 清除历史标记。
        """
        if progress_callback:
            progress_callback(0, 0, msg)
        try:
            review_fn()
        except Exception as e:
            # 审核流程异常（如 LLM 重训失败）视为失败：写标记不冒泡，
            # 避免终止整个同步；下次同步重试
            logger.error("AI 审核流程异常: %s", e)
            try:
                open(self._review_retry_flag_path(), "w").close()
                logger.warning("AI 审核异常，已标记下次同步重试")
            except OSError:
                pass
            return
        flag_path = self._review_retry_flag_path()
        if getattr(self.classifier, "last_review_had_failure", False):
            failed_items = getattr(
                self.classifier, "last_review_failed_items", None) or []
            payload = {"failed_items": [[str(t), str(c)]
                                        for t, c in failed_items]}
            try:
                with open(flag_path, "w", encoding="utf-8") as f:
                    json.dump(payload, f, ensure_ascii=False)
                logger.warning("AI 审核存在失败批次（%d 条样本），已标记下次同步重试",
                               len(payload["failed_items"]))
            except OSError as e:
                logger.warning("写入 AI 审核重试标记失败: %s", e)
        elif os.path.exists(flag_path):
            try:
                os.remove(flag_path)
                logger.info("AI 审核完整，已清除历史重试标记")
            except OSError:
                pass

    def _retry_pending_review(self, progress_callback=None) -> bool:
        """检测到上次审核失败标记时，重试审核。

        标记含失败样本明细 → 只重审这些样本；否则（旧格式）抽检重审，
        避免全量训练数据过大导致审核长时间占用。
        重试成功 → 清除标记；重试仍失败 → 保留剩余失败样本（下次再试）。
        返回是否执行了重试。
        """
        if not os.path.exists(self._review_retry_flag_path()):
            return False
        failed_items = self._read_failed_review_items()
        if len(failed_items) > _MAX_REVIEW_RETRY_ITEMS:
            logger.warning(
                "上次审核遗留的失败样本过多（%d 条，超过 %d 条），"
                "判定为旧版全量审核中断产物，本次跳过重试并清除标记；"
                "这些样本仍保留在训练库中，后续自动审核只覆盖新增样本",
                len(failed_items), _MAX_REVIEW_RETRY_ITEMS)
            try:
                os.remove(self._review_retry_flag_path())
                logger.info("已清除超大的 AI 审核重试标记")
            except OSError as e:
                logger.warning("清除 AI 审核重试标记失败: %s", e)
            return False
        if failed_items:
            logger.info("检测到上次 AI 审核失败标记，本次同步重试 %d 条失败样本...",
                        len(failed_items))
            self._run_review(
                lambda: self.classifier.review_training_data(
                    target_items=failed_items),
                progress_callback,
                msg=f"AI 审核重试（上次失败 {len(failed_items)} 条）...")
        else:
            logger.info("检测到上次 AI 审核失败标记（无样本明细），"
                        "本次同步先重跑抽检审核...")
            self._run_review(
                lambda: self.classifier.review_training_data(),
                progress_callback,
                msg="AI 审核重试（抽检，上次存在失败批次）...")
        return True

    def _train_similarity_classifier(self, progress_callback=None):
        """扫描 TB 已分类缺陷任务，训练 TF-IDF 相似度分类器。

        首次运行：全量训练（最新 N 条，N 由 max_fetch 配置）。
        后续运行：加载缓存，若超过 7 天则增量学习最新 500 条。
        """
        category_cf_id = self.cf_ids.get("category", "")
        if not category_cf_id:
            logger.info("未检测到缺陷分类字段，跳过 TF-IDF 训练")
            return

        # 获取缺陷类型 ID
        defect_sfc_id = self.teambition.scenariofieldconfig_id
        if not defect_sfc_id:
            defect_sfc_id = self.teambition.get_defect_scenariofieldconfig_id()
        if not defect_sfc_id:
            logger.warning("未检测到缺陷类型 ID，TF-IDF 训练跳过")
            return

        classifier_cfg = self.config.get("classifier", {})
        if "classifier" in classifier_cfg and "similarity" not in classifier_cfg:
            classifier_cfg = classifier_cfg["classifier"]

        # 相似度自动学习开关：关闭时只用本地缓存分类，不做增量/全量扫描
        similarity_enabled = classifier_cfg.get("similarity", {}).get(
            "enabled", True)

        # ── 尝试加载已有缓存 ──
        loaded = self.classifier.load_similarity_model()

        if loaded:
            sim = self.classifier._sim_classifier
            # 上次同步审核存在失败批次 → 本次先重试审核流程
            self._retry_pending_review(progress_callback)
            if not similarity_enabled:
                logger.info("TF-IDF 模型已从缓存加载（%d 条样本），"
                             "关闭自动学习，直接用于分类", sim.sample_count)
                return
            inc_days = classifier_cfg.get("similarity", {}).get(
                "incremental_days", 7)
            if inc_days > 0 and not sim.is_stale(days=inc_days):
                logger.info("TF-IDF 模型已从缓存加载（%d 条样本，未过期），跳过增量学习",
                             sim.sample_count)
                return

            # 增量学习最新 500 条
            logger.info("TF-IDF 缓存已超过 7 天（%d 条样本），开始增量学习最新缺陷...",
                         sim.sample_count)
            if progress_callback:
                progress_callback(0, 0, "TF-IDF 增量学习最新缺陷...")
            samples = self._fetch_defect_samples(
                defect_sfc_id, category_cf_id, limit=500,
                progress_callback=progress_callback)
            if samples:
                logger.info("增量学习: 新增 %d 条样本，重新训练并保存", len(samples))
                if progress_callback:
                    progress_callback(0, 0,
                                      f"增量训练 TF-IDF（新增 {len(samples)} 条）...")
                old_count = self.classifier._sim_classifier.sample_count
                self.classifier._sim_classifier.add_samples(samples)
                self.classifier._sim_classifier.save()
                new_count = self.classifier._sim_classifier.sample_count
                logger.info("TF-IDF 增量学习完成，模型已更新（共 %d 条样本）",
                             new_count)
                # 自动触发的审核只审本次新增样本（全量数据太大，耗时且易超时）
                new_indices = range(old_count, new_count)
                if new_count > old_count:
                    self._run_review(
                        lambda: self.classifier.review_training_data(
                            target_indices=new_indices),
                        progress_callback,
                        msg=f"AI 审核新增训练数据（{new_count - old_count} 条）...")
            else:
                logger.info("增量学习: 未获取到新样本，保持现有模型")
            return

        # ── 无缓存，全量训练 ──
        logger.info("未找到 TF-IDF 缓存，开始扫描 TB 缺陷任务作为训练数据...")
        if progress_callback:
            progress_callback(0, 0, "正在扫描 Teambition 缺陷任务...")

        max_fetch = classifier_cfg.get("similarity", {}).get("max_fetch", 5000)
        samples = self._fetch_defect_samples(
            defect_sfc_id, category_cf_id, limit=max_fetch,
            progress_callback=progress_callback)

        if samples:
            cat_counts: Dict[str, int] = {}
            for _, c in samples:
                cat_counts[c] = cat_counts.get(c, 0) + 1
            top_cats = sorted(cat_counts.items(), key=lambda x: -x[1])[:10]
            top_desc = ", ".join(f"{c}({n})" for c, n in top_cats)
            logger.info("扫描完成: %d 条带分类样本, %d 个分类\n"
                         "  TOP10: %s\n"
                         "  开始训练 TF-IDF 模型...",
                         len(samples), len(cat_counts), top_desc)
            if progress_callback:
                progress_callback(0, 0,
                                  f"训练 TF-IDF 模型（{len(samples)} 条样本）...")
            self.classifier.train_similarity(samples, save=True)
            logger.info("TF-IDF 模型训练并保存完成，分类器就绪")
            # 首次训练数据量大：按分类抽检审核（每类默认最多 3 条）
            self._run_review(
                lambda: self.classifier.review_training_data(),
                progress_callback,
                msg="AI 抽检审核训练数据...")
        else:
            logger.info("TB 缺陷任务中未找到带分类的样本，"
                         "TF-IDF 不可用，将使用 LLM 和规则兜底分类")
            # 模型不可用也要消费重试标记，避免 ai_review_retry.flag 永久残留
            self._retry_pending_review(progress_callback)

    def _get_sn_patterns_path(self, project_id: str) -> str:
        """返回指定项目的 SN patterns 持久化文件路径。"""
        from src.utils import get_app_data_dir
        safe_id = project_id.replace("-", "_") if project_id else "default"
        return os.path.join(get_app_data_dir(), f"sn_patterns_{safe_id}.json")

    def _load_sn_patterns_for_project(self, project_id: str) -> bool:
        """加载指定项目的已保存 SN patterns，返回是否成功。"""
        path = self._get_sn_patterns_path(project_id)
        if os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    patterns = json.load(f)
                if isinstance(patterns, list) and patterns:
                    self._sn_patterns = patterns
                    self._sn_patterns_loaded = True
                    logger.info("SN 格式已加载（项目 %s...）: %d 个模式",
                                project_id[:8], len(patterns))
                    return True
            except Exception as e:
                logger.warning("SN 格式文件加载失败 %s: %s", path, e)
        self._sn_patterns = None
        self._sn_patterns_loaded = False
        return False

    def _save_sn_patterns(self, project_id: str, patterns: list):
        """将 SN patterns 持久化到本地文件。"""
        path = self._get_sn_patterns_path(project_id)
        try:
            with open(path, "w", encoding="utf-8") as f:
                json.dump(patterns, f, ensure_ascii=False, indent=2)
            logger.info("SN 格式已保存（项目 %s...）: %s", project_id[:8], path)
        except Exception as e:
            logger.warning("SN 格式保存失败: %s", e)

    def _learn_sn_patterns(self, progress_callback=None):
        """从 TB 已有缺陷任务的 SN 字段中学习格式模式（按项目隔离）。"""
        if self._sn_patterns_loaded:
            return

        # 无 project_id 时无法按项目隔离，退回到默认模式
        project_id = self._tb_project_id
        if not project_id:
            from src.extractor import DEFAULT_SN_PATTERNS
            self._sn_patterns = DEFAULT_SN_PATTERNS.copy()
            self._sn_patterns_loaded = True
            return

        sn_cf_id = self.cf_ids.get("sn_code", "")
        if not sn_cf_id:
            from src.extractor import DEFAULT_SN_PATTERNS
            self._sn_patterns = DEFAULT_SN_PATTERNS.copy()
            self._sn_patterns_loaded = True
            self._save_sn_patterns(project_id, self._sn_patterns)
            return

        try:
            if progress_callback:
                progress_callback(0, 0, "正在学习 SN 格式...")

            # 获取缺陷类型 ID
            defect_sfc_id = self.teambition.scenariofieldconfig_id
            if not defect_sfc_id:
                defect_sfc_id = self.teambition.get_defect_scenariofieldconfig_id()
            if not defect_sfc_id:
                logger.warning("未检测到缺陷类型 ID，SN 学习跳过")
                from src.extractor import DEFAULT_SN_PATTERNS
                self._sn_patterns = DEFAULT_SN_PATTERNS.copy()
                self._sn_patterns_loaded = True
                self._save_sn_patterns(project_id, self._sn_patterns)
                return

            # 拉取已有缺陷任务列表（query_project_tasks 已按 self.project_id 过滤）
            sn_values = []
            page_token = ""
            task_ids = []
            while True:
                tasks, page_token = self.teambition.query_project_tasks(
                    page_size=200, page_token=page_token,
                    sfc_id=defect_sfc_id)
                if not tasks:
                    break
                for t in tasks:
                    if t.taskId:
                        task_ids.append(t.taskId)
                if not page_token or len(task_ids) >= 500:
                    break

            # 并行拉取详情，提取 SN 字段值
            if task_ids:
                from concurrent.futures import ThreadPoolExecutor, as_completed

                def _fetch_sn(tid):
                    try:
                        data = self.teambition._request(
                            "GET", "/v3/task/query", params={"taskId": tid})
                        result = data.get("result", [])
                        raw = result[0] if isinstance(result, list) and result else (
                            result if isinstance(result, dict) else None)
                        if raw and raw.get("customfields"):
                            for cf in raw["customfields"]:
                                if cf.get("cfId") == sn_cf_id:
                                    val = cf.get("value", [])
                                    if isinstance(val, list) and val:
                                        first = val[0]
                                        sn = first.get("title", "") if isinstance(first, dict) else str(first)
                                        if sn and sn not in ("/", "-", "", "."):
                                            return sn
                                    break
                    except Exception:
                        pass
                    return None

                with ThreadPoolExecutor(max_workers=10) as pool:
                    futures = {pool.submit(_fetch_sn, tid): tid for tid in task_ids}
                    for future in as_completed(futures):
                        sn = future.result()
                        if sn:
                            sn_values.append(sn)

            from src.extractor import learn_sn_patterns
            self._sn_patterns = learn_sn_patterns(sn_values)
            self._sn_patterns_loaded = True
            self._save_sn_patterns(project_id, self._sn_patterns)
            logger.info("SN 格式学习完成: 从 %d 条样本中学到 %d 个模式: %s",
                        len(sn_values), len(self._sn_patterns), self._sn_patterns)
            if progress_callback:
                progress_callback(0, 0, f"SN 格式学习完成 ({len(sn_values)} 条样本)")
        except Exception as e:
            logger.warning("SN 格式学习失败: %s，使用默认模式", e)
            from src.extractor import DEFAULT_SN_PATTERNS
            self._sn_patterns = DEFAULT_SN_PATTERNS.copy()
            self._sn_patterns_loaded = True
            self._save_sn_patterns(project_id, self._sn_patterns)

    def _fetch_defect_samples(self, defect_sfc_id: str,
                               category_cf_id: str, limit: int = 500,
                               progress_callback=None) -> list:
        """从 TB 拉取缺陷任务详情，返回 [(标题, 分类名), ...] 列表"""
        # 惰性导入到函数级（避免顶层拉 sklearn/jieba），不在循环内反复 import
        from src.classifier import SimilarityClassifier

        # 第一步：列表扫描收集任务 ID
        task_ids = []
        page_token = ""
        page_num = 0
        try:
            while True:
                page_num += 1
                tasks, page_token = self.teambition.query_project_tasks(
                    page_size=200, page_token=page_token,
                    sfc_id=defect_sfc_id)
                if not tasks:
                    if not page_token:
                        break
                    logger.warning("列表扫描第 %d 页返回空（有 page_token），继续翻页",
                                    page_num)
                    continue
                for t in tasks:
                    if t.taskId:
                        task_ids.append(t.taskId)
                logger.info("列表扫描第 %d 页: 本页 %d 条, 累计 %d 个缺陷任务 ID",
                             page_num, len(tasks), len(task_ids))
                if not page_token:
                    break
                if len(task_ids) >= limit:
                    break
        except Exception as e:
            logger.warning("列表扫描失败: %s", e)

        task_ids = task_ids[:limit]
        if not task_ids:
            return []

        logger.info("开始并行拉取 %d 条任务详情（10 并发）...", len(task_ids))

        # 第二步：并行拉取详情，提取分类
        samples = []
        fetched = 0
        try:
            from concurrent.futures import ThreadPoolExecutor, as_completed

            def _fetch_raw(tid):
                try:
                    data = self.teambition._request(
                        "GET", "/v3/task/query", params={"taskId": tid})
                    result = data.get("result", [])
                    raw = result[0] if isinstance(result, list) and result else (
                        result if isinstance(result, dict) else None)
                    task = self.teambition._parse_task(raw) if raw else None
                    return task
                except Exception:
                    return None

            with ThreadPoolExecutor(max_workers=10) as pool:
                futures = {pool.submit(_fetch_raw, tid): tid
                           for tid in task_ids}
                for future in as_completed(futures):
                    fetched += 1
                    task = future.result()
                    if not task or not task.customfields:
                        continue
                    for cf in task.customfields:
                        if not isinstance(cf, dict):
                            continue
                        if cf.get("cfId") != category_cf_id:
                            continue
                        val = cf.get("value", [])
                        if isinstance(val, list) and val:
                            first = val[0]
                            cat = first.get("title", "") if isinstance(first, dict) else (
                                str(first) if isinstance(first, str) else "")
                            if cat and task.content:
                                clean_title = SimilarityClassifier._clean_title(
                                    task.content)
                                if len(clean_title) >= 2:
                                    samples.append((clean_title, cat))
                        break

                    if fetched % 200 == 0:
                        logger.info("拉取详情进度: %d/%d, 已收集 %d 条训练样本",
                                     fetched, len(task_ids), len(samples))
                        if progress_callback:
                            progress_callback(
                                fetched, len(task_ids),
                                f"拉取任务详情 {fetched}/{len(task_ids)}，"
                                f"已收集 {len(samples)} 条样本")

        except Exception as e:
            logger.warning("并行拉取详情失败: %s", e)

        return samples

    def _sync_single_bug(self, bug: ZentaoBug,
                         dry_run: bool) -> SyncResult:
        try:
            # VLNS / CPAX 标记去重：标题中包含说明已导入过
            # 禅道：非激活状态直接跳过（激活状态可能还没同步完，走下面去重流程）
            # 外部 TB：标题含 VLNS 说明缺陷已在内部 TB（水洗项目组），直接跳过不管状态
            title_has_vlns = re.search(r'(?:VLNS|CPAX)-\d+', bug.title)
            if title_has_vlns and (self.source_type == "teambition"
                                   or bug.status != "active"):
                # 禅道已解决但 TB 任务仍打开：补同步附件与最新评论后再跳过
                if (self.source_type != "teambition"
                        and bug.status == "resolved"
                        and self._sync_resolved_bug_if_task_open(bug, dry_run)):
                    return SyncResult(bug.id, SyncAction.SKIPPED_DEDUP,
                                      "", "已解决，TB任务仍打开：已补同步附件/评论")
                if self.sync_closed_status and self.source_type != "teambition":
                    logger.debug("[关闭同步-跳过] Bug#%d 标题含 VLNS/CPAX（由关闭同步处理）",
                                 bug.id)
                else:
                    logger.info("[跳过-已导入] Bug#%s 标题含 VLNS/CPAX 标记: %s",
                                bug.task_id or bug.id, bug.title)
                return SyncResult(bug.id, SyncAction.SKIPPED_DEDUP,
                                  "", "标题含VLNS/CPAX，已导入过")

            # VLNS/CPAX 评论检测：评论中有引用说明已有 TB 任务
            vlns_in_comments = self.source.extract_vlns_numbers(bug.id)
            if vlns_in_comments and (self.source_type == "teambition"
                                     or bug.status != "active"):
                if self.sync_closed_status and self.source_type != "teambition":
                    logger.debug("[关闭同步-跳过] Bug#%d 评论含 VLNS/CPAX（由关闭同步处理）: %s",
                                 bug.id, vlns_in_comments)
                else:
                    logger.info("[跳过-评论含VLNS] Bug#%s 评论含 VLNS/CPAX 编号: %s",
                                bug.task_id or bug.id, vlns_in_comments)
                return SyncResult(bug.id, SyncAction.SKIPPED_DEDUP,
                                  "", f"评论含VLNS/CPAX编号: {vlns_in_comments}")

            # 去重检查：TB 搜索（一次 API 调用）
            existing = self._find_existing_task(bug)
            if existing:
                # 检查是否需要重新激活：禅道 Bug 激活但 TB 任务已关闭
                if self.reactivate_closed and self._should_reactivate(bug, existing):
                    return self._reactivate_task(bug, existing, dry_run)
                # 已存在任务补齐缺失的附件/评论媒体（不重复发文字评论）
                added = 0
                try:
                    added = self._backfill_existing_task_media(
                        bug, existing, dry_run)
                except Exception as e:
                    logger.warning("[补附件] Bug#%d 失败: %s", bug.id, e)
                # 打印双方状态对比
                tb_status_name = self._get_taskflow_status_name(existing.status)
                logger.info("[跳过-重复] Bug#%d (禅道=%s, TB=%s) 已存在: %s",
                            bug.id, bug.status, tb_status_name,
                            existing.content)
                detail = "已存在"
                if added:
                    detail += f"（补齐附件 {added} 个）"
                return SyncResult(bug.id, SyncAction.SKIPPED_DEDUP,
                                  existing.taskId, detail)

            # 获取完整详情（试运行跳过备注媒体收集，省 Selenium 开销）
            try:
                full_bug = self.source.fetch_bug_detail(
                    bug.id, include_media=not dry_run)
            except TypeError:
                # 旧签名兼容（如禅道 adapter 未实现 include_media）
                full_bug = self.source.fetch_bug_detail(bug.id)

            # module_filter 检查：批量API不返回moduleName。
            # 若 run() 已用模块API预过滤（_module_id_set 是 set），此处可跳过；
            # _module_id_set 为 None（API不可用）或该 bug 来源产品解析失败
            # （_module_unverified）时回退逐条比对（支持逗号分隔多值）
            if self.module_filter and (
                    getattr(self, "_module_id_set", None) is None
                    or getattr(bug, "_module_unverified", False)):
                parts = [p.strip() for p in
                         self.module_filter.replace("，", ",").split(",")
                         if p.strip()]
                id_match = any(p.isdigit() and str(full_bug.module) == p
                               for p in parts)
                name_match = any(p in (full_bug.moduleName or "")
                                 for p in parts)
                if not id_match and not name_match:
                    logger.info("[跳过-模块过滤] Bug#%d 模块 '%s'(ID=%s) 不匹配 '%s'",
                                bug.id, full_bug.moduleName, full_bug.module,
                                self.module_filter)
                    return SyncResult(bug.id, SyncAction.SKIPPED_FILTERED, "",
                                      f"模块过滤: {full_bug.moduleName}")

            # 构建字段
            title = self._build_teambition_title(full_bug)
            note = self._build_note(full_bug)
            tb_severity = self._map_severity(full_bug.severity)
            executor = self._specified_executor_id or self._map_assignee(full_bug.assignedTo)
            if self.classifier:
                category = self.classifier.classify(
                    bug_title=full_bug.title,
                    bug_steps=full_bug.steps[:500] if full_bug.steps else "",
                    bug_type=full_bug.type,
                    assigned_to=full_bug.assignedTo,
                    rule_fallback_fn=self._map_type_to_category,
                )
            else:
                category = self._map_type_to_category(full_bug.type, full_bug.assignedTo)
            customfields = self._build_customfields(full_bug, tb_severity, category)

            if dry_run:
                logger.info("[试运行] 将创建: %s (严重程度=%s, 分类=%s)",
                            title, tb_severity, category)
                return SyncResult(bug.id, SyncAction.CREATED, "",
                                  f"试运行: {title}")

            # 创建 Teambition 任务
            task_id, task_identifier = self.teambition.create_task(
                content=title,
                note=note,
                executor_id=executor,
                customfields=customfields,
                involve_member_ids=self._participant_ids or None,
            )

            # 双向标注：回写源平台（禅道写标题，外部 TB 先标题后评论）。
            # 编号获取失败时 task_identifier 会是任务 UUID（24位hex）——
            # 此时跳过标题回写，避免把无意义的 UUID 写进源平台标题
            display_id = task_identifier or task_id
            if _is_uuid(display_id):
                logger.warning(
                    "Bug#%d → TB %s 编号获取失败，跳过标题回写（后续同步可补）",
                    full_bug.id, display_id)
            else:
                new_title = self._build_zentao_title(full_bug.title, display_id)
                try:
                    self.source.update_bug_title(full_bug.id, new_title)
                except Exception as e:
                    logger.warning("回写失败: Bug#%d - %s", full_bug.id, e)

            # 同步评论 + 附件（评论媒体走附件统一通道，按 file_id 去重）
            try:
                processed_comments, comment_file_ids = self._parse_bug_comments(
                    full_bug
                )
            except Exception as e:
                logger.warning("解析评论失败: Bug#%d - %s", full_bug.id, e)
                processed_comments, comment_file_ids = [], {}

            if self.sync_attachments or comment_file_ids:
                uploaded = self._sync_attachments(
                    full_bug, task_id,
                    comment_file_ids=comment_file_ids
                )
            else:
                uploaded = {}

            if processed_comments:
                try:
                    self._submit_bug_comments(
                        task_id, processed_comments, uploaded
                    )
                except Exception as e:
                    logger.warning("提交评论失败: Bug#%d - %s", full_bug.id, e)

            # AI 日志分析（可选，失败不影响同步）
            if self.ai_analysis_enabled and self.log_analyzer:
                try:
                    data = self.teambition._request(
                        "GET", "/v3/task/query", params={"taskId": task_id}
                    )
                    result = data.get("result", [])
                    raw = result[0] if isinstance(result, list) and result else (
                        result if isinstance(result, dict) else None)
                    if raw:
                        task_obj = self.teambition._parse_task(raw)
                        self.log_analyzer.analyze_and_comment(
                            task_obj, task_raw=raw,
                            fw_hint=full_bug.openedBuild or "",
                        )
                except Exception as e:
                    logger.warning("AI 分析失败: Bug#%d → TB %s - %s", full_bug.id, task_id, e)

            logger.info("[已同步] Bug#%d → TB %s (%s)", full_bug.id, task_identifier or task_id, task_id)
            return SyncResult(bug.id, SyncAction.CREATED, task_id,
                              f"同步成功 → {task_identifier or task_id}")

        except Exception as e:
            logger.error("[错误] 同步 Bug#%d 失败: %s", bug.id, e,
                         exc_info=True)
            return SyncResult(bug.id, SyncAction.ERROR, "", str(e))

    # ── 状态同步 ──────────────────────────────────────

    def _init_taskflow_status_map(self):
        """初始化 TB 任务流状态映射，识别关闭状态、待回归状态和重新打开状态"""
        status_map = self.teambition.get_taskflow_status_map()
        if not status_map:
            return
        # 识别关闭类状态（供 reactivate 判断用，包含待回归/待复现）
        closed_keywords = ("关闭", "已完成", "已取消", "待回归", "待复现", "closed")
        # 仅真正的关闭终态（用于 close_task 目标）
        close_target_kw = ("关闭", "已完成")
        # 待回归/待复现是可被同步关闭的中间态
        regression_kw = ("待回归", "待复现")
        for sid, sname in status_map.items():
            name_lower = sname.lower()
            if any(kw in name_lower for kw in closed_keywords):
                self._closed_status_ids.add(sid)
            if any(kw in name_lower for kw in close_target_kw):
                if not self._close_target_id:
                    self._close_target_id = sid
            if any(kw in name_lower for kw in regression_kw):
                self._pending_regression_ids.add(sid)
        # 如果没找到"关闭"/"已完成"，退而求其次用任意一个关闭类状态
        if not self._close_target_id and self._closed_status_ids:
            self._close_target_id = next(iter(self._closed_status_ids))
        # 识别重新打开状态
        reopen_keywords = ("重新打开", "reopen")
        pending_keywords = ("待处理", "进行中", "未开始", "pending", "in_progress", "todo")
        for sid, sname in status_map.items():
            name_lower = sname.lower()
            if any(kw in name_lower for kw in reopen_keywords):
                self._reopen_status_id = sid
                break
        if not self._reopen_status_id:
            for sid, sname in status_map.items():
                name_lower = sname.lower()
                if any(kw in name_lower for kw in pending_keywords):
                    self._reopen_status_id = sid
                    break
        if self._closed_status_ids:
            closed_names = [status_map[sid] for sid in self._closed_status_ids
                            if sid in status_map]
            logger.info("关闭类状态: %s", ", ".join(closed_names))
        if self._pending_regression_ids:
            regression_names = [status_map[sid] for sid in self._pending_regression_ids
                                if sid in status_map]
            logger.info("待回归状态: %s", ", ".join(regression_names))
        if self._close_target_id:
            logger.info("关闭目标状态: %s",
                        status_map.get(self._close_target_id, self._close_target_id))
        if self._reopen_status_id:
            logger.info("重新打开目标状态: %s",
                        status_map.get(self._reopen_status_id, self._reopen_status_id))

    def _find_task_pending_status(self, task_id: str) -> str:
        """Sfc不匹配时，获取任务自身工作流中的待处理状态ID"""
        try:
            task = self.teambition.get_task(task_id)
            if not task:
                return ""
            # 从 taskflowId 找到对应工作流，查询其状态列表
            taskflow_id = getattr(task, 'taskflowId', '')
            if not taskflow_id:
                return ""
            statuses = self.teambition.get_taskflow_statuses(taskflow_id)
            pending_kw = ("待处理", "进行中", "未开始", "pending", "in_progress",
                         "todo", "重新打开", "reopen")
            for sid, sname in statuses.items():
                if any(kw in sname.lower() for kw in pending_kw):
                    logger.info("任务 %s 工作流待处理状态: %s (%s)",
                                task_id[:16], sname, sid[:8])
                    return sid
        except Exception as e:
            logger.debug("查询任务工作流失败: %s", e)
        return ""

    def _find_task_close_status(self, task_id: str,
                                 taskflow_id: str = "") -> str:
        """Sfc不匹配时，获取任务自身工作流中的关闭状态ID。
        若传入taskflow_id则直接使用；为空则遍历项目所有工作流找包含'关闭'的状态。"""
        try:
            if taskflow_id:
                statuses = self.teambition.get_taskflow_statuses(taskflow_id)
                for sid, sname in statuses.items():
                    if "关闭" in sname:
                        logger.info("任务 %s 工作流关闭状态: %s (%s)",
                                    task_id[:16], sname, sid[:8])
                        return sid
            # taskflowId为空时，尝试项目默认状态中所有包含"关闭"的
            status_map = self.teambition.get_taskflow_status_map()
            for sid, sname in status_map.items():
                if "关闭" in sname and sid != self._close_target_id:
                    logger.info("任务 %s 尝试替代关闭状态: %s (%s)",
                                task_id[:16], sname, sid[:8])
                    return sid
            logger.info("任务 %s 工作流无关闭状态", task_id[:16])
        except Exception as e:
            logger.debug("查询任务工作流关闭状态失败: %s", e)
        return ""

    def _get_taskflow_status_name(self, status_id: str) -> str:
        """根据 taskflowstatusId 获取状态名称，用于日志"""
        if not status_id:
            return "无状态"
        status_map = getattr(self.teambition, '_taskflow_status_map', None)
        if status_map and status_id in status_map:
            return status_map[status_id]
        return status_id[:8]

    def _should_reactivate(self, bug: ZentaoBug, existing_task) -> bool:
        """判断是否需要重新激活：禅道 Bug 激活且 TB 任务处于关闭状态"""
        # 禅道状态不是 active 则无需重新激活
        if bug.status != "active":
            return False
        # 没有识别到关闭状态列表，无法判断
        if not self._closed_status_ids:
            return False
        return existing_task.status in self._closed_status_ids

    def _reactivate_task(self, bug: ZentaoBug, existing_task,
                         dry_run: bool) -> SyncResult:
        """重新打开 TB 任务，同步最新评论和附件"""
        task_id = existing_task.taskId
        if dry_run:
            logger.info("[试运行] 将重新激活: Bug#%d → TB %s",
                        bug.id, task_id)
            return SyncResult(bug.id, SyncAction.REACTIVATED, task_id,
                              "试运行: 重新激活")

        # 1. 重新打开 TB 任务
        reopened = False
        if self._reopen_status_id:
            try:
                self.teambition.update_task_status(task_id, self._reopen_status_id)
                logger.info("[重新激活] Bug#%d → TB 任务 %s 已重新打开",
                            bug.id, task_id)
                reopened = True
            except Exception as e:
                err_msg = str(e)
                if "Sfc not match" in err_msg or "10060" in err_msg:
                    retry_id = self._find_task_pending_status(task_id)
                    if retry_id:
                        try:
                            self.teambition.update_task_status(task_id, retry_id)
                            logger.info("[重新激活] Bug#%d → TB %s (按任务工作流)",
                                        bug.id, task_id)
                            reopened = True
                        except Exception as e2:
                            logger.warning("Sfc重试失败: %s", e2)
                    else:
                        logger.info("任务 %s 工作流无待处理状态", task_id[:16])
                else:
                    logger.warning("重新打开 TB 任务 %s 失败: %s", task_id, e)
        else:
            logger.warning("未找到重新打开状态，仅同步评论和附件")

        # 2. 添加重新激活评论
        reactivation_comment = (
            f"【禅道重新激活】Bug#{bug.id} 在禅道中已被重新激活，"
            f"当前指派: {bug.assignedTo or '未知'}"
        )
        try:
            self.teambition.add_task_comment(task_id, reactivation_comment)
        except Exception as e:
            logger.warning("添加重新激活评论失败: %s", e)

        # 3. 获取完整详情，同步最新的评论和附件
        full_bug = self.source.fetch_bug_detail(bug.id)

        # 4. 更新执行人为禅道当前指派人
        if full_bug.assignedTo or self._specified_executor_id:
            try:
                executor = self._specified_executor_id or self._map_assignee(full_bug.assignedTo)
                if executor:
                    self.teambition.update_task_executor(task_id, executor)
                    logger.info("[重新激活] Bug#%d 执行人已更新为 %s (%s)",
                                full_bug.id, full_bug.assignedTo, executor[:8])
            except Exception as e:
                logger.warning("更新执行人失败: Bug#%d - %s", full_bug.id, e)

        # 同步评论（只同步 TB 任务最后更新时间之后的新评论）+ 附件
        cutoff = existing_task.updated
        try:
            processed_comments, comment_file_ids = self._parse_bug_comments(
                full_bug, cutoff_time=cutoff
            )
        except Exception as e:
            logger.warning("解析评论失败: Bug#%d - %s", full_bug.id, e)
            processed_comments, comment_file_ids = [], {}

        # 同步附件（只上传新增的，跳过已有的）
        if self.sync_attachments or comment_file_ids:
            existing_filenames = self._get_existing_task_filenames(task_id)
            uploaded = self._sync_attachments(
                full_bug, task_id,
                existing_filenames=existing_filenames,
                comment_file_ids=comment_file_ids
            )
        else:
            uploaded = {}

        if processed_comments:
            try:
                self._submit_bug_comments(
                    task_id, processed_comments, uploaded, cutoff_time=cutoff
                )
            except Exception as e:
                logger.warning("提交评论失败: Bug#%d - %s", full_bug.id, e)

        # AI 日志分析（可选，失败不影响同步）
        if self.ai_analysis_enabled and self.log_analyzer:
            try:
                data = self.teambition._request(
                    "GET", "/v3/task/query", params={"taskId": task_id}
                )
                result = data.get("result", [])
                raw = result[0] if isinstance(result, list) and result else (
                    result if isinstance(result, dict) else None)
                if raw:
                    task_obj = self.teambition._parse_task(raw)
                    self.log_analyzer.analyze_and_comment(
                        task_obj, task_raw=raw,
                        fw_hint=full_bug.openedBuild or "",
                    )
            except Exception as e:
                logger.warning("AI 分析失败: Bug#%d → TB %s - %s", full_bug.id, task_id, e)

        logger.info("[已重新激活] Bug#%d → TB %s", full_bug.id, task_id)
        return SyncResult(bug.id, SyncAction.REACTIVATED, task_id,
                          f"重新激活成功 → {task_id}")

    def _should_close_task(self, bug, task, taskflow_id: str = "",
                           sfc_id: str = "") -> bool:
        """判断是否需要同步关闭：源缺陷已关闭且 TB 任务处于待回归状态"""
        # 关闭状态：禅道 "closed"，外部 TB "关闭"
        if getattr(self, "source_type", "zentao") == "teambition":
            closed_status = "关闭"
        else:
            closed_status = "closed"
        if bug.status != closed_status:
            return False
        if not self._close_target_id:
            return False
        # 优先用ID匹配（项目默认taskflow）
        if task.status in self._pending_regression_ids:
            return True
        # 状态ID不在默认映射中，可能是其他taskflow，按状态名称匹配
        status_name = self._get_taskflow_status_name(task.status)
        if "待回归" in status_name or "待复现" in status_name:
            return True
        # 通过taskflow_id查询真实状态名
        if taskflow_id:
            try:
                statuses = self.teambition.get_taskflow_statuses(taskflow_id)
                real_name = statuses.get(task.status, "")
                if "待回归" in real_name or "待复现" in real_name:
                    return True
            except Exception as e:
                logger.warning(
                    "查询任务流状态失败，无法确认是否待回归: "
                    "Bug#%s task=%s status=%s: %s",
                    bug.id, getattr(task, "id", ""),
                    getattr(task, "status", ""), e)
        # taskflow_id为空时，尝试通过sfcId推断（仅当状态ID完全未知时）
        if not taskflow_id and sfc_id and self._pending_regression_ids:
            # 尝试查询该sfc对应taskflow的状态
            try:
                # sfcId就是taskflowId的情景（部分TB版本）
                statuses = self.teambition.get_taskflow_statuses(sfc_id)
                if statuses:
                    real_name = statuses.get(task.status, "")
                    if "待回归" in real_name or "待复现" in real_name:
                        return True
            except Exception as e:
                logger.warning(
                    "通过 sfcId 查询任务流状态失败: Bug#%s sfc=%s "
                    "status=%s: %s",
                    bug.id, sfc_id, getattr(task, "status", ""), e)
        return False

    def _close_task_by_id(self, bug, task_id: str, dry_run: bool,
                          taskflow_id: str = "") -> bool:
        """关闭 TB 任务（禅道已关闭 + TB 待回归 → TB 关闭）。

        返回是否真正关闭成功；失败时不写"已关闭"评论、调用方不计入成功数。
        """
        if dry_run:
            logger.info("[关闭同步] 试运行: Bug#%d → TB %s (待回归→关闭)",
                        bug.id, task_id)
            return True
        closed = False
        try:
            self.teambition.update_task_status(task_id, self._close_target_id)
            logger.info("[关闭同步] Bug#%d → TB 任务 %s 已关闭", bug.id, task_id)
            closed = True
        except Exception as e:
            err_msg = str(e)
            if "Sfc not match" in err_msg or "10060" in err_msg:
                fallback_id = self._find_task_close_status(task_id, taskflow_id)
                if fallback_id:
                    try:
                        self.teambition.update_task_status(task_id, fallback_id)
                        logger.info("[关闭同步] Bug#%d → TB %s (按任务工作流)",
                                    bug.id, task_id)
                        closed = True
                    except Exception as e2:
                        logger.warning("Sfc关闭重试失败: %s", e2)
                else:
                    logger.warning("任务 %s 工作流无关闭状态", task_id[:16])
            else:
                logger.warning("关闭 TB 任务 %s 失败: %s", task_id, e)
        if not closed:
            logger.error("[关闭同步] Bug#%d TB 任务 %s 未能关闭，跳过评论与计数",
                         bug.id, str(task_id)[:16])
            return False
        try:
            self.teambition.add_task_comment(
                task_id,
                f"【禅道已关闭】Bug#{bug.id} 在禅道中已关闭，TB 任务同步关闭"
            )
        except Exception as e:
            logger.warning("添加关闭评论失败: %s", e)
        return True

    def _verify_unverified_closed_bugs(self, bugs, failed_pids, mf_list):
        """模块解析失败产品的关闭同步兜底：逐条取详情按 moduleName/module
        比对（语义同主同步的逐条回退）。详情获取失败保守跳过——不关闭
        未经模块验证的任务。"""
        out = []
        for b in bugs:
            if getattr(b, "_src_pid", None) not in failed_pids:
                out.append(b)
                continue
            try:
                full = self.source.fetch_bug_detail(b.id)
            except Exception as e:
                logger.warning("[关闭同步] Bug#%s 详情获取失败，跳过: %s",
                               b.id, e)
                continue
            id_match = any(p.isdigit() and str(full.module) == p
                           for p in mf_list)
            name_match = any(p in (full.moduleName or "") for p in mf_list)
            if id_match or name_match:
                out.append(b)
            else:
                logger.info("[关闭同步] Bug#%s 模块 '%s' 不匹配 '%s'，跳过",
                            b.id, full.moduleName, self.module_filter)
        return out

    def _configure_permission_operator(self):
        """配置 TB 权限兜底操作人（默认邢宏普）。"""
        tb_cfg = self.config.get("teambition", {})
        name = str(tb_cfg.get("permission_operator_name") or "邢宏普").strip()
        if not name:
            return
        try:
            uid = self.teambition.search_member(name)
        except Exception as e:
            logger.warning("解析 TB 权限兜底操作人失败: %s", e)
            return
        if uid:
            self.teambition.permission_fallback_operator = uid
            logger.info("TB 权限兜底操作人: %s (%s)", name, uid[:8])
        else:
            logger.warning("未找到 TB 权限兜底操作人: %s", name)

    def _run_close_sync_phase(self, stats: SyncStats, dry_run: bool,
                               progress_callback=None):
        """关闭同步阶段：独立查询已关闭的禅道Bug（不走指派人筛选），
        找到VLNS/CPAX对应的TB任务，若TB处于待回归状态则关闭。"""
        if not self.sync_closed_status:
            return

        # 独立查询已关闭的Bug，不传 assigned_to（忽略指派人筛选）
        filters = self._get_source_filters()
        # 外部 TB 源：用项目 ID + 状态名"关闭"；禅道源：用产品 ID + "closed"，
        # 未配置产品时回退项目维度（fetch_bugs 支持项目路径）
        if self.source_type == "teambition":
            from src.utils import _as_str_list
            pids = _as_str_list(filters.get("project_ids")
                                or filters.get("project_id")
                                or self.config.get("teambition_source", {}).get("project_id")
                                or getattr(self.source, "project_id", ""))
            closed_statuses = ["关闭"]
            server_status = "all"  # 拉已完成缺陷（isDone=True，状态"关闭"）
            by_project = True
        else:
            pids = filters.get("product_ids") or [
                int(x) for x in [filters.get("product_id"), filters.get("product")]
                if x not in (None, "") and str(x).isdigit()
            ] or []
            if not pids:
                # 仅配置项目ID（无产品）→ 按项目维度查询已关闭缺陷
                from src.utils import _as_int_list
                pids = _as_int_list(filters.get("project_ids")
                                    or filters.get("project_id"))
                by_project = bool(pids)
            else:
                by_project = False
            closed_statuses = ["closed"]
            server_status = "all"
        if not pids:
            logger.warning("[关闭同步] 未配置产品/项目ID，跳过")
            return
        logger.info("[关闭同步] 查询ID=%s, status=%s", pids, closed_statuses)
        closed_bugs = []
        for pid in pids:
            try:
                if self.source_type == "teambition" or by_project:
                    batch = self.source.fetch_all_bugs(
                        product_id=None,
                        project_id=pid,
                        statuses=closed_statuses,
                        date_from=filters.get("date_from"),
                        date_to=filters.get("date_to"),
                        assigned_to=None,
                        server_status=server_status,
                    )
                else:
                    batch = self.source.fetch_all_bugs(
                        product_id=pid,
                        project_id=None,
                        statuses=closed_statuses,
                        date_from=filters.get("date_from"),
                        date_to=filters.get("date_to"),
                        assigned_to=None,
                        server_status=server_status,
                    )
            except Exception as e:
                logger.error("[关闭同步] 拉取失败 (ID=%s): %s", pid, e)
                continue
            for b in batch:
                b._src_pid = pid  # 供模块解析部分失败时保留其缺陷
            closed_bugs.extend(batch)
        # 保序去重
        seen = set()
        dedup = []
        for b in closed_bugs:
            if b.id not in seen:
                seen.add(b.id)
                dedup.append(b)
        closed_bugs = dedup
        if not closed_bugs:
            logger.info("[关闭同步] 无已关闭的 Bug")
            return

        # 应用模块过滤（与主同步一致，支持逗号分隔多值）
        if self.module_filter:
            from src.utils import resolve_module_filter_ids
            mf_list = [x.strip() for x in
                       self.module_filter.replace("，", ",").split(",")
                       if x.strip()]
            if mf_list:
                # 外部TB无模块概念，跳过解析（不匹配任何模块）
                if self.source_type != "teambition":
                    combined, api_ok, failed_pids = resolve_module_filter_ids(
                        self.source, [int(p) for p in pids], self.module_filter)
                else:
                    combined, api_ok, failed_pids = set(), False, set()
                if api_ok:
                    if failed_pids:
                        # 与主同步一致：解析失败产品的已关闭缺陷保留，
                        # 改为逐条取详情比对（关闭是写操作，宁多取详情验证）
                        logger.warning(
                            "[关闭同步] 产品 %s 模块解析失败，其缺陷保留并逐条比对",
                            ",".join(str(p) for p in sorted(failed_pids)))
                        closed_bugs = [
                            b for b in closed_bugs
                            if str(b.module) in combined
                            or getattr(b, "_src_pid", None) in failed_pids]
                        closed_bugs = self._verify_unverified_closed_bugs(
                            closed_bugs, failed_pids, mf_list)
                    else:
                        closed_bugs = [b for b in closed_bugs
                                       if str(b.module) in combined]
                    logger.info("[关闭同步] 模块 '%s' 命中 %d 个ID，过滤后 %d 条",
                                self.module_filter, len(combined), len(closed_bugs))
                else:
                    # 树不可用：数字值精确匹配兜底
                    exact = {mf for mf in mf_list if mf.isdigit()}
                    if exact:
                        closed_bugs = [b for b in closed_bugs
                                       if str(b.module) in exact]
                        logger.info("[关闭同步] 模块ID '%s' 精确匹配后 %d 条",
                                    ",".join(sorted(exact)), len(closed_bugs))
            if not closed_bugs:
                logger.info("[关闭同步] 模块过滤后无 Bug")
                return

        # 预筛选：仅保留标题含 VLNS/CPAX 的 Bug（被双向标注过的才是同步过的）
        # 外部 TB 源：用专属 task_id 标签，缺陷标题不一定含 VLNS，跳过此预筛选
        if self.source_type != "teambition":
            _before_filter = len(closed_bugs)
            closed_bugs = [b for b in closed_bugs
                           if re.search(r'(VLNS|CPAX)-\d+', b.title)]
            _skipped_no_vlns = _before_filter - len(closed_bugs)
            if _skipped_no_vlns:
                logger.info("[关闭同步] 跳过 %d 条无 VLNS/CPAX 标记的 Bug（未同步过），"
                            "剩余 %d 条", _skipped_no_vlns, len(closed_bugs))
            if not closed_bugs:
                logger.info("[关闭同步] VLNS/CPAX 预筛选后无 Bug")
                return

        close_total = len(closed_bugs)
        close_skipped_no_match = 0
        close_skipped_not_regression = 0  # 找到TB任务但非待回归
        close_failed = 0  # 找到TB任务但关闭 API 失败
        logger.info("[关闭同步] 查询到 %d 条已关闭 Bug，检查TB任务状态...",
                     close_total)

        import time as _time
        _t0 = _time.time()

        for idx, bug in enumerate(closed_bugs):
            if idx > 0 and idx % 20 == 0:
                _elapsed = _time.time() - _t0
                logger.info("[关闭同步] 进度: %d/%d (%.1fs)",
                             idx, close_total, _elapsed)
            if progress_callback:
                progress_callback(idx, close_total,
                                  f"[关闭同步] {idx}/{close_total} Bug#{bug.id}")

            found_task = False
            if self.source_type == "teambition":
                # 外部 TB：优先标题 VLNS，标题获取不到再从评论提取
                identifiers = set()
                for m in re.finditer(r'(VLNS|CPAX)-(\d+)', bug.title):
                    identifiers.add(f"{m.group(1)}-{m.group(2)}")
                if not identifiers:
                    try:
                        vlns_in_comments = self.source.extract_vlns_numbers(bug.id)
                    except Exception as e:
                        logger.warning(
                            "[关闭同步] Bug#%d 提取评论中的 VLNS/CPAX 失败：%s",
                            bug.id, e)
                        vlns_in_comments = []
                    for num in vlns_in_comments:
                        for prefix in ("VLNS", "CPAX"):
                            identifiers.add(f"{prefix}-{num}")
                for identifier in identifiers:
                    try:
                        task = self.teambition.get_task_by_identifier(identifier)
                    except Exception as e:
                        logger.warning(
                            "[关闭同步] 查询任务 %s 失败，跳过：%s",
                            identifier, e)
                        continue
                    if not task:
                        continue
                    if not self._match_project(task, self.project_name):
                        logger.warning("[关闭同步] %s 命中非目标所属项目任务，跳过",
                                       identifier)
                        continue
                    found_task = True
                    tfid = getattr(task, 'taskflowId', '')
                    if self._should_close_task(bug, task, tfid):
                        if self._close_task_by_id(bug, task.taskId,
                                                  dry_run, tfid):
                            stats.closed_synced += 1
                        else:
                            close_failed += 1
                        break
                    else:
                        close_skipped_not_regression += 1
                        tb_status_name = self._get_taskflow_status_name(task.status)
                        logger.debug("[关闭同步] Bug#%s TB %s 状态=%s，无需关闭",
                                     bug.task_id or bug.id, identifier, tb_status_name)
            else:
                # 禅道：优先标题 VLNS，标题获取不到再从评论/历史提取
                identifiers = set()
                for m in re.finditer(r'(VLNS|CPAX)-(\d+)', bug.title):
                    identifiers.add(f"{m.group(1)}-{m.group(2)}")
                if not identifiers:
                    try:
                        vlns_in_comments = self.source.extract_vlns_numbers(bug.id)
                    except Exception:
                        vlns_in_comments = []
                    for num in vlns_in_comments:
                        for prefix in ("VLNS", "CPAX"):
                            identifiers.add(f"{prefix}-{num}")

                if identifiers:
                    for identifier in identifiers:
                        try:
                            task = self.teambition.get_task_by_identifier(identifier)
                        except Exception:
                            continue
                        if not task:
                            continue
                        found_task = True
                        tfid = getattr(task, 'taskflowId', '')
                        if self._should_close_task(bug, task, tfid):
                            if self._close_task_by_id(bug, task.taskId,
                                                      dry_run, tfid):
                                stats.closed_synced += 1
                            else:
                                close_failed += 1
                            break
                        else:
                            close_skipped_not_regression += 1
                            tb_status_name = self._get_taskflow_status_name(task.status)
                            logger.debug("[关闭同步] Bug#%d TB %s 状态=%s，无需关闭",
                                         bug.id, identifier, tb_status_name)
                # VLNS路径没找到时，回退到禅道{id}/#{id}搜索
                if not found_task:
                    for tag in (f"禅道{bug.id}", f"#{bug.id}"):
                        try:
                            tasks = self.teambition.search_tasks(tag)
                        except Exception:
                            continue
                        for task in tasks:
                            # 与主同步 Tier1.1 同样的三重校验，防止关闭到无关任务
                            if getattr(task, 'isArchived', False):
                                continue
                            if not self._match_project(task, self.project_name):
                                continue
                            if not self._task_title_contains_zentao_id(task, bug.id):
                                continue
                            found_task = True
                            tfid = getattr(task, 'taskflowId', '')
                            if self._should_close_task(bug, task, tfid):
                                if self._close_task_by_id(bug, task.taskId,
                                                          dry_run, tfid):
                                    stats.closed_synced += 1
                                else:
                                    close_failed += 1
                            else:
                                close_skipped_not_regression += 1
                                tb_status_name = self._get_taskflow_status_name(task.status)
                                logger.debug("[关闭同步] Bug#%d TB %s 状态=%s，无需关闭",
                                             bug.id, task.taskId[:16], tb_status_name)
                            break
                        if found_task:
                            break
            if not found_task:
                close_skipped_no_match += 1

        _elapsed = _time.time() - _t0
        logger.info("[关闭同步] 完成: %d 条, 关闭 %d 条, 关闭失败 %d 条, "
                     "未匹配 %d 条, 非待回归 %d 条, 耗时 %.1fs",
                     close_total, stats.closed_synced, close_failed,
                     close_skipped_no_match, close_skipped_not_regression,
                     _elapsed)

        # 钉钉通知：关闭同步结果
        if self.dingtalk_bot and stats.closed_synced > 0:
            try:
                source_name = {"zentao": "禅道", "jira": "Jira",
                               "teambition": "外部TB"}.get(
                    getattr(self, "source_type", "zentao"), "禅道")
                lines = [
                    "## 智能缺陷管理平台 关闭同步结果",
                    "",
                    "| 指标 | 数值 |",
                    "| --- | --- |",
                    f"| 源平台 | {source_name} |",
                ]
                if self.project_name:
                    lines.append(f"| TB所属项目 | {self.project_name} |")
                lines.extend([
                    f"| 已关闭Bug总数 | {close_total} 条 |",
                    f"| 成功关闭TB任务 | {stats.closed_synced} 条 |",
                    f"| 未找到对应TB任务 | {close_skipped_no_match} 条 |",
                    f"| 其他跳过(非待回归等) | {close_total - stats.closed_synced - close_skipped_no_match} 条 |",
                ])
                if dry_run:
                    lines.append("")
                    lines.append("> 本次为试运行，未实际关闭任何任务")
                self.dingtalk_bot.send_markdown(
                    "智能缺陷管理平台 关闭同步结果",
                    "\n".join(lines),
                )
            except Exception as e:
                logger.warning("关闭同步钉钉通知发送失败: %s", e)

    # ── 去重 ──────────────────────────────────────────

    # 匹配 TB 标题中的禅道 ID 标签变体：
    #   【禅道60365】             标准格式
    #   【禅道60365、60357、…】   多 ID 合并格式
    #   【禅道YX+58926】          带项目前缀格式（ASCII 或中文都可，回溯保证 ID 捕获正确）
    #   #5555                    # 号前缀
    #   【#5555】                 # 号前缀带方括号
    _ZENTAO_TAG_RE = re.compile(
        r'(?:【禅道'                        # 开头：【禅道
        r'(?:[\w+]*\+)?'                   # 可选前缀如 YX+/产品+
        r'(\d+(?:[、,，]\s*\d+)*)'         # 第一个 ID 及后续逗号分隔的 ID
        r'】'                              # 结尾：】
        r'|'                               # 或
        r'#(\d+)'                          # # 号前缀 #5555
        r'|'                               # 或
        r'(?:^|[\s【\(])禅道(\d+)'         # 无方括号: 禅道6370（行首/空格/方括号后）
        r')'
    )

    @staticmethod
    def _task_title_contains_zentao_id(task: 'TeambitionTask',
                                       bug_id: int) -> bool:
        """检查 TB 任务的标题和备注中是否包含指定禅道 Bug ID。

        同时扫描 task.content（标题）和 task.note（备注），匹配任意一处即返回 True。
        """
        tag_re = SyncEngine._ZENTAO_TAG_RE
        title = getattr(task, 'content', '') or ''
        note = getattr(task, 'note', '') or ''
        haystack = f"{title}\n{note}" if note else title
        for m in tag_re.finditer(haystack):
            ids_str = m.group(1) or m.group(2) or m.group(3)
            if not ids_str:
                continue
            ids = re.split(r'[、,，]\s*', ids_str)
            if str(bug_id) in ids:
                return True
        return False

    def _find_existing_task(self, bug: ZentaoBug):
        # Tier 1: 精确匹配标签（【禅道{id}】 或 【323A-24】）
        tag = self._format_source_tag(bug)
        results = self.teambition.search_tasks(tag)
        active = [t for t in results
                  if not getattr(t, 'isArchived', False)
                  and self._match_project(t, self.project_name)]
        if active:
            return active[0]

        # Tier 1.1: 宽松搜索 — 搜索 "禅道{id}" / "#{id}" 再正则校验
        # 覆盖多条合并 (【禅道60365、60357、…】) 和带前缀 (【禅道YX+58926】、#5555)
        # 仅禅道/Jira 源使用；外部 TB 的 uniqueId 会与 #id 前缀误匹配，跳过此层
        # loose_tag_dedup=False 时仅跳过本层，仍继续 Tier 1.5/Tier 2 去重
        if self.source_type != "teambition" and self.loose_tag_dedup:
            zen_keyword = f"禅道{bug.id}"
            zen_results = self.teambition.search_tasks(zen_keyword)
            for task in zen_results:
                if getattr(task, 'isArchived', False):
                    continue
                if not self._match_project(task, self.project_name):
                    continue
                if self._task_title_contains_zentao_id(task, bug.id):
                    task_id_disp = (task.taskId or '?')[:16]
                    logger.info("宽松标签匹配: Bug#%d → TB %s (%s)",
                                bug.id, task_id_disp,
                                (task.content or '')[:60])
                    return task
            # 禅道搜索为 0 → 尝试 # 号前缀变体
            hash_keyword = f"#{bug.id}"
            if hash_keyword != zen_keyword:
                hash_results = self.teambition.search_tasks(hash_keyword)
                for task in hash_results:
                    if getattr(task, 'isArchived', False):
                        continue
                    if not self._match_project(task, self.project_name):
                        continue
                    if self._task_title_contains_zentao_id(task, bug.id):
                        task_id_disp = (task.taskId or '?')[:16]
                        logger.info("宽松标签匹配(#): Bug#%d → TB %s (%s)",
                                    bug.id, task_id_disp,
                                    (task.content or '')[:60])
                        return task

        # Tier 1.5: VLNS/CPAX 编号精确匹配（按 taskIdentifier 直接查 TB）
        # extract_vlns_numbers 只看 actions（备注/历史），补充从 bug 标题提取：
        # 双向标题同步把 VLNS-xxx 写在 title 字段，actions 里通常没有对应记录，
        # 不补这一步会导致已同步过的 bug 重新新建任务（去重失效）
        vlns_numbers = set(self.source.extract_vlns_numbers(bug.id))
        vlns_numbers.update(
            re.findall(r'(?:VLNS|CPAX)-(\d+)', bug.title or '')
        )
        for num in vlns_numbers:
            for prefix in ("VLNS", "CPAX"):
                identifier = f"{prefix}-{num}"
                task = self.teambition.get_task_by_identifier(identifier)
                if task and not getattr(task, 'isArchived', False) \
                        and self._match_project(task, self.project_name):
                    logger.info("VLNS/CPAX 精确匹配: %s → TB %s",
                                identifier, task.taskId[:16])
                    return task

        # Tier 2: 标题模糊匹配
        base_title = bug.get_base_title()
        if not base_title:
            return None
        norm_base = self._normalize(base_title)
        # 全文搜索按"词元全包含"召回（实测：标题加/删字即召回为 0）：
        # 完整标题搜不到被改过的任务。两条约束防误判/防浪费：
        # - 二次召回（头部子串）仅在首次"零有效候选"时启用；
        # - 放宽召回可能拉进"同模板仅尾部差异"的无关任务，二次召回
        #   要求更高的相似度（≥0.92）
        keywords = [(base_title, self.dedup_threshold)]
        head = re.split(r'[，,。.；;：:！!？?、\s]', base_title)[0].strip()
        fallback = head[:25] if len(head) >= 8 else base_title[:15]
        if len(fallback) >= 8 and fallback != base_title:
            keywords.append((fallback, max(self.dedup_threshold, 0.92)))
        for keyword, threshold in keywords:
            results = self.teambition.search_tasks(keyword)
            valid = [t for t in results
                     if not getattr(t, 'isArchived', False)
                     and self._match_project(t, self.project_name)]
            for task in valid:
                task_base = task.get_base_title()
                # 外部TB源：内部任务标题带源标签前缀（如【323A-24】），
                # 锚定剥掉一个前导标签对齐两侧文本（不动正文中的产品编号）
                if self.source_type == "teambition":
                    task_base = re.sub(r'^【[A-Za-z0-9]{1,10}-\d+】', '',
                                       task_base)
                ratio = difflib.SequenceMatcher(
                    None, norm_base,
                    self._normalize(task_base),
                ).ratio()
                if ratio >= threshold:
                    logger.info("模糊匹配命中 (%.2f): %s", ratio, task_base[:60])
                    return task
            if valid:
                # 首轮已有有效候选但均未达阈值：不再二次召回
                break
        return None

    def _match_project(self, task, project_name: str) -> bool:
        """检查任务的'所属项目'字段是否匹配当前同步项目"""
        if not project_name:
            return True
        belong_cf_id = self.cf_ids.get("belong_project", "")
        if not belong_cf_id:
            return True
        for cf in (task.customfields or []):
            if cf.get("cfId") == belong_cf_id:
                val = cf.get("value", [])
                if isinstance(val, list):
                    for v in val:
                        title = v.get("title", "") if isinstance(v, dict) else str(v)
                        if project_name == title:
                            return True
                return False
        # 没有"所属项目"字段的任务视为不匹配（避免误判）
        return False

    @staticmethod
    def _normalize_dt(dt_str: str) -> str:
        """将各种时间格式统一为 CST 的 YYYY-MM-DD HH:MM:SS，用于比较"""
        if not dt_str:
            return ""
        dt_str = dt_str.strip()
        try:
            if dt_str.endswith("Z"):
                dt_str = dt_str[:-1] + "+00:00"
            dt = datetime.fromisoformat(dt_str)
            if dt.tzinfo is None:
                # 禅道日期无时区后缀，视为 CST（UTC+8）
                dt = dt.replace(tzinfo=timezone(timedelta(hours=8)))
            cst = dt.astimezone(timezone(timedelta(hours=8)))
            return cst.strftime("%Y-%m-%d %H:%M:%S")
        except Exception:
            return dt_str[:19].replace("T", " ")

    @staticmethod
    def _normalize(text: str) -> str:
        text = text.lower().strip()
        text = re.sub(r'\s+', ' ', text)
        text = re.sub(r'[#【】\[\]（）()]', '', text)
        return text

    # ── 字段映射 ──────────────────────────────────────

    def _map_severity(self, severity: str) -> str:
        """禅道严重程度 → TB严重程度

        流程：API 数字 → 禅道页面翻译 → severity_map 映射 → TB 等级
        例如实例1: "2" → "严重" → "A"
        例如实例2: "2" → "B" → "B"
        例如实例3: "2" → "2" → "B"（无翻译时用数字查map）
        """
        s = str(severity).strip() if severity else ""
        if not s:
            logger.warning("严重程度为空，默认返回B")
            return "B"

        # 1. 将 API 返回值统一翻译为中文标签
        #    不同实例返回格式不同：数字(1-4)、字母(A-D)、中文(致命/严重/一般/建议)
        #    翻译后再查 severity_map，确保不同实例走同一套映射逻辑
        label = self.severity_labels.get(s, s) if self.severity_labels else s

        def _lookup(key):
            """查 severity_map，兼容 int/str key"""
            v = self.severity_map.get(key)
            if v is not None:
                return v
            if isinstance(key, str) and key.isdigit():
                return self.severity_map.get(int(key))
            return None

        # 2. 用翻译后的中文标签查 map
        mapped = _lookup(label)
        if mapped is not None:
            return mapped

        # 3. 标签未命中时回退用原始值（例如标签库中未收录的实例）
        if label != s:
            mapped = _lookup(s)
            if mapped is not None:
                return mapped

        # 4. 没在 map 中的直接匹配字母等级
        # S 是有效等级：外部TB 的严重程度字段会出现单独字母 S（用户确认），
        # 透传保留；D/E/F 等非法字母归 C
        if label.upper() == "S":
            return "S"
        if label.upper() in ("A", "B", "C"):
            return label.upper()
        if label.upper() in ("D", "E", "F"):
            return "C"
        if s.upper() == "S":
            return "S"
        if s.upper() in ("A", "B", "C"):
            return s.upper()
        if s.upper() in ("D", "E", "F"):
            return "C"
        return "C"

    def _map_assignee(self, assigned_to: str) -> Optional[str]:
        creator_id = self.teambition.operator_id
        if not assigned_to:
            return creator_id

        # 0. 动态学习缓存：同步过程中已确认的映射
        learned = self._learned_assignee_map.get(assigned_to)
        if learned:
            return learned

        # 1. Jira user_map 配置映射（大小写不敏感 + 姓名反转）
        jira_match = self._lookup_jira_user(assigned_to)
        if jira_match:
            tb_user = jira_match.get("tb_user", "")
            if tb_user:
                mapped = self.user_mapping.get(tb_user)
                if mapped:
                    self._learned_assignee_map[assigned_to] = mapped
                    return mapped
                auto_id = self.teambition.search_member(tb_user)
                if auto_id:
                    self.user_mapping[tb_user] = auto_id
                    self.user_mapping[assigned_to] = auto_id
                    self._learned_assignee_map[assigned_to] = auto_id
                    return auto_id

        # 2. 拼音自动匹配：英文名 → 中文成员（pypinyin 轮转索引）
        pinyin_id = self._lookup_member_by_pinyin(assigned_to)
        if pinyin_id:
            self._learned_assignee_map[assigned_to] = pinyin_id
            logger.info("拼音匹配命中: %s → %s", assigned_to, pinyin_id[:8])
            return pinyin_id

        # 3. 候选名称：原始值 + 去掉首段部门前缀后的值
        # 例如 "项目-乐动开发-343" → 也尝试 "乐动开发-343"
        candidates = [assigned_to]
        if "-" in assigned_to:
            stripped = assigned_to.split("-", 1)[1].strip()
            if stripped and stripped != assigned_to:
                candidates.append(stripped)

        for candidate in candidates:
            mapped = self.user_mapping.get(candidate)
            if mapped:
                self._learned_assignee_map[assigned_to] = mapped
                return mapped
            auto_id = self.teambition.search_member(candidate)
            if auto_id:
                self.user_mapping[candidate] = auto_id
                if candidate != assigned_to:
                    self.user_mapping[assigned_to] = auto_id
                self._learned_assignee_map[assigned_to] = auto_id
                return auto_id

        # 4. 无匹配时回退为创建人
        logger.info("未找到用户映射: %s，回退为创建人", assigned_to)
        return creator_id

    def _lookup_jira_user(self, assigned_to: str) -> Optional[dict]:
        """从 jira_user_map 中查找英文名对应的信息。

        支持大小写不敏感匹配和姓名反转（first last ↔ last first）。
        """
        if not self._jira_user_map_lower or not assigned_to:
            return None

        name_lower = assigned_to.strip().lower()

        # 精确匹配
        if name_lower in self._jira_user_map_lower:
            return self._jira_user_map_lower[name_lower]

        # 姓名反转：jiansen shi → shi jiansen
        parts = name_lower.split()
        if len(parts) == 2:
            reversed_name = f"{parts[1]} {parts[0]}"
            if reversed_name in self._jira_user_map_lower:
                return self._jira_user_map_lower[reversed_name]

        return None

    def _preload_assignee_mapping(self, bugs: list):
        """预解析源平台经办人 → TB 执行人映射。

        对当前 Bug 列表中每个唯一的 assignedTo 尝试拼音匹配，
        匹配成功则缓存到 _learned_assignee_map，避免逐条重复查找。
        """
        unique_assignees = {b.assignedTo for b in bugs if b.assignedTo}
        for name in unique_assignees:
            if name in self._learned_assignee_map:
                continue
            pinyin_id = self._lookup_member_by_pinyin(name)
            if pinyin_id:
                self._learned_assignee_map[name] = pinyin_id

    def _build_pinyin_member_index(self):
        """从 TB 成员的中文名构建拼音轮转索引。

        对每个中文名，用 pypinyin 生成拼音音节列表，然后将所有轮转拼接作为索引 key。
        例如 "张伟嘉" → ['zhang', 'wei', 'jia'] → 索引: 'zhangweijia', 'weijiazhang', 'jiaweizhang'
        匹配时 Jira 英文名 "Weijia Zhang" → 归一化 'weijiazhang' 即可命中。
        """
        try:
            import pypinyin
        except ImportError:
            logger.info("pypinyin 未安装，Jira 英文名拼音自动匹配不可用，"
                        "可通过 'pip install pypinyin' 启用")
            return

        member_index = self.teambition._member_index
        if not member_index:
            return

        index: Dict[str, str] = {}
        chinese_count = 0
        for name, uid in member_index.items():
            if not name or not any('一' <= c <= '鿿' for c in name):
                continue
            syllables = [s.lower() for s in pypinyin.lazy_pinyin(name)]
            if not syllables:
                continue
            chinese_count += 1
            n = len(syllables)
            for i in range(n):
                rotated = ''.join(syllables[i:] + syllables[:i])
                if rotated not in index:
                    index[rotated] = uid

        self._pinyin_member_index = index
        logger.info("拼音索引已构建: %d 项（从 %d 个中文名）",
                     len(index), chinese_count)

    def _lookup_member_by_pinyin(self, english_name: str) -> Optional[str]:
        """用拼音索引查找 TB 成员。

        将英文名去空格、小写后，在拼音轮转索引中精确匹配。
        例如 "Weijia Zhang" → "weijiazhang" → 匹配 "张伟嘉" 的轮转之一。
        """
        if not self._pinyin_member_index or not english_name:
            return None
        normalized = english_name.strip().lower().replace(' ', '')
        return self._pinyin_member_index.get(normalized)

    def _map_type_to_category(self, bug_type: str, assigned_to: str = "") -> str:
        """确定 Teambition 缺陷分类（按 Bug 类型映射，部门前缀兜底已移除）"""
        return self.type_category_map.get(bug_type, "应用-其他问题")

    def _map_tb_frequency(self, raw: str) -> Optional[str]:
        """外部 TB 复现概率值 → 内部 TB 复现概率（如"中(≤30%)"→"中概率"）"""
        if not raw:
            return None
        if "必现" in raw:
            return "必现"
        if "高" in raw:
            return "高概率"
        if "中" in raw:
            return "中概率"
        if "低" in raw:
            return "低概率"
        return None

    def _build_customfields(self, bug: ZentaoBug,
                            severity: str, category: str) -> list:
        fields = []
        if self.cf_ids.get("severity"):
            fields.append({
                "cfId": self.cf_ids["severity"],
                "value": [severity],
            })
        if self.cf_ids.get("reproduction"):
            repro_map = {"1": "必现", "2": "高概率", "3": "中概率", "4": "低概率",
                         "必现": "必现", "高概率": "高概率", "中概率": "中概率", "低概率": "低概率",
                         "1/1": "必现", "2/2": "必现", "2/3": "高概率", "1/2": "中概率",
                         "1/3": "低概率", "0/1": "低概率"}
            repro = None
            # 外部 TB：优先用其复现概率自定义字段（如"中(≤30%)"→"中概率"）
            if getattr(self, "source_type", "zentao") == "teambition":
                raw_tb = str(getattr(bug, "frequency", "") or "").strip()
                repro = self._map_tb_frequency(raw_tb)
            # 1) 从重现步骤文本中提取（外部TB未命中时兜底）
            if not repro:
                import re as _re
                steps_text = bug.steps or ""
                from src.extractor import clean_template_text
                steps_clean = clean_template_text(steps_text, strip_html=False)
                # 先匹配模板格式 "概率 1/1" 或 "概率|1/1" 或 "概率：1/1"
                m = _re.search(r'概率[：:\s|]*(\d+/\d+)', steps_clean)
                if m:
                    repro = repro_map.get(m.group(1))
                # 匹配 "复现概率：必现" 等关键词格式
                if not repro:
                    m = _re.search(r'(?:复现|重现)(?:概率|频率)[：:\s]*([^\s<]+)',
                                  steps_clean)
                if not repro and not m:
                    m = _re.search(r'(?:必现|高概率|中概率|低概率|偶尔|随机)',
                                  steps_clean)
                if m and not repro:
                    word = m.group(1) if m.lastindex else m.group(0)
                    repro = repro_map.get(word) or (
                        repro_map.get(int(word)) if word.isdigit() else word)
            # 2) API frequency 兜底（禅道：用 repro_map 映射）
            if not repro and getattr(self, "source_type", "zentao") != "teambition":
                raw = getattr(bug, "frequency", "") or ""
                s_raw = str(raw).strip()
                repro = repro_map.get(s_raw) or (
                    repro_map.get(int(s_raw)) if s_raw.isdigit() else None)
            # 3) 配置默认值
            if not repro:
                repro = self.default_reproduction
            fields.append({
                "cfId": self.cf_ids["reproduction"],
                "value": [repro],
            })
        if self.cf_ids.get("category"):
            fields.append({
                "cfId": self.cf_ids["category"],
                "value": [category],
            })
        if self.cf_ids.get("version"):
            version = (bug.openedBuild or "").strip()
            # "主干"等占位值不含实际版本信息，视为未填；用户反馈有的把
            # 版本写在重现步骤里、字段却填"主干"，导致导入版本错误
            placeholder = version.lower() in ("主干", "trunk", "无", "/", "-")
            if (not version or placeholder) and self.extraction_enabled and bug.steps:
                from src.extractor import clean_template_text
                steps_clean = clean_template_text(bug.steps, strip_html=False)
                # 标签集合按真实数据扩充（软件/固件/整机/设备/应用/APP 版本、
                # 纯"版本："）；取首个数字版本段（"2.3.34/8.1.4.1"→2.3.34，
                # "软件版本：安卓"无数字自动跳过）
                m = re.search(
                    r'(?:软件|固件|整机|设备|应用|APP|app)?版本(?:号)?'
                    r'[：:\s]*[Vv]?((?:\d+\.)+\d+)',
                    steps_clean)
                if m:
                    version = m.group(1)
            if version and version not in ("/", "-"):
                fields.append({
                    "cfId": self.cf_ids["version"],
                    "value": [version],
                })
        if self.cf_ids.get("found_time"):
            found_time = None
            # 外部 TB：优先用其"缺陷产生时间"自定义字段（已存入 openedDate），
            # 如 "2026.8.21——15:50" → "2026-08-21 15:50"
            if getattr(self, "source_type", "zentao") == "teambition" \
                    and bug.openedDate:
                from src.extractor import extract_datetime
                found_time = extract_datetime(bug.openedDate, None)
            # 从重现步骤提取（外部TB未命中或禅道）
            if not found_time and self.extraction_enabled:
                from src.extractor import extract_datetime
                # 从 openedDate 解析参考日期，用于 M/D 和纯时间格式补全
                reference_date = None
                if bug.openedDate:
                    try:
                        dt_str = bug.openedDate.strip()
                        if dt_str.endswith("Z"):
                            dt_str = dt_str[:-1] + "+00:00"
                        reference_date = datetime.fromisoformat(dt_str)
                    except (ValueError, TypeError):
                        pass
                found_time = extract_datetime(bug.steps, reference_date)
            # 禅道用 openedDate（外部TB的 openedDate 已在上面优先处理）
            if not found_time and bug.openedDate \
                    and getattr(self, "source_type", "zentao") != "teambition":
                # openedDate 本身就是北京时间，提取 YYYY-MM-DD HH:MM
                dt_str = bug.openedDate.strip().replace("T", " ")
                if len(dt_str) >= 16:
                    found_time = dt_str[:16]
            if found_time:
                fields.append({
                    "cfId": self.cf_ids["found_time"],
                    "value": [found_time],
                })
        if self.cf_ids.get("sn_code"):
            sn_value = bug.snCode or "/"
            if self.extraction_enabled and sn_value in ("/", "", "-"):
                from src.extractor import extract_sn
                patterns = getattr(self, '_sn_patterns', None)
                # 从重现步骤提取
                extracted = extract_sn(bug.steps, patterns)
                # 兜底：从附件文件名提取（如 48HCNFBN0049X-2026-...）
                if not extracted and bug.files:
                    file_names = " ".join(
                        f.get("title", "") or f.get("name", "")
                        for f in bug.files if isinstance(f, dict))
                    extracted = extract_sn(file_names, patterns)
                if extracted:
                    sn_value = extracted
            # LLM 兜底：正则未提取到时，调用 LLM 分析
            if self.extraction_enabled and sn_value in ("/", "", "-"):
                if self.classifier and hasattr(self.classifier, '_call_llm_api'):
                    from src.extractor import extract_with_llm
                    llm_result = extract_with_llm(
                        bug.steps, self.classifier._call_llm_api)
                    if llm_result.get("sn"):
                        sn_value = llm_result["sn"]
                        logger.info("LLM 提取 SN: Bug#%d → %s", bug.id, sn_value)
            fields.append({
                "cfId": self.cf_ids["sn_code"],
                "value": [sn_value],
            })
        # 所属项目：使用 Teambition 项目名（配置中 project.name）
        if self.cf_ids.get("belong_project"):
            if self.project_name:
                fields.append({
                    "cfId": self.cf_ids["belong_project"],
                    "value": [self.project_name],
                })
        return fields

    # ── 标题构建 ──────────────────────────────────────

    def _build_teambition_title(self, bug: ZentaoBug) -> str:
        """
        格式：【禅道{id}】{原始标题}
        如禅道标题已有其他【xxx】前缀标签，放在禅道标签后面
        """
        base = bug.get_base_title()
        tag = self._format_source_tag(bug)
        return f"{tag}{base}"

    def _format_source_tag(self, bug: ZentaoBug) -> str:
        """生成源平台标题标注标签（替换 {bug_id} / {task_id} 占位符）"""
        tag = self.source_tag_in_tb
        tag = tag.replace("{bug_id}", str(bug.id))
        tag = tag.replace("{task_id}", bug.task_id or str(bug.id))
        return tag

    def _get_source_filters(self) -> dict:
        """获取源平台的筛选条件。

        禅道/Jira 源从 zentao 配置读；外部 TB 源从 teambition_source 配置读。
        """
        if self.source_type == "teambition":
            return self.config.get("teambition_source", {}).get("filters", {})
        return self.config.get("zentao", {}).get("filters", {})

    def _build_zentao_title(self, original_title: str,
                            task_id: str) -> str:
        """格式：【VLNS-xxxxx】{原始标题}"""
        # 只清除 VLNS/CPAX 标注，避免误清禅道自己的产品编号（如【P260626-00013】）
        base = re.sub(r'【(?:VLNS|CPAX)-\d+】', '', original_title).strip()
        tag = self.tb_tag_in_zentao.replace("{task_id}", str(task_id))
        return f"{tag}{base}"

    def _build_note(self, bug: ZentaoBug) -> str:
        """构建 Teambition 备注（对应禅道重现步骤），转为 TB 兼容格式"""
        parts = []
        steps = bug.steps.strip()
        if steps:
            # 外部TB：备注内联媒体（img/video）先替换为文本占位符显示文件名，
            # 实际文件已由 _collect_note_media 收集上传内部TB附件
            if getattr(self, "source_type", "zentao") == "teambition" \
                    and ("<img" in steps.lower() or "<video" in steps.lower()):
                try:
                    soup = BeautifulSoup(steps, "html.parser")
                    for img in soup.find_all("img"):
                        src = img.get("src", "")
                        name = src.rstrip("/").rsplit("/", 1)[-1].split("?")[0] if src else ""
                        img.replace_with(f"[图片: {name}]" if name else "[图片]")
                    for v in soup.find_all("video"):
                        src = v.get("src", "")
                        if not src:
                            src_tag = v.find("source")
                            src = src_tag.get("src", "") if src_tag else ""
                        name = src.rstrip("/").rsplit("/", 1)[-1].split("?")[0] if src else ""
                        v.replace_with(f"[视频: {name}]" if name else "[视频]")
                    steps = str(soup)
                except Exception:
                    pass
            # 清理禅道 HTML 保留表格结构，TB 渲染更清晰
            # 传入 file_id→真实文件名 映射，让图片占位符显示真实名而非 image_{id}
            file_id_to_name = {
                str(f.get("id", "")): f.get("title", f.get("name", ""))
                for f in (bug.files or [])
                if f.get("id")
            }
            # 部分禅道版本详情 API 的 files 字段为空，内联图片拿不到元信息；
            # 对 steps 中引用的 file_id 探测真实文件名（带缓存），避免占位符
            # fallback 成 image_{id}.png
            if "<img" in steps:
                probe = getattr(self.source, "fetch_file_name", None)
                if probe:
                    for fid in self._extract_inline_image_ids(steps):
                        if fid and fid not in file_id_to_name:
                            try:
                                name = probe(fid)
                                if name:
                                    file_id_to_name[fid] = name
                            except Exception:
                                pass
            cleaned = self._clean_html_for_tb(steps, file_id_to_name)
            if cleaned:
                parts.append(
                    '<div style="color:#1f2937;font-size:14px;'
                    'line-height:1.8;">' + cleaned + '</div>')

        # 来源信息作为备注末尾的元数据
        severity_name = SEVERITY_NAMES.get(str(bug.severity), bug.severity)
        tb_severity = self._map_severity(bug.severity)
        # 源标识：禅道用 bug id，外部 TB 用专属任务 ID（如 323A-135）
        if getattr(self, "source_type", "zentao") == "teambition":
            meta_parts = [f"外部TB #{bug.task_id or bug.id}"]
        else:
            meta_parts = [f"禅道 #{bug.id}"]
        if bug.openedBuild:
            meta_parts.append(f"版本: {bug.openedBuild}")
        meta_parts.append(f"SN: {bug.snCode or '/'}")
        meta_parts.append(f"严重程度: {severity_name} → {tb_severity}")
        meta_parts.append(f"创建: {bug.openedBy} {bug.openedDate[:10] if bug.openedDate else ''}")
        if bug.assignedTo:
            meta_parts.append(f"指派: {bug.assignedTo}")
        if bug.type:
            type_name = BUG_TYPE_NAMES.get(bug.type, bug.type)
            meta_parts.append(f"类型: {type_name}")

        meta = f"<hr><p><small>{' | '.join(meta_parts)}</small></p>"
        parts.append(meta)
        return "".join(parts)

    @staticmethod
    def _extract_inline_image_ids(steps_html: str) -> list:
        """从禅道重现步骤 HTML 中提取内联图片的 file_id 列表（去重）"""
        if not steps_html or "<img" not in steps_html:
            return []
        ids = []
        for match in re.finditer(r'file-read[_-](\d+)', steps_html):
            ids.append(match.group(1))
        for match in re.finditer(r'/file/download/(\d+)', steps_html):
            ids.append(match.group(1))
        # 动态查询格式：index.php?m=file&f=read&t=png&fileID=173713
        for match in re.finditer(
                r'[?&](?:fileID|fileId|file_id)=(\d+)', steps_html, re.I):
            ids.append(match.group(1))
        # dict.fromkeys 去重并保持顺序
        return list(dict.fromkeys(ids))

    # ── 评论同步 ──────────────────────────────────────

    def _parse_bug_comments(self, bug: ZentaoBug,
                            cutoff_time: str = "") -> tuple:
        """Phase 1: 解析评论，提取媒体 file_id（不上传）。

        Args:
            cutoff_time: ISO 时间字符串，只同步该时间之后的评论

        Returns:
            (processed_comments, file_ids_with_type)
            - processed_comments: [(content_with_placeholders, actor, date)]
            - file_ids_with_type: {file_id: "image"|"video"}
        """
        comments = self.source.fetch_bug_comments(bug.id)
        if not comments:
            return [], {}
        file_ids_with_type: Dict[str, str] = {}
        processed_comments: List[tuple] = []
        for c in comments:
            actor = c.get("actor", "")
            date = c.get("date", "")
            comment = c.get("comment", "").strip()
            attachments = c.get("attachments", [])
            if cutoff_time and date:
                norm_date = self._normalize_dt(date)
                norm_cutoff = self._normalize_dt(cutoff_time)
                if norm_date and norm_cutoff and norm_date <= norm_cutoff:
                    continue

            if getattr(self, "source_type", "zentao") == "teambition":
                # 外部 TB：评论是纯文本 + 附件名列表（用真实文件名）
                parts = []
                if comment:
                    parts.append(comment)
                if attachments:
                    names = [a.get("name", "") for a in attachments if a.get("name")]
                    if names:
                        parts.append("[附件: " + ", ".join(names) + "]")
                processed = "\n".join(parts)
                if not processed:
                    continue
            else:
                # 禅道：评论 HTML → 占位符 + 纯文本
                if not comment:
                    continue
                processed = self._replace_comment_media_with_placeholders(
                    comment, file_ids_with_type
                )
                processed = self._html_to_text(processed)
            processed_comments.append((processed, actor, date))
        return processed_comments, file_ids_with_type

    def _submit_bug_comments(self, task_id: str,
                              processed_comments: List[tuple],
                              uploaded: Dict[str, tuple],
                              cutoff_time: str = ""):
        """Phase 2: 根据上传结果回填占位符，发送评论。

        Args:
            uploaded: {file_id: (work_id, filename, download_url)} 来自附件同步
        """
        synced = 0
        for processed, actor, date in processed_comments:
            # 回填占位符为真实文件名
            for file_id, (work_id, filename, _) in uploaded.items():
                processed = processed.replace(
                    f"__ATTACH_{file_id}__", filename
                )
            # 清理未上传成功的占位符
            processed = re.sub(
                r'__ATTACH_\d+__', '上传失败', processed
            )
            if getattr(self, "source_type", "zentao") == "teambition":
                content_parts = ["【外部TB评论】"]
            else:
                content_parts = ["【禅道评论】"]
            if actor:
                content_parts.append(actor)
            if date:
                content_parts.append(date)
            header = " ".join(content_parts)
            content = f"{header}\n{processed}"
            try:
                self.teambition.add_task_comment(task_id, content)
                synced += 1
            except Exception as e:
                logger.warning("添加评论失败: %s", e)
        if cutoff_time and synced > 0:
            logger.info("同步 %d 条新评论（截止时间 %s 之后）",
                        synced, cutoff_time)

    def _sync_bug_comments(self, bug: ZentaoBug, task_id: str,
                           cutoff_time: str = ""):
        """将禅道 Bug 的备注/评论同步到 Teambition 任务评论中（含图片/视频）

        兼容旧调用入口：内部完成解析→上传→提交三步。
        评论附件走 _sync_attachments 的统一上传通道（按 file_id 去重）。
        """
        processed_comments, file_ids_with_type = self._parse_bug_comments(
            bug, cutoff_time=cutoff_time
        )
        if not processed_comments:
            return
        uploaded: Dict[str, tuple] = {}
        if file_ids_with_type:
            self._sync_attachments(
                bug, task_id, comment_file_ids=file_ids_with_type
            )
            # uploaded 通过 _sync_attachments 内部维护，此处无返回；
            # 回填时若 file_id 未上传成功则占位符会被清理
        self._submit_bug_comments(
            task_id, processed_comments, uploaded, cutoff_time=cutoff_time
        )

    @staticmethod
    def _html_to_text(html: str) -> str:
        """将禅道 HTML 转为 TB 可读的纯文本，特别处理表格"""
        if not html or "<" not in html:
            return html
        try:
            soup = BeautifulSoup(html, "html.parser")
            # 处理表格：转为 Markdown 风格的表格文本
            for table in soup.find_all("table"):
                rows = table.find_all("tr")
                if not rows:
                    table.replace_with("")
                    continue
                lines = []
                max_cols = 0
                all_cells = []
                for tr in rows:
                    cells = [c.get_text(strip=True) for c in tr.find_all(["td", "th"])]
                    all_cells.append(cells)
                    max_cols = max(max_cols, len(cells))
                if max_cols == 0:
                    table.replace_with("")
                    continue
                # 生成等宽文本表格（TB 用 <pre> 包裹）
                col_widths = [0] * max_cols
                for cells in all_cells:
                    for i, c in enumerate(cells):
                        col_widths[i] = max(col_widths[i], len(c))
                for i, cells in enumerate(all_cells):
                    padded = cells + [""] * (max_cols - len(cells))
                    row = " | ".join(
                        c.ljust(col_widths[j]) for j, c in enumerate(padded))
                    lines.append(row)
                    if i == 0:
                        sep = "-+-".join("-" * col_widths[j] for j in range(max_cols))
                        lines.append(sep)
                table.replace_with("\n" + "\n".join(lines) + "\n")

            # 处理未被替换的图片
            for img in soup.find_all("img"):
                img.replace_with("[图片]")
            # 处理视频标签
            for video in soup.find_all("video"):
                video.replace_with("[视频]")
            # 处理换行
            for tag in soup.find_all(["br", "p", "div"]):
                tag.insert_after("\n")
            # 有序列表：保留编号，每项后加换行
            for ol in soup.find_all("ol"):
                for i, li in enumerate(ol.find_all("li"), 1):
                    li.insert_before(f"\n{i}. ")
            # 无序列表：加项目符号
            for ul in soup.find_all("ul"):
                for li in ul.find_all("li"):
                    li.insert_before("\n- ")
            text = soup.get_text()
            # 清理多余空行
            lines = [l.strip() for l in text.splitlines()]
            return "\n".join(l for l in lines if l)
        except Exception:
            return html

    @staticmethod
    def _clean_html_for_tb(steps: str,
                           file_id_to_name: dict = None) -> str:
        """清理禅道 HTML 保留表格结构，适配 TB 渲染。

        Args:
            file_id_to_name: {file_id: 真实文件名}，来自 bug.files 的 id→title。
                            有映射则图片占位符显示真实文件名，否则 fallback 到 image_{id}.png
        """
        if not steps or "<" not in steps:
            return steps
        if file_id_to_name is None:
            file_id_to_name = {}
        try:
            soup = BeautifulSoup(steps, "html.parser")
            # 移除 Zentao 的 inline styles, class, width 等
            for tag in soup.find_all(True):
                for attr in list(tag.attrs):
                    if attr in ("style", "class", "width", "height",
                                "cellpadding", "cellspacing", "border",
                                "align", "valign", "colspan"):
                        del tag[attr]
                # span 无意义，保留文本
                if tag.name == "span":
                    tag.unwrap()
            # 图片替换：显示文件名而非通用的 [图片]
            for img in soup.find_all("img"):
                src = img.get("src", "")
                # 兼容 file-read-{id} / file-download-{id} / /file/download/{id}
                fid_match = re.search(r'file-(?:read|download)[_-](\d+)', src) or \
                            re.search(r'/file/download/(\d+)', src)
                if fid_match:
                    file_id = fid_match.group(1)
                    # 优先用 bug.files 中的真实文件名
                    real_name = file_id_to_name.get(file_id)
                    display_name = real_name or f"image_{file_id}.png"
                    img.replace_with(f"[图片: {display_name}]")
                else:
                    alt = img.get("alt", "") or img.get("title", "")
                    if alt:
                        img.replace_with(f"[图片: {alt}]")
                    else:
                        img.replace_with("[图片]")
            # 表格添加简洁样式
            for table in soup.find_all("table"):
                table["style"] = ("border-collapse:collapse;width:100%;"
                                  "border:1px solid #d1d5db;")
                for td in table.find_all(["td", "th"]):
                    td["style"] = ("border:1px solid #d1d5db;padding:4px 8px;"
                                   "text-align:left;vertical-align:top;")
            return str(soup)
        except Exception:
            return steps

    def _replace_comment_media_with_placeholders(
            self, comment: str,
            file_ids_with_type: Dict[str, str]) -> str:
        """将评论中的图片/视频标签替换为 file_id 占位符，收集需要上传的媒体。

        占位符格式：[图片: __ATTACH_{file_id}__] / [视频: __ATTACH_{file_id}__]
        上传完成后由 _submit_bug_comments 根据实际附件名回填。

        Args:
            comment: 禅道评论 HTML
            file_ids_with_type: 累积收集器 {file_id: "image"|"video"}

        Returns:
            处理后的评论 HTML（仍含占位符，待后续回填）
        """
        if "<img" not in comment and "<video" not in comment:
            return comment
        try:
            soup = BeautifulSoup(comment, "html.parser")
            modified = False

            for img in soup.find_all("img"):
                src = img.get("src", "")
                file_id = self._extract_file_id_from_src(src)
                if not file_id:
                    continue
                file_ids_with_type[file_id] = "image"
                img.replace_with(f"[图片: __ATTACH_{file_id}__]")
                modified = True

            for video in soup.find_all("video"):
                src = video.get("src", "")
                if not src:
                    source = video.find("source")
                    if source:
                        src = source.get("src", "")
                file_id = self._extract_file_id_from_src(src)
                if not file_id:
                    video.replace_with("[视频]")
                    modified = True
                    continue
                file_ids_with_type[file_id] = "video"
                video.replace_with(f"[视频: __ATTACH_{file_id}__]")
                modified = True

            if modified:
                return str(soup)
        except Exception as e:
            logger.warning("处理评论媒体失败: %s", e)
        return comment

    @staticmethod
    def _extract_file_id_from_src(src: str) -> str:
        """从 src URL 中提取禅道 file_id。

        覆盖禅道所有 URL 格式：
        - file-read-{id}.html        (clean URL, 预览)
        - file-download-{id}.html    (clean URL, 下载)
        - /file/download/{id}        (动态路径)
        """
        if not src:
            return ""
        match = re.search(r'file-(?:read|download)[_-](\d+)', src)
        if not match:
            match = re.search(r'/file/download/(\d+)', src)
        if not match:
            # 动态查询格式：...&m=file&f=read&t=png&fileID=173713
            match = re.search(
                r'[?&](?:fileID|fileId|file_id)=(\d+)', src, re.I)
        return match.group(1) if match else ""

    def _upload_comment_media(self, bug_id: int, task_id: str,
                               media_map: Dict[str, str],
                               cutoff_time: str = ""):
        """[已废弃] 评论媒体上传已合并到 _sync_attachments 统一通道。

        保留空实现仅为向后兼容；新代码应使用 _parse_bug_comments +
        _sync_attachments(comment_file_ids=...) + _submit_bug_comments。
        """
        logger.warning("_upload_comment_media 已废弃，请走 _sync_attachments 通道")
        return

    # ── 附件同步 ──────────────────────────────────────

    def _backfill_existing_task_media(self, bug: ZentaoBug, existing,
                                      dry_run: bool = False) -> int:
        """已存在任务补齐缺失附件/评论媒体，不重复提交文字评论。

        返回本次新上传的附件数量。可用 sync.backfill_existing_attachments
        (默认 true) 关闭该行为。
        """
        if dry_run:
            return 0
        if not self.config.get("sync", {}).get(
                "backfill_existing_attachments", True):
            return 0
        task_id = getattr(existing, "taskId", "")
        if not task_id:
            return 0

        try:
            full_bug = self.source.fetch_bug_detail(
                bug.id, include_media=False)
        except TypeError:
            full_bug = self.source.fetch_bug_detail(bug.id)
        _, comment_file_ids = self._parse_bug_comments(full_bug)
        files = getattr(full_bug, "files", []) or []
        if not comment_file_ids and not (
                getattr(self, "sync_attachments", True) and files):
            return 0

        existing_filenames = self._get_existing_task_filenames(task_id)
        # 已存在任务若由其他成员创建，优先用创建人身份更新字段
        old_creator = getattr(self.teambition, "permission_task_creator", "")
        creator_id = getattr(existing, "creatorId", "")
        if not (isinstance(creator_id, str) and len(creator_id) == 24):
            creator_id = ""
        self.teambition.permission_task_creator = creator_id
        try:
            uploaded = self._sync_attachments(
                full_bug, task_id,
                existing_filenames=existing_filenames,
                comment_file_ids=comment_file_ids,
            )
        finally:
            self.teambition.permission_task_creator = old_creator
        if uploaded:
            logger.info(
                "[补附件] Bug#%d → TB %s 新增 %d 个附件/评论媒体",
                bug.id, task_id[:12], len(uploaded))
        return len(uploaded)

    def _sync_resolved_bug_if_task_open(self, bug: ZentaoBug,
                                        dry_run: bool) -> bool:
        """禅道已解决（非激活）的 VLNS/CPAX Bug：对应 TB 任务仍打开时
        补同步附件与最新评论。返回是否命中打开的 TB 任务。"""
        try:
            existing = self._find_existing_task(bug)
        except Exception as e:
            logger.warning("查找 TB 任务失败: Bug#%d - %s", bug.id, e)
            return False
        if not existing:
            return False
        # 关闭类状态不算"打开"（关闭场景由关闭同步阶段处理）
        closed_ids = getattr(self, "_closed_status_ids", None) or set()
        if existing.status in closed_ids:
            return False
        if dry_run:
            logger.info("[试运行] 已解决 Bug#%d → TB %s 仍打开，将补同步附件/评论",
                        bug.id, (existing.taskId or "")[:16])
            return True
        logger.info("[已解决-补同步] Bug#%d → TB %s 仍打开(%s)，同步附件与评论",
                    bug.id, (existing.taskId or "")[:16],
                    self._get_taskflow_status_name(existing.status))
        self._sync_resolved_task_updates(bug, existing)
        return True

    def _sync_resolved_task_updates(self, bug: ZentaoBug, existing) -> int:
        """已解决 Bug 对应 TB 任务打开时：补传缺失附件 + 同步新评论。

        返回新上传的附件/评论媒体数量。
        """
        task_id = getattr(existing, "taskId", "")
        if not task_id:
            return 0
        try:
            full_bug = self.source.fetch_bug_detail(
                bug.id, include_media=False)
        except TypeError:
            full_bug = self.source.fetch_bug_detail(bug.id)

        cutoff = getattr(existing, "updated", "") or ""
        try:
            processed_comments, comment_file_ids = self._parse_bug_comments(
                full_bug, cutoff_time=cutoff)
        except Exception as e:
            logger.warning("解析评论失败: Bug#%d - %s", full_bug.id, e)
            processed_comments, comment_file_ids = [], {}

        uploaded: Dict[str, tuple] = {}
        allow_attach = self.config.get("sync", {}).get(
            "backfill_existing_attachments", True)
        if (self.sync_attachments and allow_attach) or comment_file_ids:
            existing_filenames = self._get_existing_task_filenames(task_id)
            # 已存在任务若由其他成员创建，优先用创建人身份更新字段
            old_creator = getattr(self.teambition, "permission_task_creator", "")
            creator_id = getattr(existing, "creatorId", "")
            if not (isinstance(creator_id, str) and len(creator_id) == 24):
                creator_id = ""
            self.teambition.permission_task_creator = creator_id
            try:
                uploaded = self._sync_attachments(
                    full_bug, task_id,
                    existing_filenames=existing_filenames,
                    comment_file_ids=comment_file_ids)
            finally:
                self.teambition.permission_task_creator = old_creator
        if processed_comments:
            try:
                self._submit_bug_comments(task_id, processed_comments,
                                          uploaded, cutoff_time=cutoff)
            except Exception as e:
                logger.warning("提交评论失败: Bug#%d - %s", full_bug.id, e)
        if uploaded or processed_comments:
            logger.info("[已解决-补同步] Bug#%d → TB %s 完成: 新增附件 %d 个, "
                        "新评论 %d 条",
                        bug.id, task_id[:12], len(uploaded),
                        len(processed_comments))
        return len(uploaded)

    def _sync_attachments(self, bug: ZentaoBug, task_id: str,
                          existing_filenames: set = None,
                          comment_file_ids: Dict[str, str] = None
                          ) -> Dict[str, tuple]:
        """同步附件：bug.files + 重现步骤内联图片 + 评论媒体，
        全部写入日志附件字段，按 file_id 去重。

        Args:
            existing_filenames: 已上传的文件名集合（用于重新激活时跳过已有附件）
            comment_file_ids: {file_id: "image"|"video"} 来自评论解析，
                              与重现步骤内联图片走同一上传通道（按 file_id 去重）

        Returns:
            {file_id: (work_id, filename, download_url)} 新上传的附件映射，
            用于评论占位符回填
        """
        if existing_filenames is None:
            existing_filenames = set()
        if comment_file_ids is None:
            comment_file_ids = {}
        uploaded: Dict[str, tuple] = {}  # file_id → (work_id, filename, download_url)
        skipped = 0

        # Step 1: 上传 bug.files 文件附件
        total_files = len(bug.files)
        for idx, f in enumerate(bug.files, 1):
            file_id = str(f.get("id", ""))
            filename = f.get("title", f.get("name", ""))
            size = int(f.get("size", 0) or 0)
            if not file_id:
                continue
            # 跳过已上传的附件（按文件名匹配）
            if filename and filename in existing_filenames:
                logger.info("跳过已上传附件 [%d/%d]: %s", idx, total_files, filename)
                skipped += 1
                continue
            size_mb = size / 1024 / 1024
            logger.info("下载附件 [%d/%d]: %s (%.1f MB)",
                        idx, total_files, filename, size_mb)

            def _do_upload(fid=file_id, fn=filename):
                att = self.source.download_attachment(int(fid), fn)
                # 0 字节下载结果视为失败（签名失效/源文件丢失），
                # 否则空文件会照常上传 OSS 并写入日志附件
                if not att or not att.data:
                    logger.warning("附件 %s 下载为空（file_id=%s），跳过上传", fn, fid)
                    return False
                result = self.teambition.upload_attachment(task_id, att)
                if result:
                    uploaded[fid] = (result[0], fn, result[1])
                    return True
                return False
            if not self._retry(f"附件同步 {filename}", _do_upload):
                logger.warning("附件同步失败（已耗尽重试）: %s (file_id=%s)", filename, file_id)

        # Step 2: 提取并上传重现步骤中的内联图片
        inline_ids = self._extract_inline_image_ids(bug.steps)
        for file_id in inline_ids:
            if file_id in uploaded:
                continue  # 避免与 bug.files 重复上传
            logger.info("下载内联图片: file_id=%s", file_id)

            def _do_inline(fid=file_id):
                att = self.source.download_image(int(fid))
                # 0 字节视为下载失败（同 Step 1 守卫）
                if not att or not att.data:
                    logger.warning("内联图片 file#%s 下载为空，跳过上传", fid)
                    return False
                # 下载后用真实文件名检查是否已上传（download_image 已返回真实名）
                if att.filename in existing_filenames:
                    return "skip"
                result = self.teambition.upload_attachment(task_id, att)
                if result:
                    uploaded[fid] = (result[0], att.filename, result[1])
                    return True
                return False
            outcome = self._retry(f"内联图片 file#{file_id}", _do_inline)
            if outcome == "skip":
                logger.info("跳过已上传内联图片: file_id=%s", file_id)
                skipped += 1
            elif not outcome:
                logger.warning("内联图片上传失败（已耗尽重试）: file_id=%s", file_id)

        # Step 2.5: 上传评论中的媒体（图片/视频），与上述通道共用 uploaded 字典去重
        for file_id, kind in comment_file_ids.items():
            if file_id in uploaded:
                continue  # 与 bug.files 或重现步骤内联图片重复
            is_video = kind == "video"

            def _do_comment(fid=file_id, video=is_video):
                if video:
                    # download_attachment 从 Content-Disposition 拿真实文件名
                    # （如 "OTA成功后...mp4"），保留原名便于追溯
                    att = self.source.download_attachment(int(fid))
                else:
                    # download_image 命名为 image_{fid}.{ext}，与重现步骤内联一致
                    att = self.source.download_image(int(fid))
                # 0 字节视为下载失败（同 Step 1 守卫）
                if not att or not att.data:
                    logger.warning("评论附件 file#%s 下载为空，跳过上传", fid)
                    return False
                # 跨次同步去重：实际文件名可能在 existing_filenames 中
                if att.filename in existing_filenames:
                    return "skip"
                result = self.teambition.upload_attachment(task_id, att)
                if result:
                    uploaded[fid] = (result[0], att.filename, result[1])
                    return True
                return False
            outcome = self._retry(f"评论附件 file#{file_id}", _do_comment)
            if outcome == "skip":
                logger.info("跳过已上传评论附件: file_id=%s", file_id)
                skipped += 1
            elif not outcome:
                logger.warning("评论附件上传失败（已耗尽重试）: file_id=%s", file_id)

        # Step 3: 批量更新"日志附件"自定义字段（包含已有 + 新上传）
        # 只有本次真正上传了新文件才写字段。已存在任务补附件且全部跳过时，
        # 字段内容本来正确，再写一次既无意义，也可能因操作人不是任务创建人
        # 被 TB 拒绝（The operation has no permission）。
        attachment_cf_id = self.cf_ids.get("attachment", "")
        if attachment_cf_id and uploaded:
            # 合并已有附件（从 existing_filenames 保留）和新上传的
            values = []
            # 先保留已有附件记录（从任务详情 customfields 中获取）
            if existing_filenames:
                existing_values = self._get_existing_attachment_values(task_id, attachment_cf_id)
                values.extend(existing_values)
            # 追加新上传的（内部 TB 自动补全 metaString）
            for entry in uploaded.values():
                values.append({"id": entry[0], "title": entry[1]})
            if values:
                def _do_update():
                    data = self.teambition._request(
                        "POST",
                        f"/v3/task/{task_id}/customfield/{attachment_cf_id}/update",
                        json={"value": values},
                    )
                    # TB 偶发返回 HTTP 200 但 body 是错误
                    # （{"error":"Forbidden","message":"...context canceled"}），
                    # _request 只按状态码判成功，需在此校验
                    if isinstance(data, dict) and data.get("error"):
                        raise RuntimeError(
                            f"日志附件字段更新被拒: {data.get('error')} "
                            f"{data.get('message', '')}")
                    return True
                try:
                    ok = self._retry(f"日志附件字段更新 {task_id[:8]}", _do_update)
                except Exception as e:
                    ok = False
                    logger.warning("更新日志附件字段失败: %s", e)
                if ok:
                    new_count = len(uploaded)
                    total = len(values)
                    logger.info("日志附件字段已更新: %d 个文件 (新增 %d, 跳过 %d, 总计 %d)",
                                total, new_count, skipped, total)
                else:
                    logger.warning(
                        "更新日志附件字段失败（重试后仍失败；若任务由其他成员"
                        "创建，当前操作人可能无字段权限）: 任务 %s", task_id)
        return uploaded

    def _get_existing_attachment_values(self, task_id: str, cf_id: str) -> list:
        """从任务详情中获取日志附件自定义字段的已有值列表。"""
        try:
            data = self.teambition._request(
                "GET", "/v3/task/query", params={"taskId": task_id}
            )
            result = data.get("result", [])
            raw = result[0] if isinstance(result, list) and result else (
                result if isinstance(result, dict) else None)
            if not raw:
                return []
            for cf in raw.get("customfields", []):
                if cf.get("cfId") == cf_id or cf.get("customfieldId") == cf_id:
                    val = cf.get("value", [])
                    if isinstance(val, list):
                        return val
            return []
        except Exception as e:
            logger.warning(
                "读取任务 %s 的已有附件字段失败，本次跳过附件值去重校验: %s",
                task_id, e)
            return []

    def _get_existing_task_filenames(self, task_id: str) -> set:
        """获取 TB 任务已上传附件的文件名集合，用于去重。"""
        filenames = set()
        # 1. 从 works 列表获取
        try:
            works = self.teambition.list_task_works(task_id)
            for w in works:
                fn = w.get("fileName", "")
                if fn:
                    filenames.add(fn)
        except Exception as e:
            logger.warning(
                "读取任务 %s 的附件列表失败，可能重复上传同名附件: %s",
                task_id, e)
        # 2. 从日志附件自定义字段获取
        attachment_cf_id = self.cf_ids.get("attachment", "")
        if attachment_cf_id:
            existing = self._get_existing_attachment_values(task_id, attachment_cf_id)
            for item in existing:
                title = item.get("title", "") if isinstance(item, dict) else ""
                if title:
                    filenames.add(title)
        if filenames:
            logger.info("任务 %s 已有 %d 个附件: %s", task_id, len(filenames),
                        ", ".join(list(filenames)[:5]))
        return filenames

    # ── 重试机制 ──────────────────────────────────────

    def _retry(self, label: str, fn, retries: int = 0):
        """执行 fn，失败时指数退避重试。

        返回 fn 的返回值（True/False/"skip"）：
        - True / None → 成功
        - "skip"      → 跳过（不重试）
        - False       → 失败（重试）
        异常同样退避重试，最终失败返回 False。
        """
        max_attempts = retries or self.attachment_retries
        for attempt in range(1, max_attempts + 1):
            try:
                result = fn()
                if result is False and attempt < max_attempts:
                    wait = 2 ** attempt
                    logger.warning("[%s] 第%d次失败(False)，%d秒后重试",
                                   label, attempt, wait)
                    time.sleep(wait)
                    continue
                return result if result is not None else True
            except Exception as e:
                if attempt < max_attempts:
                    wait = 2 ** attempt
                    logger.warning("[%s] 第%d次失败，%d秒后重试: %s",
                                   label, attempt, wait, e)
                    time.sleep(wait)
                else:
                    logger.warning("[%s] 重试%d次后仍失败: %s",
                                   label, max_attempts, e)
        return False
