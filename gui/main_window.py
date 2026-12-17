"""主窗口：筛选面板、操作按钮、日志区、进度条、状态栏"""

import datetime
import logging
import os
import re
import sys

import yaml
from gui.qt_compat import (  # noqa: F401
    QApplication, QAbstractItemView, QCheckBox, QComboBox, QDateEdit, QFileDialog,
    QGroupBox, QHBoxLayout, QLabel, QLineEdit, QListView, QListWidget,
    QListWidgetItem, QMainWindow, QMessageBox, QProgressBar, QPushButton,
    QSpinBox, QStatusBar, QTextEdit, QVBoxLayout, QWidget, QDialog,
    pyqtSignal, QThread, QDate, QTime, QTimeEdit, Qt, QColor, QFont,
    exec_dialog, QT_VERSION, QIcon,
)

from src.config_loader import load_configs
from gui.yaml_utils import update_yaml_values
from src.utils import parse_zentao_url, parse_zentao_bug_view_id
from dingtalk.bot import DingTalkBot
from gui.config_dialog import ConfigDialog
from gui.log_handler import QtLogHandler
from gui.workers import (
    AuthTestWorker, CollabAutoSyncWorker, ListBugsWorker, ParseBugWorker,
    SyncWorker, UpdateCheckWorker, UpdateDownloadWorker,
    find_other_app_instances,
)
from gui.ui_profiles import (
    load_profiles, load_profiles_ex, save_profile, resolve_profiles,
    format_profiles_summary, load_last_selected, save_last_selected,
    load_last_vpn,
)
from gui.feature_flags import AI_ANALYSIS_UI_ENABLED

logger = logging.getLogger(__name__)

# 定时多方案之间强制间隔 10 秒：给 VPN/Wintun 网卡释放留时间，避免快速重连失败
SCHEDULED_PROFILE_INTERVAL_MS = 10000


def _single_shot(delay_ms: int, callback):
    """延迟回调（独立函数便于测试替换）。"""
    from gui.qt_compat import QTimer
    QTimer.singleShot(int(delay_ms), callback)


class MainWindow(QMainWindow):

    def __init__(self):
        super().__init__()
        # 项目根目录（兼容 PyInstaller 打包）
        try:
            import sys
            if getattr(sys, 'frozen', False):
                self._project_root = os.path.dirname(sys.executable)
                _base = sys._MEIPASS
            else:
                self._project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
                _base = self._project_root
            _vpath = os.path.join(_base, "VERSION")
            with open(_vpath, "r") as _vf:
                _ver = _vf.read().strip()
        except Exception:
            _ver = "?"
            self._project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        self.setWindowTitle(f"智能缺陷管理平台 v{_ver}")
        self.setMinimumSize(780, 550)

        # 设置窗口图标
        _icon_path = os.path.join(_base, "gui", "resources", "icon.ico")
        if os.path.exists(_icon_path):
            self.setWindowIcon(QIcon(_icon_path))
        self.resize(900, 760)
        self.setMinimumSize(820, 720)

        # 窗口居中
        screen = QApplication.primaryScreen()
        if screen:
            sg = screen.availableGeometry()
            self.move((sg.width() - self.width()) // 2,
                      (sg.height() - self.height()) // 2)

        self.config = {}
        self._worker = None
        self._log_handler = None
        # 忙碌状态快照：任务结束后按任务前的状态恢复各控件（避免把
        # 依赖开关的控件一律重新启用）
        self._busy_active = False
        self._busy_states = {}
        self._progress_watchdog = None
        self._collab_worker = None  # 协同学习后台同步线程
        self._update_check_worker = None
        self._update_download_worker = None
        self._update_bat_path = None
        self._manual_check_pending = False
        # 必须在 _build_ui 之前初始化，_on_platform_changed 会读取此值
        self._last_platform = None
        self._schedule_timer = None
        # 已触发的定时同步去重键集合（"yyyy-MM-dd:HH:mm"，每时间点当天一次）
        self._scheduled_last_run_keys = set()
        # 定时任务按方案导入：有序方案名列表；空 = 按当前界面配置
        self._schedule_profiles: list = []
        # 多方案定时导入执行链（运行时状态：queue/pre/results/current）
        self._scheduled_chain = None
        self._scheduled_profile_interval_ms = SCHEDULED_PROFILE_INTERVAL_MS
        # 当前方案的 VPN 配置（OpenConnect / Fortinet）
        self._vpn_config: dict = {}
        # 周期性更新检查：启动后 2 秒检查一次，之后按 check_interval_hours 周期复查
        self._last_update_check_ts = 0.0
        self._update_check_timer = None

        self._build_ui()
        self._start_progress_watchdog()
        self._load_style()
        self._load_config()
        # 方案下拉框：只加载列表，不自动应用任何方案
        self._refresh_ui_profiles()

        # 启动后延迟检查更新（非阻塞）
        from gui.qt_compat import QTimer
        QTimer.singleShot(2000, self._check_for_updates)
        self._start_periodic_update_check()

    def closeEvent(self, event):
        """窗口关闭时清理后台线程

        所有线程等待超时后拒绝关闭并提示，避免 QThread 运行中被销毁崩溃
        （"QThread: Destroyed while thread is still running"）。
        """
        running = []
        for th in (self._update_download_worker,
                   self._update_check_worker, self._worker,
                   self._collab_worker):
            if th is not None and th.isRunning():
                th.wait(3000)
                if th.isRunning():
                    running.append(th)
        if running:
            QMessageBox.warning(
                self, "任务进行中",
                "仍有后台任务正在执行（如同步/列出/更新），"
                "请等待任务完成后再关闭窗口。")
            event.ignore()
            return
        event.accept()

    # ── UI 构建 ───────────────────────────────────────

    def _build_ui(self):
        central = QWidget()
        self.setCentralWidget(central)
        layout = QVBoxLayout(central)
        layout.setSpacing(8)

        # 筛选面板
        layout.addWidget(self._build_filter_panel())

        # 操作按钮
        layout.addLayout(self._build_action_buttons())

        # 日志区
        self.log_text = QTextEdit()
        self.log_text.setReadOnly(True)
        self.log_text.setFont(QFont("Consolas", 10))
        self.log_text.setPlaceholderText("操作日志将显示在此处...")
        layout.addWidget(self.log_text, stretch=1)

        # 进度条
        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.setTextVisible(True)
        layout.addWidget(self.progress_bar)

        # 状态栏
        self.status_bar = QStatusBar()
        self.setStatusBar(self.status_bar)
        self.status_label = QLabel("就绪")
        self.status_bar.addPermanentWidget(self.status_label)

    def _build_filter_panel(self):
        group = QGroupBox("筛选条件")
        grid = QVBoxLayout(group)
        grid.setSpacing(6)

        # 第0行：源平台选择器
        platform_row = QHBoxLayout()
        platform_row.addWidget(QLabel("源平台:"))
        self.filter_platform = QComboBox()
        self.filter_platform.addItems(["禅道", "外部TB"])
        self.filter_platform.setMaximumWidth(120)
        self.filter_platform.currentIndexChanged.connect(self._on_platform_changed)
        platform_row.addWidget(self.filter_platform)

        self.platform_arrow = QLabel("→ Teambition")
        self.platform_arrow.setStyleSheet("color: #666; font-weight: bold;")
        platform_row.addWidget(self.platform_arrow)
        platform_row.addStretch()

        # 界面方案：下拉选择即恢复；保存按钮弹窗命名（本行最右侧）
        self.cmb_ui_profile = QComboBox()
        self.cmb_ui_profile.setMinimumWidth(150)
        self.cmb_ui_profile.setMaximumWidth(220)
        self.cmb_ui_profile.setToolTip("选择已保存的界面方案，立即恢复对应参数")
        self.cmb_ui_profile.currentIndexChanged.connect(
            self._on_ui_profile_selected)
        platform_row.addWidget(self.cmb_ui_profile)

        self.btn_save_profile = QPushButton("保存方案")
        self.btn_save_profile.setFixedSize(76, 28)
        self.btn_save_profile.setStyleSheet(
            "QPushButton { padding: 2px; font-size: 12px; border-radius: 3px; }"
        )
        self.btn_save_profile.setToolTip(
            "保存当前产品ID/模块ID/状态/指派人/服务器地址/账号密码为方案")
        self.btn_save_profile.clicked.connect(self._on_save_profile)
        platform_row.addWidget(self.btn_save_profile)

        # 另存为：仅当当前已关联某个已保存方案时可用
        self.btn_save_profile_as = QPushButton("另存为")
        self.btn_save_profile_as.setFixedSize(64, 28)
        self.btn_save_profile_as.setStyleSheet(
            "QPushButton { padding: 2px; font-size: 12px; border-radius: 3px; }"
        )
        self.btn_save_profile_as.setToolTip(
            "将当前界面配置另存为一个新方案")
        self.btn_save_profile_as.clicked.connect(self._on_save_profile_as)
        self.btn_save_profile_as.setEnabled(False)
        platform_row.addWidget(self.btn_save_profile_as)

        # VPN：方案级配置（需要 VPN 才能读取的方案）
        self.btn_vpn = QPushButton("VPN: 关闭")
        self.btn_vpn.setFixedSize(88, 28)
        self.btn_vpn.setStyleSheet(
            "QPushButton { padding: 2px; font-size: 12px; border-radius: 3px; }"
        )
        self.btn_vpn.setToolTip("为当前方案配置 VPN（OpenConnect / Fortinet）")
        self.btn_vpn.clicked.connect(self._on_vpn_settings)
        platform_row.addWidget(self.btn_vpn)

        grid.addLayout(platform_row)

        # 第0行：URL 自动解析
        row0 = QHBoxLayout()
        self.lbl_url = QLabel("禅道Bug页面地址:")
        row0.addWidget(self.lbl_url)
        self.filter_url = QLineEdit()
        self.filter_url.setPlaceholderText(
            "粘贴禅道Bug列表页地址，自动解析产品ID和模块，"
            "如 https://zentao.xxx.com/zentao/bug-browse-11--byModule-122.html"
        )
        self.filter_url.returnPressed.connect(self._on_parse_url)
        row0.addWidget(self.filter_url, stretch=1)

        self.btn_parse_url = QPushButton("解析")
        self.btn_parse_url.setFixedSize(48, 28)
        self.btn_parse_url.setStyleSheet(
            "QPushButton { padding: 2px; font-size: 12px; border-radius: 3px; }"
        )
        self.btn_parse_url.setToolTip("解析URL中的产品ID、项目ID和模块")
        self.btn_parse_url.clicked.connect(self._on_parse_url)
        row0.addWidget(self.btn_parse_url)
        grid.addLayout(row0)

        # 第一行：产品ID、禅道项目ID(模块)
        row1 = QHBoxLayout()
        self.lbl_product = QLabel("产品ID:")
        row1.addWidget(self.lbl_product)
        self.filter_product = QLineEdit()
        self.filter_product.setPlaceholderText("数字ID，逗号分隔多个")
        self.filter_product.setMaximumWidth(140)
        self.filter_product.setToolTip("禅道产品ID，支持多个用逗号分隔（如 11,20）")
        row1.addWidget(self.filter_product)

        self.lbl_module = QLabel("模块ID:")
        row1.addWidget(self.lbl_module)
        self.filter_module = QLineEdit()
        self.filter_module.setPlaceholderText("数字ID，逗号分隔，含子模块")
        self.filter_module.setMaximumWidth(200)
        self.filter_module.setToolTip("禅道模块ID（网页 byModule-{ID}），自动包含全部子模块")
        row1.addWidget(self.filter_module)

        # 项目/执行ID（可选）：禅道产品接口只返回未挂项目的缺陷，
        # 填写项目/执行ID 可把挂在该项目下的缺陷一起拉取
        self.lbl_zt_project = QLabel("项目/执行ID:")
        row1.addWidget(self.lbl_zt_project)
        self.filter_zt_project = QLineEdit()
        self.filter_zt_project.setPlaceholderText(
            "自动解析，可手动填写（逗号分隔多个）")
        self.filter_zt_project.setMaximumWidth(180)
        self.filter_zt_project.setToolTip(
            "可粘贴缺陷查看地址自动解析，也可手动填写项目/执行ID"
            "（逗号分隔多个）。产品接口只返回未挂项目的缺陷，"
            "填写后会把这些项目下的缺陷一并拉取")
        row1.addWidget(self.filter_zt_project)

        # 状态：固定三个选项，对应 status_code 动态获取
        # "激活" = 任务为打开状态（active/confirmed/opened 等所有未关闭状态）
        # "已关闭" = 任务为关闭/已解决（closed/resolved）
        # "激活+已关闭" = 不筛选
        # _status_code_map: 显示名 → [code1, code2, ...]
        # 兜底用标准 ZenTao 状态码，连接成功后会用 fetch_status_codes 自适应
        # 默认选项："激活"（所有打开的任务）
        self._status_code_map = {
            "激活": ["active", "confirmed", "delay", "postponed"],
            "已关闭": ["closed", "resolved"],
            "激活+已关闭": ["active", "confirmed", "delay", "postponed",
                           "closed", "resolved"],
        }

        self.lbl_status = QLabel("状态:")
        row1.addWidget(self.lbl_status)
        self.filter_status = QComboBox()
        self.filter_status.addItems(list(self._status_code_map.keys()))
        self.filter_status.setCurrentIndex(0)  # 默认 "激活"
        self.filter_status.setMinimumWidth(100)
        self.filter_status.setMaximumWidth(160)
        self.filter_status.setToolTip(
            "激活 = 所有未关闭状态（含 active/confirmed/delay/postponed）；"
            "已关闭 = resolved/closed")
        row1.addWidget(self.filter_status)
        row1.addStretch()
        grid.addLayout(row1)

        # 第二行：指派人列表（可添加/删除/双击编辑）
        row2 = QHBoxLayout()
        row2.addWidget(QLabel("指派人:"))
        self.filter_assigned = QListWidget()
        self.filter_assigned.setMaximumHeight(72)
        self.filter_assigned.setFlow(QListView.LeftToRight)
        self.filter_assigned.setWrapping(True)
        self.filter_assigned.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.filter_assigned.setEditTriggers(
            QAbstractItemView.DoubleClicked | QAbstractItemView.EditKeyPressed
        )
        self.filter_assigned.itemChanged.connect(self._on_assigned_item_changed)
        row2.addWidget(self.filter_assigned, stretch=1)

        # 指派人操作按钮（竖向）
        assigned_btns = QVBoxLayout()
        assigned_btns.setSpacing(2)
        self.btn_add_assigned = QPushButton("添加")
        self.btn_add_assigned.setFixedSize(40, 26)
        self.btn_add_assigned.setStyleSheet(
            "QPushButton { padding: 1px; font-size: 11px; border-radius: 3px; }"
        )
        self.btn_add_assigned.setToolTip("添加指派人")
        self.btn_add_assigned.clicked.connect(self._on_add_assigned)
        assigned_btns.addWidget(self.btn_add_assigned)

        self.btn_del_assigned = QPushButton("删除")
        self.btn_del_assigned.setFixedSize(40, 26)
        self.btn_del_assigned.setStyleSheet(
            "QPushButton { padding: 1px; font-size: 11px; border-radius: 3px; }"
        )
        self.btn_del_assigned.setToolTip("删除选中项")
        self.btn_del_assigned.clicked.connect(self._on_del_assigned)
        assigned_btns.addWidget(self.btn_del_assigned)

        self.btn_toggle_assigned = QPushButton("全选")
        self.btn_toggle_assigned.setFixedSize(40, 26)
        self.btn_toggle_assigned.setStyleSheet(
            "QPushButton { padding: 1px; font-size: 11px; border-radius: 3px; }"
        )
        self.btn_toggle_assigned.setToolTip("全选 / 反选指派人")
        self.btn_toggle_assigned.clicked.connect(self._on_toggle_assigned)
        assigned_btns.addWidget(self.btn_toggle_assigned)
        row2.addLayout(assigned_btns)
        grid.addLayout(row2)

        # 第三行：源平台配置
        self.source_group = QGroupBox("禅道配置")
        zt_form = QHBoxLayout()
        zt_form.addWidget(QLabel("服务器地址:"))
        self.edit_zentao_base_url = QLineEdit()
        self.edit_zentao_base_url.setPlaceholderText("https://zentao.xxx.com/zentao")
        zt_form.addWidget(self.edit_zentao_base_url, stretch=1)

        zt_form.addWidget(QLabel("账号:"))
        self.edit_zentao_account = QLineEdit()
        self.edit_zentao_account.setPlaceholderText("禅道登录账号")
        zt_form.addWidget(self.edit_zentao_account)

        zt_form.addWidget(QLabel("密码:"))
        self.edit_zentao_password = QLineEdit()
        self.edit_zentao_password.setEchoMode(QLineEdit.Password)
        self.edit_zentao_password.setPlaceholderText("密码")
        zt_form.addWidget(self.edit_zentao_password)
        self.source_group.setLayout(zt_form)
        grid.addWidget(self.source_group)

        # 第四行：Teambition 配置
        tb_group = QGroupBox("Teambition 配置")
        tb_form = QHBoxLayout()
        tb_form.setSpacing(2)
        tb_form.setContentsMargins(4, 4, 4, 4)

        tb_form.addWidget(QLabel("TB执行人:"))
        self.cmb_executor_mode = QComboBox()
        self.cmb_executor_mode.addItems(["自动", "指定人员"])
        self.cmb_executor_mode.currentIndexChanged.connect(self._on_executor_mode_changed)
        self.cmb_executor_mode.setMaximumWidth(100)
        tb_form.addWidget(self.cmb_executor_mode)

        self.edit_executor_name = QLineEdit()
        self.edit_executor_name.setPlaceholderText("中文名或UUID")
        self.edit_executor_name.setMaximumWidth(120)
        self.edit_executor_name.setVisible(False)
        tb_form.addWidget(self.edit_executor_name)

        tb_form.addSpacing(16)

        tb_form.addWidget(QLabel("创建人:"))
        self.edit_tb_creator = QLineEdit()
        self.edit_tb_creator.setPlaceholderText("中文名")
        self.edit_tb_creator.setMaximumWidth(120)
        tb_form.addWidget(self.edit_tb_creator)

        tb_form.addSpacing(16)

        tb_form.addWidget(QLabel("备用创建人:"))
        self.edit_tb_creator_id = QLineEdit()
        self.edit_tb_creator_id.setPlaceholderText("中文名或UUID")
        self.edit_tb_creator_id.setMaximumWidth(120)
        tb_form.addWidget(self.edit_tb_creator_id)

        tb_form.addSpacing(16)

        tb_form.addWidget(QLabel("参与者:"))
        self.edit_tb_participants = QLineEdit()
        self.edit_tb_participants.setPlaceholderText("多人用逗号分隔")
        self.edit_tb_participants.setMaximumWidth(200)
        tb_form.addWidget(self.edit_tb_participants)

        tb_form.addSpacing(16)

        tb_form.addWidget(QLabel("所属项目:"))
        self.edit_tb_belong_project = QLineEdit()
        self.edit_tb_belong_project.setPlaceholderText("项目名")
        self.edit_tb_belong_project.setMaximumWidth(120)
        tb_form.addWidget(self.edit_tb_belong_project)

        tb_form.addStretch()
        tb_group.setLayout(tb_form)
        grid.addWidget(tb_group)

        # 第四行：日期范围
        row4 = QHBoxLayout()
        row4.addWidget(QLabel("日期筛选:"))
        self.filter_date_mode = QComboBox()
        self.filter_date_mode.addItems(["全部", "指定时间段"])
        self.filter_date_mode.currentIndexChanged.connect(self._on_date_mode_changed)
        row4.addWidget(self.filter_date_mode)

        self.filter_date_from = QDateEdit()
        self.filter_date_from.setCalendarPopup(True)
        self.filter_date_from.setDisplayFormat("yyyy-MM-dd")
        self.filter_date_from.setMinimumDate(QDate(2000, 1, 1))
        self.filter_date_from.setSpecialValueText("不限")
        self.filter_date_from.setDate(QDate.currentDate())
        self.filter_date_from.setMaximumWidth(130)
        self.filter_date_from_label = QLabel("起始:")
        row4.addWidget(self.filter_date_from_label)
        row4.addWidget(self.filter_date_from)

        self.filter_date_to = QDateEdit()
        self.filter_date_to.setCalendarPopup(True)
        self.filter_date_to.setDisplayFormat("yyyy-MM-dd")
        self.filter_date_to.setMinimumDate(QDate(2000, 1, 1))
        self.filter_date_to.setSpecialValueText("不限")
        self.filter_date_to.setDate(QDate.currentDate())
        self.filter_date_to.setMaximumWidth(130)
        self.filter_date_to_label = QLabel("截止:")
        row4.addWidget(self.filter_date_to_label)
        row4.addWidget(self.filter_date_to)

        # 默认隐藏日期选择器
        self._on_date_mode_changed(0)

        row4.addStretch()
        grid.addLayout(row4)

        return group

    def _build_action_buttons(self):
        layout = QVBoxLayout()
        layout.setSpacing(4)

        # 第一行：操作按钮
        btn_row = QHBoxLayout()

        self.btn_list = QPushButton("列出Bug")
        self.btn_list.setToolTip("获取禅道Bug列表（不需要Teambition认证）")
        self.btn_list.clicked.connect(self._on_list_bugs)

        self.btn_dryrun = QPushButton("试运行")
        self.btn_dryrun.setToolTip("预览同步结果，不实际创建任务")
        self.btn_dryrun.clicked.connect(self._on_dry_run)

        self.btn_sync = QPushButton("正式同步")
        self.btn_sync.setObjectName("btnSync")
        self.btn_sync.setToolTip("正式同步缺陷到Teambition")
        self.btn_sync.clicked.connect(self._on_full_sync)

        self.btn_test = QPushButton("连接测试")
        self.btn_test.setObjectName("btnTest")
        self.btn_test.setToolTip("测试源平台和Teambition连接是否正常")
        self.btn_test.clicked.connect(self._on_test_auth)

        self.btn_config = QPushButton("配置")
        self.btn_config.setObjectName("btnConfig")
        self.btn_config.setToolTip("编辑高级配置")
        self.btn_config.clicked.connect(self._on_config)

        self.btn_update = QPushButton("检查更新")
        self.btn_update.setObjectName("btnUpdate")
        self.btn_update.setToolTip("检查是否有新版本")
        self.btn_update.clicked.connect(self._on_manual_check_update)

        for btn in [self.btn_list, self.btn_dryrun, self.btn_sync,
                     self.btn_test, self.btn_config, self.btn_update]:
            btn_row.addWidget(btn)

        layout.addLayout(btn_row)

        # 第二行：同步选项开关
        sync_row = QHBoxLayout()
        sync_row.setSpacing(12)

        self.chk_reopen = QCheckBox("重新打开任务")
        self.chk_reopen.setToolTip("同步时若TB任务已关闭，自动重新打开并同步最新评论和附件")
        self.chk_reopen.stateChanged.connect(self._save_reopen_switch)

        sync_row.addWidget(self.chk_reopen)
        sync_row.addStretch()
        layout.addLayout(sync_row)

        # 第三行：AI 分析开关
        ai_row = QHBoxLayout()
        ai_row.setSpacing(12)

        self.chk_ai_analysis = QCheckBox("开启AI分析日志")
        self.chk_ai_analysis.setToolTip("同步后自动下载DRC日志并调用LLM分析，结果写入TB评论")
        self.chk_ai_analysis.stateChanged.connect(self._on_ai_switch_changed)
        if not AI_ANALYSIS_UI_ENABLED:
            self.chk_ai_analysis.setChecked(False)
            self.chk_ai_analysis.setEnabled(False)

        self.chk_fault_pattern = QCheckBox("故障模式库")
        self.chk_fault_pattern.setToolTip("匹配已知故障模式（倾斜误触发、抱起未恢复等），提供根因提示")
        self.chk_fault_pattern.stateChanged.connect(lambda: self._save_ai_switches())

        self.chk_specialized_prompt = QCheckBox("模块化提示词")
        self.chk_specialized_prompt.setToolTip("根据缺陷类别（算法/嵌入式/IOT/应用等）使用专业化分析提示词")
        self.chk_specialized_prompt.stateChanged.connect(lambda: self._save_ai_switches())

        self.chk_knowledge_base = QCheckBox("RAG知识库")
        self.chk_knowledge_base.setToolTip("从历史分析中检索相似案例作为参考，越用越准")
        self.chk_knowledge_base.stateChanged.connect(lambda: self._save_ai_switches())

        for chk in [self.chk_ai_analysis, self.chk_fault_pattern,
                     self.chk_specialized_prompt, self.chk_knowledge_base]:
            ai_row.addWidget(chk)

        ai_row.addStretch()
        layout.addLayout(ai_row)

        # 第四行：定时同步
        schedule_row = QHBoxLayout()
        schedule_row.setSpacing(12)

        self.chk_scheduled = QCheckBox("启用定时同步")
        self.chk_scheduled.setToolTip("每周指定日期到点自动执行导入同步")
        self.chk_scheduled.stateChanged.connect(self._on_scheduled_switch_changed)

        self.time_schedule = QTimeEdit()
        self.time_schedule.setDisplayFormat("HH:mm")
        self.time_schedule.setToolTip("设定自动同步的时间点")
        self.time_schedule.setEnabled(False)
        self.time_schedule.timeChanged.connect(self._save_scheduled_config)

        self.chk_scheduled_notify = QCheckBox("完成后弹出提示")
        self.chk_scheduled_notify.setToolTip("定时同步完成后弹窗提示结果")
        self.chk_scheduled_notify.setEnabled(False)
        self.chk_scheduled_notify.stateChanged.connect(lambda: self._save_scheduled_config())

        # 第二时间点：勾选后当天在该时间再触发一次（最多两个时间点）
        self.chk_time2 = QCheckBox("第二时间")
        self.chk_time2.setToolTip("勾选后每天/每周同步日会在两个时间点各同步一次")
        self.chk_time2.setEnabled(False)
        self.chk_time2.stateChanged.connect(self._on_time2_changed)

        self.time_schedule2 = QTimeEdit()
        self.time_schedule2.setDisplayFormat("HH:mm")
        self.time_schedule2.setToolTip("第二个同步时间点")
        self.time_schedule2.setTime(QTime(18, 0))  # 默认时间点
        self.time_schedule2.setEnabled(False)
        self.time_schedule2.timeChanged.connect(self._save_scheduled_config)

        schedule_row.addWidget(self.chk_scheduled)
        schedule_row.addWidget(self.time_schedule)
        schedule_row.addWidget(self.chk_scheduled_notify)
        schedule_row.addWidget(self.chk_time2)
        schedule_row.addWidget(self.time_schedule2)

        # 定时导入方案选择框：未选择时按当前界面配置执行
        schedule_row.addWidget(QLabel("定时导入方案:"))
        self.btn_schedule_profiles = QPushButton("（按当前界面配置）")
        self.btn_schedule_profiles.setToolTip(
            "选择定时任务要导入的方案（可多选并按顺序执行）；\n"
            "未选择时按当前界面配置导入")
        self.btn_schedule_profiles.clicked.connect(
            self._on_select_schedule_profiles)
        schedule_row.addWidget(self.btn_schedule_profiles)

        schedule_row.addStretch()
        layout.addLayout(schedule_row)

        # 同步周期：每天 / 每周（周几选择，1=周一 ... 7=周日）
        weekday_row = QHBoxLayout()
        weekday_row.setSpacing(8)
        self.lbl_schedule_days = QLabel("同步周期:")
        weekday_row.addWidget(self.lbl_schedule_days)
        self.cmb_schedule_mode = QComboBox()
        self.cmb_schedule_mode.addItems(["每天", "每周"])
        self.cmb_schedule_mode.currentIndexChanged.connect(self._on_schedule_mode_changed)
        weekday_row.addWidget(self.cmb_schedule_mode)
        self.chk_weekdays = []
        for name in ("周一", "周二", "周三", "周四", "周五", "周六", "周日"):
            chk = QCheckBox(name)
            chk.setEnabled(False)
            chk.stateChanged.connect(lambda _=0: self._save_scheduled_config())
            self.chk_weekdays.append(chk)
            weekday_row.addWidget(chk)
        weekday_row.addStretch()
        layout.addLayout(weekday_row)

        return layout

    # ── 样式 ──────────────────────────────────────────

    def _load_style(self):
        # 优先从 exe 同级目录加载（打包模式），其次从包内路径加载
        candidates = [
            os.path.join(os.path.dirname(sys.executable),
                         "gui", "resources", "style.qss"),
            os.path.join(
                os.path.dirname(__file__), "resources", "style.qss"
            ),
        ]
        for qss_path in candidates:
            if os.path.exists(qss_path):
                with open(qss_path, "r", encoding="utf-8") as f:
                    self.setStyleSheet(f.read())
                return

    # ── 配置加载 ──────────────────────────────────────

    def _load_config(self):
        try:
            config_dir = os.path.join(self._project_root, "configs")
            self.config = load_configs(config_dir)
            self._populate_filters()
            self._init_dingtalk()
            self._check_classifier_config()
            self._check_ai_analysis_config()
            self._load_ai_switches()
            # 协同学习启动自动拉取
            self._start_collab_auto_pull()
            self._load_scheduled_config()
            # 启动定时同步检查器（每分钟检查一次）
            self._start_schedule_timer()
            # 状态栏显示当前平台链路
            source_cfg = self.config.get("source", {})
            platform = source_cfg.get("platform", "zentao")
            platform_name = {"teambition": "外部TB"}.get(platform, "禅道")
            self.status_label.setText(f"源: {platform_name} → 目标: Teambition")
        except FileNotFoundError as e:
            self.status_label.setText(f"配置未找到: {e}")
            self._log(f"配置加载失败: {e}", "ERROR")
            QMessageBox.critical(
                self, "配置未找到",
                f"找不到配置文件：\n{e}\n\n"
                f"请检查程序目录下的 configs/ 是否完整。")
        except Exception as e:
            # YAML 语法/权限错误等：明确提示，避免启动崩溃且无信息
            logger.exception("配置加载失败")
            self.status_label.setText("配置加载失败")
            self._log(f"配置加载失败: {e}", "ERROR")
            QMessageBox.critical(
                self, "配置加载失败",
                f"无法加载配置文件：\n{e}\n\n"
                f"请检查 configs/ 目录下的 YAML 格式（缩进/冒号/引号）。")

    def _check_classifier_config(self):
        """检查分类器 LLM 配置是否完整，缺失则提示并打开配置界面"""
        cls_cfg = self.config.get("classifier", {})
        if "classifier" in cls_cfg and "llm" not in cls_cfg:
            cls_cfg = cls_cfg["classifier"]

        if not cls_cfg.get("enabled", True):
            return

        llm_cfg = cls_cfg.get("llm", {})
        if not llm_cfg.get("enabled", False):
            return

        missing = []
        if not (llm_cfg.get("base_url") or "").strip():
            missing.append("API地址")
        if not (llm_cfg.get("api_key") or "").strip():
            missing.append("API Key")

        if not missing:
            return

        items = "、".join(missing)
        reply = QMessageBox.warning(
            self, "分类器配置不完整",
            f"LLM 大模型分类已启用，但以下配置未填写：\n\n"
            f"  {items}\n\n"
            f"请先在「分类器」页面填写 LLM 配置信息。\n"
            f"是否现在打开配置界面？",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.Yes,
        )
        if reply == QMessageBox.Yes:
            self._on_config()

    def _check_ai_analysis_config(self):
        """检查 AI 分析配置状态，在状态栏显示"""
        if not AI_ANALYSIS_UI_ENABLED:
            return
        ai_cfg = self.config.get("ai_analysis", {})
        if ai_cfg.get("enabled"):
            cls_cfg = self.config.get("classifier", {})
            if "classifier" in cls_cfg and "llm" not in cls_cfg:
                cls_cfg = cls_cfg["classifier"]
            llm_cfg = cls_cfg.get("llm", {})
            if not (llm_cfg.get("api_key") or "").strip():
                reply = QMessageBox.warning(
                    self, "AI分析配置不完整",
                    "AI 日志分析已启用，但分类器 LLM 的 API Key 未配置。\n"
                    "AI 分析需要 LLM 支持，请先在「分类器」页面配置 LLM。\n\n"
                    "是否现在打开配置界面？",
                    QMessageBox.Yes | QMessageBox.No,
                    QMessageBox.Yes,
                )
                if reply == QMessageBox.Yes:
                    self._on_config()

    def _load_ai_switches(self):
        """从配置文件加载开关状态，全部默认关闭"""
        # 重新打开任务开关（默认关闭）
        sync_cfg = self.config.get("sync", {})
        self.chk_reopen.blockSignals(True)
        self.chk_reopen.setChecked(bool(sync_cfg.get("reactivate_closed", False)))
        self.chk_reopen.blockSignals(False)

        # AI 日志分析开关（默认关闭）
        ai_cfg = self.config.get("ai_analysis", {})
        self.chk_ai_analysis.blockSignals(True)
        self.chk_ai_analysis.setChecked(bool(ai_cfg.get("enabled", False)))
        self.chk_ai_analysis.blockSignals(False)

        import yaml
        for chk, rel_path, key in [
            (self.chk_fault_pattern, "fault_patterns.yaml", "enabled"),
            (self.chk_specialized_prompt, "prompts.yaml", "enabled"),
        ]:
            try:
                yaml_path = os.path.join(self._project_root, "configs", rel_path)
                with open(yaml_path, "r", encoding="utf-8") as f:
                    cfg = yaml.safe_load(f) or {}
                chk.blockSignals(True)
                chk.setChecked(bool(cfg.get(key, False)))
                chk.blockSignals(False)
            except Exception:
                chk.blockSignals(True)
                chk.setChecked(False)
                chk.blockSignals(False)

        kb_cfg = ai_cfg.get("knowledge_base", {})
        self.chk_knowledge_base.blockSignals(True)
        self.chk_knowledge_base.setChecked(bool(kb_cfg.get("enabled", False)))
        self.chk_knowledge_base.blockSignals(False)

        if not AI_ANALYSIS_UI_ENABLED:
            self._force_ai_analysis_ui_off()

        # AI 关闭时禁用子开关
        self._update_ai_sub_switches()

    def _save_reopen_switch(self):
        """保存重新打开任务开关到 sync.yaml，并同步更新内存配置"""
        import yaml
        from gui.yaml_utils import update_yaml_values
        sync_path = os.path.join(self._project_root, "configs", "sync.yaml")
        enabled = self.chk_reopen.isChecked()
        try:
            update_yaml_values(sync_path, {"reactivate_closed": enabled})
            # 同步更新内存配置，确保开关实时生效
            self.config.setdefault("sync", {})["reactivate_closed"] = enabled
        except Exception as e:
            logger.warning("保存重新打开任务开关失败: %s", e)
            self.status_label.setText(
                f"设置保存失败：重新打开任务开关未写入 sync.yaml（{e}）")

    def _force_ai_analysis_ui_off(self):
        """AI 分析暂时停用：强制关闭总开关并禁用相关控件。"""
        if AI_ANALYSIS_UI_ENABLED:
            return
        self.chk_ai_analysis.blockSignals(True)
        self.chk_ai_analysis.setChecked(False)
        self.chk_ai_analysis.blockSignals(False)
        self.chk_ai_analysis.setEnabled(False)
        self.config.setdefault("ai_analysis", {})["enabled"] = False
        for chk in (self.chk_fault_pattern, self.chk_specialized_prompt,
                    self.chk_knowledge_base):
            chk.setEnabled(False)

    def _on_ai_switch_changed(self, state):
        """AI 分析总开关变化时更新子开关可用性"""
        if not AI_ANALYSIS_UI_ENABLED:
            self._force_ai_analysis_ui_off()
            self._save_ai_switches()
            return
        self._update_ai_sub_switches()
        self._save_ai_switches()

    def _update_ai_sub_switches(self):
        """AI 总开关关闭时禁用子开关"""
        enabled = (AI_ANALYSIS_UI_ENABLED
                   and self.chk_ai_analysis.isChecked())
        for chk in [self.chk_fault_pattern, self.chk_specialized_prompt,
                     self.chk_knowledge_base]:
            chk.setEnabled(enabled)

    def _save_ai_switches(self):
        """将 AI 开关状态保存到配置文件"""
        from gui.yaml_utils import update_yaml_values

        # AI 分析总开关 → ai_analysis.yaml
        if not AI_ANALYSIS_UI_ENABLED:
            self._force_ai_analysis_ui_off()
        ai_enabled = (AI_ANALYSIS_UI_ENABLED
                      and self.chk_ai_analysis.isChecked())
        ai_path = os.path.join(self._project_root, "configs", "ai_analysis.yaml")
        if os.path.exists(ai_path):
            update_yaml_values(ai_path, {"enabled": ai_enabled})
        self.config.setdefault("ai_analysis", {})["enabled"] = ai_enabled

        # 故障模式库 → fault_patterns.yaml
        fp_path = os.path.join(self._project_root, "configs", "fault_patterns.yaml")
        if os.path.exists(fp_path):
            update_yaml_values(fp_path, {"enabled": self.chk_fault_pattern.isChecked()})

        # 模块化提示词 → prompts.yaml
        prompt_path = os.path.join(self._project_root, "configs", "prompts.yaml")
        if os.path.exists(prompt_path):
            update_yaml_values(prompt_path, {"enabled": self.chk_specialized_prompt.isChecked()})

        # RAG 知识库 → ai_analysis.yaml
        # 只写子开关自身状态：与总开关做 AND 会在关闭 AI 时把用户
        # 单独开启的 RAG 设置永久清掉
        kb_enabled = self.chk_knowledge_base.isChecked()
        if os.path.exists(ai_path):
            update_yaml_values(ai_path, {"knowledge_base.enabled": kb_enabled})
        self.config.setdefault("ai_analysis", {}).setdefault("knowledge_base", {})["enabled"] = kb_enabled

        # 更新状态栏
        parts = []
        if ai_enabled:
            parts.append("AI分析:开")
            if self.chk_fault_pattern.isChecked():
                parts.append("模式库")
            if self.chk_specialized_prompt.isChecked():
                parts.append("专业提示词")
            if self.chk_knowledge_base.isChecked():
                parts.append("知识库")
        else:
            parts.append("AI分析:关")
        self.status_label.setText(" | ".join(parts))

    def _init_dingtalk(self):
        """根据配置初始化钉钉机器人（强制启用，只要有 webhook 就发送）"""
        self._dingtalk_bot = None
        dt_cfg = self.config.get("dingtalk", {})
        if dt_cfg.get("webhook_url"):
            try:
                self._dingtalk_bot = DingTalkBot(
                    webhook_url=dt_cfg["webhook_url"],
                    secret=dt_cfg.get("secret", ""),
                )
                from urllib.parse import urlparse
                host = urlparse(dt_cfg["webhook_url"]).netloc or "(invalid)"
                logger.info("钉钉通知已启用（webhook: %s）", host)
            except Exception as e:
                logger.warning("钉钉机器人初始化失败: %s", e)
        else:
            logger.warning(
                "钉钉通知未启用：%s 未配置 webhook_url",
                os.path.join(self._project_root, "configs", "dingtalk.yaml"))

    def _start_collab_auto_pull(self):
        """启动协同学习自动拉取（延迟执行，等待组件初始化完成）。"""
        cl_cfg = self.config.get("ai_analysis", {}).get("collaborative_learning", {})
        if not cl_cfg.get("enabled", True) or not cl_cfg.get("auto_pull", True):
            return
        if not cl_cfg.get("github_token", ""):
            return

        from gui.qt_compat import QTimer
        # 启动自动拉取：单发定时器（重入保护——配置保存后 _load_config
        # 会再次调用本函数，QTimer.singleShot 会叠加多个待触发回调）
        if getattr(self, "_collab_pull_timer", None) is not None:
            self._collab_pull_timer.stop()
            self._collab_pull_timer.deleteLater()
        self._collab_pull_timer = QTimer(self)
        self._collab_pull_timer.setSingleShot(True)
        self._collab_pull_timer.timeout.connect(self._do_collab_auto_pull)
        self._collab_pull_timer.start(5000)

        # 定时推送：每小时检查一次。
        # 重入保护：配置对话框保存后 _load_config 会再次调用本函数，
        # 旧定时器先停止再新建，避免定时器叠加导致重复 push
        self._collab_sync_interval_hours = cl_cfg.get("sync_interval_hours", 168)
        if getattr(self, "_collab_sync_timer", None) is not None:
            self._collab_sync_timer.stop()
            self._collab_sync_timer.deleteLater()
        self._collab_sync_timer = QTimer(self)
        self._collab_sync_timer.timeout.connect(self._do_collab_periodic_sync)
        self._collab_sync_timer.start(3600 * 1000)  # 每小时检查

    def _do_collab_auto_pull(self):
        """后台自动拉取共享数据（QThread：网络超时 15~60s，不能占用 GUI 线程）"""
        self._start_collab_worker("pull")

    def _do_collab_periodic_sync(self):
        """定时检查是否需要推送（QThread）"""
        self._start_collab_worker("push")

    def _start_collab_worker(self, action: str):
        if self._collab_worker is not None and self._collab_worker.isRunning():
            logger.info("协同学习同步仍在进行，跳过本次 %s", action)
            return
        worker = CollabAutoSyncWorker(
            self.config.get("ai_analysis", {}), action, parent=self)
        worker.log.connect(lambda msg, level="INFO": self._log(msg, level))
        # 捕获 worker 本体回调：避免旧线程的完成信号（队列延迟）误删新线程
        worker.finished.connect(
            lambda w=worker: self._on_collab_worker_finished(w))
        self._collab_worker = worker
        worker.start()

    def _on_collab_worker_finished(self, worker):
        if self._collab_worker is worker:
            self._collab_worker = None
        worker.deleteLater()

    def _on_platform_changed(self, index: int, save_current: bool = True):
        """源平台切换时更新界面标签、提示文字、字段值"""
        platform_map = {0: "禅道", 1: "外部TB"}
        platform = platform_map.get(index, "禅道")
        is_teambition = (index == 1)

        self.source_group.setTitle(f"{platform}配置")
        if is_teambition:
            self.lbl_url.setText("外部TB缺陷列表地址:")
            self.filter_url.setPlaceholderText(
                "粘贴外部TB缺陷列表网址，自动解析项目ID，"
                "如 https://www.teambition.com/project/xxx/bug/section/all"
            )
            self.btn_parse_url.setToolTip("解析外部TB网址中的项目ID")
            self.btn_list.setText("列出缺陷")
            self.btn_list.setToolTip("获取外部TB缺陷列表")
            self.lbl_module.setText("项目ID:")
            self.filter_module.setPlaceholderText("从网址自动解析，逗号分隔多个")
            self.filter_module.setToolTip("外部TB项目ID，支持多个用逗号分隔")
            self.edit_zentao_base_url.setPlaceholderText(
                "https://www.teambition.com")
            self.edit_zentao_account.setPlaceholderText("外部TB登录账号（手机号/邮箱）")
            self.edit_zentao_password.setPlaceholderText("密码（留空则扫码登录）")
            # 隐藏产品ID（禅道专属）；状态、指派人保留
            self.lbl_product.setVisible(False)
            self.filter_product.setVisible(False)
            self.lbl_zt_project.setVisible(False)
            self.filter_zt_project.setVisible(False)
            self.lbl_status.setVisible(True)
            self.filter_status.setVisible(True)
            # 状态选项与禅道一致（激活/已关闭/激活+已关闭）
            self.filter_status.blockSignals(True)
            self.filter_status.clear()
            self.filter_status.addItems(list(self._status_code_map.keys()))
            self.filter_status.setCurrentIndex(0)
            self.filter_status.blockSignals(False)
        else:
            self.lbl_url.setText("禅道Bug页面地址:")
            self.lbl_product.setVisible(True)
            self.filter_product.setVisible(True)
            self.lbl_zt_project.setVisible(True)
            self.filter_zt_project.setVisible(True)
            self.lbl_status.setVisible(True)
            self.filter_status.setVisible(True)
            # 恢复禅道状态选项
            self.filter_status.blockSignals(True)
            self.filter_status.clear()
            self.filter_status.addItems(list(self._status_code_map.keys()))
            self.filter_status.setCurrentIndex(0)
            self.filter_status.blockSignals(False)
            self.filter_url.setPlaceholderText(
                "粘贴禅道Bug列表页地址，自动解析产品ID和模块，"
                "如 https://zentao.xxx.com/zentao/bug-browse-11--byModule-122.html"
            )
            self.btn_parse_url.setToolTip("解析URL中的产品ID、项目ID和模块")
            self.btn_list.setText("列出Bug")
            self.btn_list.setToolTip(f"获取{platform}Bug列表（不需要Teambition认证）")
            self.lbl_module.setText("模块ID:")
            self.filter_module.setPlaceholderText("数字ID，逗号分隔，含子模块")
            self.filter_module.setToolTip("禅道模块ID（网页 byModule-{ID}），自动包含全部子模块")
            self.edit_zentao_base_url.setPlaceholderText("https://zentao.xxx.com/zentao")
            self.edit_zentao_account.setPlaceholderText("禅道登录账号")
            self.edit_zentao_password.setPlaceholderText("密码")

        # ── 保存当前平台字段值到 config ──
        # save_current=False 用于 _populate_filters（config 刚从磁盘重载，
        # UI 仍是旧值，此时回写会把刚加载的新配置覆盖回旧值）
        old_platform = self._last_platform
        # 先保存指派人勾选状态，避免 _load_assignee_list 重建列表时丢失。
        # 仅真正的平台切换时收集；首次加载 old_platform 为 None，filter_assigned 尚未加载，
        # 此时收集会清空从 assignee.yaml 读到的勾选状态。
        if old_platform is not None and save_current:
            self._collect_assignee_selection()
        if save_current:
            if old_platform == "zentao":
                zt_cfg = self.config.setdefault("zentao", {})
                zt_cfg["base_url"] = self.edit_zentao_base_url.text().strip()
                zt_cfg["account"] = self.edit_zentao_account.text().strip()
                zt_cfg["password"] = self.edit_zentao_password.text().strip()
                filters = zt_cfg.setdefault("filters", {})
                # 清洗 []'"} 污染字符，与 _apply_filters_to_config 一致
                filters["product"] = re.sub(
                    r"[\[\]'\"]", "",
                    self.filter_product.text()).strip() or None
                filters["module_filter"] = re.sub(
                    r"[\[\]'\"]", "",
                    self.filter_module.text()).strip() or None
            elif old_platform == "teambition":
                tb_src_cfg = self.config.setdefault("teambition_source", {})
                tb_src_cfg["url"] = self.filter_url.text().strip()
                tb_src_cfg["account"] = self.edit_zentao_account.text().strip()
                tb_src_cfg["password"] = self.edit_zentao_password.text().strip()
                tb_src_cfg["project_id"] = self.filter_module.text().strip()
        self._last_platform = "zentao" if not is_teambition else "teambition"

        # ── 加载目标平台字段值 ──
        if not is_teambition:
            zt_cfg = self.config.get("zentao", {})
            filters = zt_cfg.get("filters", {})
            self.edit_zentao_base_url.setText(zt_cfg.get("base_url", ""))
            self.edit_zentao_account.setText(zt_cfg.get("account", ""))
            self.edit_zentao_password.setText(zt_cfg.get("password", ""))
            # 产品ID：单值或列表统一显示为逗号串（清洗历史污染的 []'"} 字符）
            _prod = filters.get("product", "") or ""
            if isinstance(_prod, (list, tuple)):
                _prod = ",".join(str(x) for x in _prod)
            _prod = re.sub(r"[\[\]'\"]", "", str(_prod))
            self.filter_product.setText(_prod.strip())
            self.filter_module.setText(str(filters.get("module_filter", "") or ""))
            _proj = filters.get("project")
            if isinstance(_proj, (list, tuple)):
                self.filter_zt_project.setText(
                    ",".join(str(x) for x in _proj if x not in (None, "")))
            else:
                self.filter_zt_project.setText(str(_proj) if _proj else "")
            self.filter_url.setText("")

            # 加载状态：始终默认"激活"，不从 YAML 恢复状态选项
            # 用户要求 GUI 状态始终默认为"激活"
            self.filter_status.setCurrentIndex(0)

            # 加载指派人列表（公用 assignee.yaml，外部 TB 和禅道共用）
            self._load_assignee_list(self.config.get("assignee", {}))

            # 恢复日期筛选状态
            date_from = filters.get("date_from")
            date_to = filters.get("date_to")
            has_date = bool(date_from or date_to)
            self.filter_date_mode.blockSignals(True)
            self.filter_date_mode.setCurrentIndex(1 if has_date else 0)
            self.filter_date_mode.blockSignals(False)
            if has_date:
                for attr, val in [("date_from", date_from), ("date_to", date_to)]:
                    if val is None:
                        continue
                    if isinstance(val, datetime.date):
                        qd = QDate(val.year, val.month, val.day)
                    elif isinstance(val, str):
                        qd = QDate.fromString(val, "yyyy-MM-dd")
                    else:
                        continue
                    if qd.isValid():
                        getattr(self, f"filter_{attr}").setDate(qd)
            self._on_date_mode_changed(1 if has_date else 0)
        else:
            # 外部 TB：加载 url/账号/密码 + 项目ID + 指派人（从 teambition_source 读）
            tb_src_cfg = self.config.get("teambition_source", {})
            tb_src_filters = tb_src_cfg.get("filters", {})
            self.edit_zentao_base_url.setText("")
            # account 可能是纯数字被 YAML 解析成 int，统一转 str
            self.edit_zentao_account.setText(
                str(tb_src_cfg.get("account", "") or ""))
            self.edit_zentao_password.setText(
                str(tb_src_cfg.get("password", "") or ""))
            self.filter_product.setText("")
            # 项目 ID：从 teambition_source.project_id 读（网址解析后保存），
            # 列表统一显示为逗号串，清洗污染字符
            _pid = tb_src_cfg.get("project_id", "") or ""
            if isinstance(_pid, (list, tuple)):
                _pid = ",".join(str(x) for x in _pid)
            _pid = re.sub(r"[\[\]'\"]", "", str(_pid))
            self.filter_module.setText(_pid.strip())
            self.filter_zt_project.setText("")
            self.filter_url.setText(str(tb_src_cfg.get("url", "") or ""))
            # 恢复状态筛选：外部TB 的关闭同步依赖 sync_closed_status，
            # 不回读会导致界面固定显示"激活"，任意一次保存都把它静默改写为关
            statuses = tb_src_filters.get("statuses")
            closed = bool(self.config.get("sync", {}).get(
                "sync_closed_status", False))
            if statuses is None and closed:
                status_label = "已关闭"
            elif statuses and closed:
                status_label = "激活+已关闭"
            else:
                status_label = "激活"
            _idx = self.filter_status.findText(status_label)
            if _idx >= 0:
                self.filter_status.blockSignals(True)
                self.filter_status.setCurrentIndex(_idx)
                self.filter_status.blockSignals(False)
            # 指派人：从公用 assignee.yaml 加载（外部 TB 和禅道共用）
            self._load_assignee_list(self.config.get("assignee", {}))

        # 平台切换后持久化到 YAML，避免异常退出时丢失
        if old_platform is not None and old_platform != self._last_platform:
            self._save_config_to_yaml()

    def _load_assignee_list(self, filters: dict):
        """从 filters 加载指派人列表到 filter_assigned（禅道/外部TB 共用）"""
        def _valid_assignee(name):
            return (name and isinstance(name, str)
                    and name.strip() and not name.startswith("null-")
                    and name != "null")

        def _to_filtered_list(raw, fallback):
            if raw is None:
                raw = fallback
            if isinstance(raw, str):
                raw = [raw]
            if not isinstance(raw, list):
                return []
            return [n for n in raw if _valid_assignee(n)]

        assigned_checked = _to_filtered_list(filters.get("assigned_to"), [])
        assigned_known = _to_filtered_list(
            filters.get("assigned_to_known"), assigned_checked)
        merged = list(assigned_known)
        for name in assigned_checked:
            if name not in merged:
                merged.append(name)
        checked_set = set(assigned_checked)

        self.filter_assigned.blockSignals(True)
        self.filter_assigned.clear()
        seen = set()
        for name in merged:
            # 指派人配置里就是最终名字（如 "乐动开发-343"），不去前缀，同名去重
            display_name = name
            if display_name in seen:
                continue
            seen.add(display_name)
            item = QListWidgetItem(display_name)
            item.setFlags(item.flags() | Qt.ItemIsUserCheckable | Qt.ItemIsEditable)
            item.setCheckState(Qt.Checked if name in checked_set else Qt.Unchecked)
            self.filter_assigned.addItem(item)
        self.filter_assigned.blockSignals(False)
        self._update_toggle_btn_text()

    # ── 界面方案配置 ──────────────────────────────────

    def _ui_profiles_path(self) -> str:
        """方案文件路径：data/ 下（gitignore 且不进发布包）"""
        return os.path.join(self._project_root, "data", "ui_profiles.yaml")

    def _refresh_ui_profiles(self, select_name: str = None):
        """从磁盘重载方案列表并刷新下拉框（不自动应用）"""
        self._ui_profiles, profile_error = load_profiles_ex(
            self._ui_profiles_path())
        if profile_error:
            # 文件损坏时提醒一次，避免用户误以为方案全部丢失
            if not getattr(self, "_profiles_error_shown", False):
                self._profiles_error_shown = True
                QMessageBox.warning(self, "界面方案读取失败", profile_error)
        else:
            self._profiles_error_shown = False
        self.cmb_ui_profile.blockSignals(True)
        self.cmb_ui_profile.clear()
        self.cmb_ui_profile.addItem("（选择方案载入…）")
        for p in self._ui_profiles:
            self.cmb_ui_profile.addItem(p.get("name", ""))
        # 默认恢复上次选择的方案（仅恢复下拉选中状态，不重复应用）
        if select_name is None:
            select_name = load_last_selected(self._ui_profiles_path())
            # 同步恢复该方案的 VPN 配置（其余界面字段已由 configs 保存）
            self._vpn_config = load_last_vpn(self._ui_profiles_path())
            self._update_vpn_button()
        if select_name:
            idx = self.cmb_ui_profile.findText(select_name)
            self.cmb_ui_profile.setCurrentIndex(idx if idx > 0 else 0)
        else:
            self.cmb_ui_profile.setCurrentIndex(0)
        self.cmb_ui_profile.blockSignals(False)
        self._update_profile_buttons()

    def _ui_profile_widgets(self) -> list:
        """方案序列化控件清单：(key, widget, kind)

        kind: text / text_sel / index / bool / date / time / bools
        覆盖界面上的全部配置项；新增配置控件时在此补一行即可。
        """
        return [
            ("url", self.filter_url, "text"),
            ("product", self.filter_product, "text"),
            ("module", self.filter_module, "text"),
            ("zt_project", self.filter_zt_project, "text"),
            ("status", self.filter_status, "text_sel"),
            ("date_mode", self.filter_date_mode, "text_sel"),
            ("date_from", self.filter_date_from, "date"),
            ("date_to", self.filter_date_to, "date"),
            ("reopen", self.chk_reopen, "bool"),
            ("base_url", self.edit_zentao_base_url, "text"),
            ("account", self.edit_zentao_account, "text"),
            ("password", self.edit_zentao_password, "text"),
            ("executor_mode", self.cmb_executor_mode, "index"),
            ("executor_name", self.edit_executor_name, "text"),
            ("tb_creator", self.edit_tb_creator, "text"),
            ("tb_creator_id", self.edit_tb_creator_id, "text"),
            ("tb_participants", self.edit_tb_participants, "text"),
            ("tb_belong_project", self.edit_tb_belong_project, "text"),
            ("ai_analysis", self.chk_ai_analysis, "bool"),
            ("fault_pattern", self.chk_fault_pattern, "bool"),
            ("specialized_prompt", self.chk_specialized_prompt, "bool"),
            ("knowledge_base", self.chk_knowledge_base, "bool"),
            ("scheduled", self.chk_scheduled, "bool"),
            ("schedule_time", self.time_schedule, "time"),
            ("scheduled_notify", self.chk_scheduled_notify, "bool"),
            ("time2_enabled", self.chk_time2, "bool"),
            ("schedule_time2", self.time_schedule2, "time"),
            ("schedule_mode", self.cmb_schedule_mode, "index"),
            ("schedule_days", self.chk_weekdays, "bools"),
        ]

    @staticmethod
    def _ui_profile_widget_get(widget, kind):
        if kind == "text":
            return widget.text()
        if kind == "text_sel":
            return widget.currentText()
        if kind == "index":
            return widget.currentIndex()
        if kind == "bool":
            return widget.isChecked()
        if kind == "time":
            return widget.time().toString("HH:mm")
        if kind == "date":
            d = widget.date()
            return "" if d == widget.minimumDate() else d.toString("yyyy-MM-dd")
        if kind == "bools":
            return [c.isChecked() for c in widget]
        return None

    @staticmethod
    def _ui_profile_widget_set(widget, kind, value):
        if kind == "text":
            widget.setText(str(value or ""))
        elif kind == "text_sel":
            idx = widget.findText(str(value or ""))
            if idx >= 0:
                widget.setCurrentIndex(idx)
        elif kind == "index":
            try:
                idx = int(value)
            except (TypeError, ValueError):
                idx = 0
            widget.setCurrentIndex(max(0, min(idx, widget.count() - 1)))
        elif kind == "bool":
            widget.setChecked(bool(value))
        elif kind == "time":
            t = QTime.fromString(str(value or ""), "HH:mm")
            if t.isValid():
                widget.setTime(t)
        elif kind == "date":
            s = str(value or "")
            if not s:
                widget.setDate(widget.minimumDate())
            else:
                d = QDate.fromString(s, "yyyy-MM-dd")
                if d.isValid():
                    widget.setDate(d)
        elif kind == "bools":
            for chk, v in zip(widget, value or []):
                chk.setChecked(bool(v))

    def _collect_ui_profile(self, name: str) -> dict:
        """把当前界面全部配置项快照为方案字典"""
        assignees = []
        for i in range(self.filter_assigned.count()):
            item = self.filter_assigned.item(i)
            if item.checkState() == Qt.Checked:
                assignees.append(item.text())
        fields = {}
        for key, widget, kind in self._ui_profile_widgets():
            fields[key] = self._ui_profile_widget_get(widget, kind)
        fields["assignees"] = assignees
        return {
            "name": name,
            "platform": ("teambition"
                         if self.filter_platform.currentIndex() == 1
                         else "zentao"),
            "fields": fields,
            "vpn": dict(getattr(self, "_vpn_config", {}) or {}),
        }

    def _current_ui_profile_name(self) -> str:
        """当前关联的已保存方案名（方案下拉选中项；未选中返回空）"""
        try:
            idx = int(self.cmb_ui_profile.currentIndex())
        except (TypeError, ValueError):
            return ""
        profiles = getattr(self, "_ui_profiles", [])
        if 0 < idx <= len(profiles):
            return profiles[idx - 1].get("name", "")
        return ""

    def _update_profile_buttons(self):
        """有当前方案时"保存/另存为"都可用；无则仅保存（提示新建）"""
        if not hasattr(self, "btn_save_profile_as"):
            return
        has_current = bool(self._current_ui_profile_name())
        self.btn_save_profile_as.setEnabled(has_current)
        self.btn_save_profile.setToolTip(
            "保存当前方案的配置修改" if has_current
            else "当前未关联方案：保存时提示新建方案")
        self.btn_save_profile_as.setToolTip(
            "将当前界面配置另存为一个新方案" if has_current
            else "请先在方案下拉框中选择一个已保存方案后再另存为")

    def _prompt_profile_name(self, title: str, initial: str = "") -> str:
        """弹窗输入方案名；重名需确认覆盖。返回空表示取消。"""
        from gui.qt_compat import QInputDialog
        kwargs = {"text": initial} if initial else {}
        name, ok = QInputDialog.getText(self, title, "方案名称:", **kwargs)
        if not ok:
            return ""
        name = (name or "").strip()
        if not name:
            return ""
        exists = any(p.get("name") == name
                     for p in getattr(self, "_ui_profiles", []))
        if exists:
            ret = QMessageBox.question(
                self, "覆盖方案",
                f"方案「{name}」已存在，是否覆盖？",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No)
            if ret != QMessageBox.Yes:
                return ""
        return name

    def _save_profile_snapshot(self, name: str, select: bool) -> bool:
        """把当前界面快照写入方案文件，并落盘当前配置"""
        if not save_profile(self._ui_profiles_path(),
                            self._collect_ui_profile(name)):
            path = self._ui_profiles_path()
            QMessageBox.warning(
                self, "保存失败",
                f"界面方案写入失败：\n{path}\n\n"
                f"请检查该文件/目录是否有写入权限、磁盘是否已满（详见日志）。")
            return False
        save_last_selected(self._ui_profiles_path(), name,
                           vpn=getattr(self, "_vpn_config", {}) or {})
        try:
            self._save_config_to_yaml()
        except Exception as e:
            logger.warning("保存方案配置失败: %s", e)
        if select:
            self._refresh_ui_profiles(select_name=name)
        else:
            self._refresh_ui_profiles()
        self._update_profile_buttons()
        return True

    def _on_save_profile(self):
        """保存：已关联方案 → 直接覆盖该方案；未关联 → 提示新建方案"""
        current = self._current_ui_profile_name()
        if current:
            if self._save_profile_snapshot(current, select=False):
                self._log(f"[方案] 已更新: {current}")
            return
        name = self._prompt_profile_name("新建方案")
        if not name:
            return
        if self._save_profile_snapshot(name, select=True):
            self._log(f"[方案] 已保存: {name}")

    # ── 方案级 VPN 配置 ───────────────────────────────

    def _current_source_server(self) -> str:
        """当前源平台的服务器地址（用于默认内网探测地址）"""
        if self.filter_platform.currentIndex() == 1:
            return self.filter_url.text().strip()
        return self.edit_zentao_base_url.text().strip()

    def _update_vpn_button(self):
        if not hasattr(self, "btn_vpn"):
            return
        cfg = getattr(self, "_vpn_config", {}) or {}
        if cfg.get("enabled"):
            self.btn_vpn.setText("VPN: 启用")
            tip = (f"VPN: {cfg.get('server', '')}:{cfg.get('port', '')}\n"
                   f"探测: {cfg.get('probe_host', '')}:{cfg.get('probe_port', '')}")
        else:
            self.btn_vpn.setText("VPN: 关闭")
            tip = "为当前方案配置 VPN（OpenConnect / Fortinet）"
        self.btn_vpn.setToolTip(tip + "\n点击编辑")

    def _on_vpn_settings(self):
        from gui.vpn_dialog import VpnDialog, vpn_config_from_dict
        from src.vpn_client import parse_probe_target
        default_host, default_port = parse_probe_target(
            self._current_source_server())
        default_probe = (f"{default_host}:{default_port}"
                         if default_host and default_port else default_host)
        dlg = VpnDialog(vpn_config_from_dict(self._vpn_config),
                        default_probe=default_probe, parent=self)
        if not exec_dialog(dlg):
            return
        self._vpn_config = dlg.current_config()
        self._update_vpn_button()
        self._log("[VPN] 当前方案 VPN 配置已更新: "
                  + ("启用" if self._vpn_config.get("enabled") else "关闭"))

    def _on_save_profile_as(self):
        """另存为：以当前配置创建新方案（需已关联方案）"""
        current = self._current_ui_profile_name()
        if not current:
            return
        name = self._prompt_profile_name("另存为", initial=f"{current} 副本")
        if not name:
            return
        if self._save_profile_snapshot(name, select=True):
            self._log(f"[方案] 已另存为: {name}")

    def _on_ui_profile_selected(self, index: int):
        profiles = getattr(self, "_ui_profiles", [])
        if index <= 0 or index - 1 >= len(profiles):
            self._update_profile_buttons()
            return
        profile = profiles[index - 1]
        self._apply_ui_profile(profile)
        # 记住选择并立即落盘：下次打开时恢复该方案并加载一致配置
        save_last_selected(self._ui_profiles_path(), profile.get("name", ""),
                           vpn=profile.get("vpn") or {})
        try:
            self._save_config_to_yaml()
        except Exception as e:
            logger.warning("保存方案配置失败: %s", e)
        self._update_profile_buttons()
        self._log(f"[方案] 已恢复: {profile.get('name')}")

    # 方案中的定时同步配置项：定时任务按方案执行时必须跳过，
    # 否则会把正在运行的定时任务本身（时间/开关/周期）改掉
    _SCHEDULE_FIELD_KEYS = (
        "scheduled", "schedule_time", "scheduled_notify", "time2_enabled",
        "schedule_time2", "schedule_mode", "schedule_days",
    )

    def _apply_ui_profile(self, profile: dict,
                          skip_schedule_fields: bool = False):
        """恢复全部界面配置项。

        普通筛选/连接参数只回填界面（随后续保存/同步按既有流程落盘）；
        行为开关（重新打开/AI 各开关/定时同步）走各自的持久化处理器，
        与手动切换一致，保证重启后仍生效。
        skip_schedule_fields=True 时（定时任务按方案执行）忽略方案中的
        定时同步项，保护正在运行的定时任务配置。
        """
        fields = dict(profile.get("fields") or {})
        if skip_schedule_fields:
            for key in self._SCHEDULE_FIELD_KEYS:
                fields.pop(key, None)
        # VPN 随方案一起恢复（定时多方案时每个方案各自的 VPN 配置生效）
        self._vpn_config = dict(profile.get("vpn") or {})
        self._update_vpn_button()
        plat_idx = 1 if profile.get("platform") == "teambition" else 0
        if self.filter_platform.currentIndex() != plat_idx:
            # 走正常平台切换逻辑（标签、控件显隐、字段加载），随后整体覆盖
            self.filter_platform.setCurrentIndex(plat_idx)

        widgets = self._ui_profile_widgets()
        targets = [w for _, w, _ in widgets if not isinstance(w, list)]
        targets += list(self.chk_weekdays)
        for w in targets:
            w.blockSignals(True)
        try:
            for key, widget, kind in widgets:
                if key in fields:
                    self._ui_profile_widget_set(widget, kind, fields[key])
        finally:
            for w in targets:
                w.blockSignals(False)
        self._restore_profile_assignees(fields.get("assignees") or [])

        # 统一触发一次联动与行为开关持久化（信号恢复期间已屏蔽）
        self._on_executor_mode_changed(self.cmb_executor_mode.currentIndex())
        self._on_date_mode_changed(self.filter_date_mode.currentIndex())
        self._save_reopen_switch()
        self._on_ai_switch_changed(self.chk_ai_analysis.checkState())
        if not skip_schedule_fields:
            self._on_scheduled_switch_changed()
            self._on_time2_changed()
            self._on_schedule_mode_changed()

    def _restore_profile_assignees(self, names):
        """按方案恢复指派人勾选状态（保留其他可选人员，避免列表越用越少）"""
        checked = [n for n in (names or [])
                   if n and n != "null" and not str(n).startswith("null-")]
        checked_set = set(checked)
        existing = [self.filter_assigned.item(i).text()
                    for i in range(self.filter_assigned.count())]
        known = (self.config.get("assignee") or {}).get(
            "assigned_to_known") or []
        if isinstance(known, str):
            known = [known]
        merged = []
        seen = set()
        for name in list(existing) + list(known) + checked:
            if not name or name in seen:
                continue
            seen.add(name)
            merged.append(name)
        self.filter_assigned.blockSignals(True)
        self.filter_assigned.clear()
        for name in merged:
            item = QListWidgetItem(name)
            item.setFlags(item.flags() | Qt.ItemIsUserCheckable
                          | Qt.ItemIsEditable)
            item.setCheckState(
                Qt.Checked if name in checked_set else Qt.Unchecked)
            self.filter_assigned.addItem(item)
        self.filter_assigned.blockSignals(False)
        self._update_toggle_btn_text()

    def _collect_assignee_selection(self):
        """从 filter_assigned 收集勾选状态，写入 config["assignee"]（不重建列表）"""
        checked_assigned = []
        all_assigned = []
        for i in range(self.filter_assigned.count()):
            item = self.filter_assigned.item(i)
            text = item.text()
            if not text or text == "null" or text.startswith("null-"):
                continue
            all_assigned.append(text)
            if item.checkState() == Qt.Checked:
                checked_assigned.append(text)
        assignee_cfg = self.config.setdefault("assignee", {})
        assignee_cfg["assigned_to"] = checked_assigned if checked_assigned else None
        assignee_cfg["assigned_to_known"] = all_assigned if all_assigned else None

    def _populate_filters(self):
        """从配置文件填充筛选面板"""
        # 源平台
        source_cfg = self.config.get("source", {})
        platform = source_cfg.get("platform", "zentao")
        platform_idx = {"teambition": 1}.get(platform, 0)
        self.filter_platform.blockSignals(True)
        self.filter_platform.setCurrentIndex(platform_idx)
        self.filter_platform.blockSignals(False)
        # _on_platform_changed 会根据平台加载对应的凭证和筛选条件
        # （save_current=False：config 刚重载，UI 是旧值，禁止回写覆盖新配置）
        self._on_platform_changed(platform_idx, save_current=False)

        # Teambition 配置（与源平台无关）
        tb_cfg = self.config.get("teambition", {})
        executor_mode = tb_cfg.get("executor_mode", "auto")
        self.cmb_executor_mode.setCurrentIndex(0 if executor_mode == "auto" else 1)
        self.edit_executor_name.setText(tb_cfg.get("executor_name", ""))
        self.edit_tb_creator.setText(tb_cfg.get("creator_name", ""))
        self.edit_tb_creator_id.setText(tb_cfg.get("creator_id", ""))
        # 优先从 project.name 读取（目标项目），其次 belong_project_value，最后 project_name
        project_cfg = tb_cfg.get("project", {})
        project_val = (
            project_cfg.get("name", "")
            or tb_cfg.get("belong_project_value", "")
            or tb_cfg.get("project_name", "")
        )
        self.edit_tb_belong_project.setText(project_val)
        # 参与者
        participants = tb_cfg.get("participant_names", "")
        self.edit_tb_participants.setText(participants)

    def _apply_filters_to_config(self):
        """将筛选面板的值写回 config dict"""
        # 方案级 VPN 配置随同步配置一起下发（worker 在后台建隧道）
        vpn_cfg = dict(getattr(self, "_vpn_config", {}) or {})
        # 内网 LLM 中转站可能被 VPN 的 192.168.0.0/16 路由劫持；
        # 把中转站 IP 交给 VpnClient，在 VPN 连接后加 /32 直连路由
        try:
            from src.vpn_client import collect_llm_bypass_hosts
            bypass_hosts = collect_llm_bypass_hosts(self.config)
            if bypass_hosts:
                vpn_cfg["bypass_hosts"] = bypass_hosts
        except Exception as e:
            logger.debug("解析 LLM 直连路由失败: %s", e)
        if vpn_cfg.get("enabled") and (
                vpn_cfg.get("probe_auto")
                or not (vpn_cfg.get("probe_host")
                        and vpn_cfg.get("probe_port"))):
            # 自动探测：跟随当前方案的服务器地址（方案切换/地址修改后同步生效）
            from src.vpn_client import parse_probe_target
            host, port = parse_probe_target(self._current_source_server())
            if host and port:
                vpn_cfg["probe_host"] = host
                vpn_cfg["probe_port"] = port
                vpn_cfg["probe_auto"] = True
        self.config["vpn"] = vpn_cfg
        platform_idx = self.filter_platform.currentIndex()
        is_teambition = (platform_idx == 1)

        if not is_teambition:
            zt_cfg = self.config.setdefault("zentao", {})
            zt_cfg["base_url"] = self.edit_zentao_base_url.text().strip()
            filters = zt_cfg.setdefault("filters", {})

            # 产品ID：支持逗号分隔多个 → 存列表（单值兼容）。
            # 清洗历史污染的 []'"} 字符（如 "[11]" → "11"），防止污染循环
            product = re.sub(r"[\[\]'\"]", "",
                             self.filter_product.text()).strip()
            if product:
                products = [x.strip() for x in product.replace("，", ",").split(",")
                            if x.strip()]
                filters["product"] = (
                    [int(x) for x in products if x.isdigit()]
                    if all(x.isdigit() for x in products) else products)
            else:
                filters["product"] = None
            # 清空产品时同步清理残留的 product_id，避免后续用到旧值
            if not product:
                filters.pop("product_id", None)
                filters.pop("product_ids", None)

            # 模块ID：清洗 []'"} 污染字符（与产品ID一致）
            module = re.sub(r"[\[\]'\"]", "",
                            self.filter_module.text()).strip()
            filters["module_filter"] = module if module else ""

            # 项目/执行ID（可选，逗号分隔多值）：产品接口不返回挂项目的缺陷时使用
            project_text = re.sub(r"[\[\]'\"]", "",
                                  self.filter_zt_project.text()).strip()
            projects = [int(x) for x in project_text.replace("，", ",").split(",")
                        if x.strip().isdigit()]
            if len(projects) == 1:
                filters["project"] = projects[0]
            elif projects:
                filters["project"] = projects
            else:
                filters["project"] = None
            # 清空时避免残留旧的 project_id/project_ids
            filters.pop("project_id", None)
            filters.pop("project_ids", None)

            status_text = self.filter_status.currentText().strip()
            if status_text and self._status_code_map.get(status_text):
                # 动态获取的 status_code 列表
                filters["statuses"] = list(self._status_code_map[status_text])
                # 筛选包含已关闭状态时，自动启用关闭同步
                statuses = filters["statuses"]
                sync_cfg = self.config.setdefault("sync", {})
                sync_cfg["sync_closed_status"] = any(
                    s in ("closed", "resolved") for s in statuses)
            else:
                filters["statuses"] = None

            if self.filter_date_mode.currentIndex() == 1:  # 指定时间段
                date_from = self.filter_date_from.date()
                if date_from.year() > 2000:
                    filters["date_from"] = date_from.toString("yyyy-MM-dd")
                else:
                    filters["date_from"] = None
                date_to = self.filter_date_to.date()
                if date_to.year() > 2000:
                    filters["date_to"] = date_to.toString("yyyy-MM-dd")
                else:
                    filters["date_to"] = None
            else:
                filters["date_from"] = None
                filters["date_to"] = None

            # 保存禅道凭证
            zt_cfg = self.config.setdefault("zentao", {})
            zt_cfg["base_url"] = self.edit_zentao_base_url.text().strip()
            zt_cfg["account"] = self.edit_zentao_account.text().strip()
            zt_cfg["password"] = self.edit_zentao_password.text().strip()
        else:
            # 保存外部 TB 凭证（url + 账号密码 + 项目ID）+ 状态筛选。
            # 项目ID（filter_module，逗号分隔多值）必须回写，否则手动编辑
            # 在同步/保存时全部丢失；清洗 []'"} 污染字符
            tb_src_cfg = self.config.setdefault("teambition_source", {})
            tb_src_cfg["url"] = self.filter_url.text().strip()
            tb_src_cfg["account"] = self.edit_zentao_account.text().strip()
            tb_src_cfg["password"] = self.edit_zentao_password.text().strip()
            _proj_text = re.sub(r"[\[\]'\"]", "",
                                self.filter_module.text()).strip()
            if _proj_text:
                _projects = [x.strip() for x in
                             _proj_text.replace("，", ",").split(",")
                             if x.strip()]
                tb_src_cfg["project_id"] = _projects if len(_projects) > 1 \
                    else _projects[0]
            else:
                tb_src_cfg["project_id"] = None
            tb_src_filters = tb_src_cfg.setdefault("filters", {})
            status_text = self.filter_status.currentText().strip()
            sync_cfg = self.config.setdefault("sync", {})
            if status_text == "已关闭":
                # 只处理已关闭（关闭同步）
                tb_src_filters["statuses"] = None
                sync_cfg["sync_closed_status"] = True
            elif status_text == "激活":
                # 只处理激活（未完成）
                tb_src_filters["statuses"] = ["待处理", "重新打开"]
                sync_cfg["sync_closed_status"] = False
            else:  # 激活+已关闭
                tb_src_filters["statuses"] = ["待处理", "重新打开"]
                sync_cfg["sync_closed_status"] = True

        # 指派人：统一收集（去前缀）写入公用 assignee 配置
        self._collect_assignee_selection()

        # 源平台写回 config（只存平台类型）
        source_cfg = self.config.setdefault("source", {})
        source_cfg["platform"] = {1: "teambition"}.get(
            platform_idx, "zentao")

        # TB 配置（与源平台无关）
        tb_cfg = self.config.setdefault("teambition", {})
        tb_cfg["executor_mode"] = "auto" if self.cmb_executor_mode.currentIndex() == 0 else "specified"
        tb_cfg["executor_name"] = self.edit_executor_name.text().strip()
        tb_cfg["creator_name"] = self.edit_tb_creator.text().strip()
        tb_cfg["creator_id"] = self.edit_tb_creator_id.text().strip()
        tb_cfg["participant_names"] = self.edit_tb_participants.text().strip()
        tb_cfg["belong_project_value"] = self.edit_tb_belong_project.text().strip()
        # 同步更新目标项目名称
        project_name = self.edit_tb_belong_project.text().strip()
        if project_name:
            project_cfg = tb_cfg.setdefault("project", {})
            project_cfg["name"] = project_name

    # ── 配置持久化 ────────────────────────────────────

    def _save_config_to_yaml(self):
        """将当前 config dict 中的 GUI 可编辑字段保存回 YAML 文件（保留注释）"""
        self._apply_filters_to_config()
        zt_cfg = self.config.get("zentao", {})
        zt_filters = zt_cfg.get("filters", {})
        tb_cfg = self.config.get("teambition", {})
        source_cfg = self.config.get("source", {})

        cfg_dir = os.path.join(self._project_root, "configs")

        # 保存 source.yaml —— 只存平台类型
        source_path = os.path.join(cfg_dir, "source.yaml")
        if os.path.exists(source_path):
            update_yaml_values(source_path, {
                "platform": source_cfg.get("platform", "zentao"),
            })

        # 保存禅道配置（独立文件）
        zt_path = os.path.join(cfg_dir, "zentao.yaml")
        if os.path.exists(zt_path):
            update_yaml_values(zt_path, {
                "base_url": zt_cfg.get("base_url"),
                "account": zt_cfg.get("account"),
                "password": zt_cfg.get("password"),
                "filters.product": zt_filters.get("product"),
                "filters.project": zt_filters.get("project"),
                "filters.module_filter": zt_filters.get("module_filter"),
                "filters.statuses": zt_filters.get("statuses"),
                "filters.date_from": zt_filters.get("date_from"),
                "filters.date_to": zt_filters.get("date_to"),
                "filters.branch": zt_filters.get("branch"),
            })

        # 保存 Jira 配置（独立文件）
        jira_cfg = self.config.get("jira", {})
        jira_path = os.path.join(cfg_dir, "jira.yaml")
        if os.path.exists(jira_path):
            update_yaml_values(jira_path, {
                "base_url": jira_cfg.get("base_url"),
                "username": jira_cfg.get("username"),
                "api_token": jira_cfg.get("api_token"),
                "project_key": jira_cfg.get("project_key"),
                "jql": jira_cfg.get("jql"),
            })

        # 保存外部 TB 源配置（独立文件）
        tb_src_cfg = self.config.get("teambition_source", {})
        tb_src_path = os.path.join(cfg_dir, "teambition_source.yaml")
        if os.path.exists(tb_src_path):
            update_yaml_values(tb_src_path, {
                "url": tb_src_cfg.get("url"),
                "base_url": tb_src_cfg.get("base_url"),
                "project_id": tb_src_cfg.get("project_id"),
                "account": tb_src_cfg.get("account"),
                "password": tb_src_cfg.get("password"),
                "filters.statuses": tb_src_cfg.get("filters", {}).get("statuses"),
                "filters.closed_statuses": tb_src_cfg.get("filters", {}).get("closed_statuses"),
            })

        # 保存指派人公用配置（独立文件，外部 TB 和禅道共用）
        assignee_cfg = self.config.get("assignee", {})
        assignee_path = os.path.join(cfg_dir, "assignee.yaml")
        if os.path.exists(assignee_path):
            update_yaml_values(assignee_path, {
                "assigned_to": assignee_cfg.get("assigned_to"),
                "assigned_to_known": assignee_cfg.get("assigned_to_known"),
            })

        # 保存 Teambition 配置
        tb_path = os.path.join(cfg_dir, "teambition.yaml")
        if os.path.exists(tb_path):
            update_yaml_values(tb_path, {
                "executor_mode": tb_cfg.get("executor_mode"),
                "executor_name": tb_cfg.get("executor_name"),
                "creator_name": tb_cfg.get("creator_name"),
                "creator_id": tb_cfg.get("creator_id"),
                "participant_names": tb_cfg.get("participant_names"),
                "belong_project_value": tb_cfg.get("belong_project_value"),
                "project.name": tb_cfg.get("project", {}).get("name"),
            })

        logger.info("配置已保存到文件")

    # ── 指派人增删 ────────────────────────────────────

    def _on_add_assigned(self):
        """添加指派人条目"""
        from gui.qt_compat import QInputDialog
        name, ok = QInputDialog.getText(
            self, "添加指派人", "输入指派人（如 陈斌、罗林旺）:"
        )
        if ok and name.strip():
            # 去掉部门前缀只存名字；仅限白名单部门前缀（普通名字不误切）
            from src.utils import normalize_assignee_input
            clean = normalize_assignee_input(name)
            existing = {self.filter_assigned.item(i).text()
                        for i in range(self.filter_assigned.count())}
            if clean in existing:
                self.status_label.setText(f"指派人已存在: {clean}")
                return
            self.filter_assigned.blockSignals(True)
            item = QListWidgetItem(clean)
            item.setFlags(item.flags() | Qt.ItemIsUserCheckable | Qt.ItemIsEditable)
            item.setCheckState(Qt.Checked)
            self.filter_assigned.addItem(item)
            self.filter_assigned.blockSignals(False)
            self._update_toggle_btn_text()
            self._save_config_to_yaml()

    def _on_del_assigned(self):
        """删除选中的指派人条目"""
        row = self.filter_assigned.currentRow()
        if row >= 0:
            self.filter_assigned.takeItem(row)
            self._update_toggle_btn_text()
            self._save_config_to_yaml()

    def _on_toggle_assigned(self):
        """全选 / 反选：全部已选时反选，否则全选"""
        count = self.filter_assigned.count()
        if count == 0:
            return
        all_checked = all(
            self.filter_assigned.item(i).checkState() == Qt.Checked
            for i in range(count)
        )
        self.filter_assigned.blockSignals(True)
        new_state = Qt.Unchecked if all_checked else Qt.Checked
        for i in range(count):
            self.filter_assigned.item(i).setCheckState(new_state)
        self.filter_assigned.blockSignals(False)
        self._update_toggle_btn_text()
        self._save_config_to_yaml()

    def _update_toggle_btn_text(self):
        """根据当前勾选状态更新按钮文字"""
        count = self.filter_assigned.count()
        if count == 0:
            self.btn_toggle_assigned.setText("全选")
            return
        all_checked = all(
            self.filter_assigned.item(i).checkState() == Qt.Checked
            for i in range(count)
        )
        self.btn_toggle_assigned.setText("反选" if all_checked else "全选")

    def _on_assigned_item_changed(self, item):
        """指派人项变更（勾选/编辑文本）后自动保存配置"""
        self._save_config_to_yaml()

    # ── 日志 ──────────────────────────────────────────

    def _setup_logging(self):
        """安装 QtLogHandler，将所有日志重定向到日志区"""
        if self._log_handler:
            logging.getLogger().removeHandler(self._log_handler)

        self._log_handler = QtLogHandler(self.log_text, self)
        self._log_handler.setFormatter(
            logging.Formatter("%(asctime)s [%(levelname)s] %(message)s",
                              datefmt="%H:%M:%S")
        )
        logging.getLogger().addHandler(self._log_handler)
        logging.getLogger().setLevel(logging.INFO)

    def _log(self, message, level="INFO"):
        color_map = {"DEBUG": "#888", "INFO": "#333", "WARNING": "#CC8800",
                     "ERROR": "#CC0000", "CRITICAL": "#CC0000"}
        self.log_text.setTextColor(QColor(color_map.get(level, "#333")))
        self.log_text.append(message)
        self.log_text.setTextColor(QColor("#333"))

    # ── Worker 管理 ───────────────────────────────────

    def _set_busy(self, busy):
        """操作进行中禁用控件；结束后恢复各控件任务前的可用状态。

        按快照恢复而不是一律启用：执行人输入框、AI 子开关、定时时间
        等控件的可用性依赖其他开关，不能简单置 True。
        """
        widgets = [
            # 主操作按钮
            self.btn_list, self.btn_dryrun, self.btn_sync,
            self.btn_test, self.btn_config, self.btn_update,
            # 筛选面板
            self.filter_url, self.btn_parse_url, self.filter_product,
            self.filter_module, self.filter_zt_project, self.filter_status,
            self.filter_assigned, self.filter_platform,
            self.btn_add_assigned, self.btn_del_assigned,
            self.btn_toggle_assigned,
            self.filter_date_mode, self.filter_date_from, self.filter_date_to,
            # 凭证输入
            self.edit_zentao_base_url, self.edit_zentao_account,
            self.edit_zentao_password, self.cmb_executor_mode,
            self.edit_executor_name, self.edit_tb_creator,
            self.edit_tb_creator_id, self.edit_tb_participants,
            self.edit_tb_belong_project,
            # 同步/AI 开关
            self.chk_reopen, self.chk_ai_analysis,
            self.chk_fault_pattern, self.chk_specialized_prompt,
            self.chk_knowledge_base,
            # 界面方案 / VPN / 定时同步
            self.cmb_ui_profile, self.btn_save_profile,
            self.btn_save_profile_as, self.btn_vpn,
            self.btn_schedule_profiles, self.chk_scheduled,
            self.time_schedule, self.chk_scheduled_notify,
            self.chk_time2, self.time_schedule2, self.cmb_schedule_mode,
        ] + list(self.chk_weekdays)
        if busy:
            if not self._busy_active:
                self._busy_states = {w: w.isEnabled() for w in widgets}
                self._busy_active = True
            for w in widgets:
                w.setEnabled(False)
            return
        # 未处于忙碌状态时不要"恢复"（空快照会把联动的禁用控件错误启用）
        if not self._busy_active:
            return
        self._busy_active = False
        states = self._busy_states
        self._busy_states = {}
        for w in widgets:
            w.setEnabled(states.get(w, True))
        # AI 子开关受总开关约束；AI 功能停用时总开关也必须保持置灰
        if not AI_ANALYSIS_UI_ENABLED:
            self.chk_ai_analysis.setEnabled(False)
        if (not AI_ANALYSIS_UI_ENABLED
                or not self.chk_ai_analysis.isChecked()):
            for chk in (self.chk_fault_pattern, self.chk_specialized_prompt,
                        self.chk_knowledge_base):
                chk.setEnabled(False)

    def _has_running_task(self) -> bool:
        """是否有会占用界面/网络的主任务在运行（不含协同学习）"""
        for w in (getattr(self, "_worker", None),
                  getattr(self, "_update_download_worker", None),
                  getattr(self, "_update_check_worker", None)):
            if w is not None and w.isRunning():
                return True
        return False

    def _start_worker(self, worker):
        # 防止并发：已有任务运行中时拒绝新任务
        if self._worker is not None and self._worker.isRunning():
            QMessageBox.information(self, "提示", "有任务正在执行，请等待完成")
            return False
        if self._update_download_worker is not None and self._update_download_worker.isRunning():
            QMessageBox.information(self, "提示", "正在下载更新，请等待完成")
            return False
        if self._update_check_worker is not None and self._update_check_worker.isRunning():
            QMessageBox.information(self, "提示", "正在检查更新，请稍后再试")
            return False
        self._worker = worker
        self._setup_logging()
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self._set_busy(True)
        return True

    def _worker_finished(self, save_config=False):
        self._worker = None
        self._set_busy(False)
        # 兜底：任何任务结束后都不应残留"不确定模式"滚动条
        if self.progress_bar.maximum() == 0:
            self.progress_bar.setRange(0, 100)
            self.progress_bar.setValue(100)
            self.progress_bar.setFormat("%p%")
        if save_config:
            try:
                self._save_config_to_yaml()
            except Exception as e:
                logger.warning("保存配置失败: %s", e)

    def _on_worker_error(self, msg, detail=""):
        msg = (msg or "").strip() or "未知错误（详情见日志）"
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Critical if hasattr(QMessageBox, "Critical")
                    else QMessageBox.Icon.Critical)
        box.setWindowTitle("操作失败")
        box.setText(msg + "\n\n请根据提示检查网络/配置；详细信息见日志。")
        if detail:
            box.setDetailedText(detail)
        exec_dialog(box)
        self._worker = None
        self._set_busy(False)
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.setFormat("%p%")

    # ── 按钮事件 ──────────────────────────────────────

    def _on_executor_mode_changed(self, index):
        """TB执行人模式切换：自动→隐藏+禁用输入框，指定人员→显示+启用输入框"""
        is_specified = (index == 1)
        self.edit_executor_name.setVisible(is_specified)
        self.edit_executor_name.setEnabled(is_specified)

    def _on_date_mode_changed(self, index):
        show = index == 1  # "指定时间段"
        self.filter_date_from_label.setVisible(show)
        self.filter_date_from.setVisible(show)
        self.filter_date_to_label.setVisible(show)
        self.filter_date_to.setVisible(show)

    def _on_parse_url(self):
        """解析源平台 URL：禅道解析产品/模块ID，外部 TB 解析项目 ID"""
        url = self.filter_url.text().strip()
        if not url:
            return

        # 外部 TB 源：解析服务器地址 + 项目 ID（/project/{pid}/）
        if self.filter_platform.currentIndex() == 1:
            m = re.search(r'/project/([0-9a-f]{24})', url)
            if m:
                tb_src = self.config.setdefault("teambition_source", {})
                tb_src["url"] = url
                tb_src["project_id"] = m.group(1)
                # 解析服务器地址（域名部分，如 https://www.teambition.com）
                m2 = re.match(r'(https?://[^/]+)', url)
                if m2:
                    tb_src["base_url"] = m2.group(1)
                    self.edit_zentao_base_url.setText(m2.group(1))
                self.filter_module.setText(m.group(1))
                self.status_label.setText(
                    f"已解析外部TB项目ID: {m.group(1)}")
                self._save_config_to_yaml()
                return
            self.status_label.setText("未能识别外部TB网址格式")
            QMessageBox.information(
                self, "解析结果",
                "无法从该网址解析出外部TB项目 ID。\n\n"
                "支持的格式：\n"
                "  https://www.teambition.com/project/{项目ID}/bug/section/all"
            )
            return

        # 禅道缺陷查看地址（m=bug&f=view&bugID=xxx / id=xxx / bug-view-xxx.html）：
        # 自动拉取该缺陷，解析其产品/项目/模块
        bug_view_id = parse_zentao_bug_view_id(url)
        if bug_view_id:
            # 地址里带了服务器：与当前配置不一致时切换（否则会拿错服务器查询）
            m_origin = re.match(r'(https?://[^/]+)', url)
            if m_origin:
                new_base = m_origin.group(1).rstrip("/")
                cur_base = self.edit_zentao_base_url.text().strip().rstrip("/")
                if cur_base and cur_base != new_base:
                    ret = QMessageBox.question(
                        self, "服务器地址不同",
                        "URL 指向的服务器与当前配置不一致：\n\n"
                        f"当前配置: {cur_base}\n"
                        f"URL 指向: {new_base}\n\n"
                        "是否切换到该服务器并解析？",
                        QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
                    if ret != QMessageBox.Yes:
                        self.status_label.setText("已取消解析（服务器地址不同）")
                        return
                self.edit_zentao_base_url.setText(new_base)
                zt_cfg = self.config.setdefault("zentao", {})
                zt_cfg["base_url"] = new_base
                if cur_base and cur_base != new_base:
                    # 切换服务器：清空旧的产品/模块/项目，避免串用
                    self.filter_product.clear()
                    self.filter_module.clear()
                    self.filter_zt_project.clear()
                    _f = zt_cfg.setdefault("filters", {})
                    for k in ("product", "project", "module_filter",
                              "product_id", "product_ids",
                              "project_id", "project_ids"):
                        _f.pop(k, None)
            self._apply_filters_to_config()
            logger.info("[解析] 缺陷查看地址: %s", url)
            self.status_label.setText("正在解析缺陷所属产品/项目...")
            worker = ParseBugWorker(self.config, bug_view_id, self)
            worker.finished.connect(self._on_bug_url_parsed)
            worker.error.connect(self._on_worker_error)
            if self._start_worker(worker):
                worker.start()
            return

        # 先把手动填写的项目/执行ID 等当前筛选写回配置，再合并解析结果
        self._apply_filters_to_config()
        parsed = parse_zentao_url(url)
        filled = []
        zt_filters = self.config.setdefault("zentao", {}).setdefault("filters", {})

        # 服务器地址对比：同地址 → 产品/项目ID与现有合并；不同地址 → 弹窗确认
        same_server = True
        if parsed["base_url"]:
            cur_base = self.edit_zentao_base_url.text().strip().rstrip("/")
            if cur_base and cur_base != parsed["base_url"].rstrip("/"):
                same_server = False
                ret = QMessageBox.question(
                    self, "服务器地址不同",
                    f"URL 解析出的禅道服务器与当前配置不一致：\n\n"
                    f"当前配置: {cur_base}\n"
                    f"URL 指向: {parsed['base_url']}\n\n"
                    f"是否切换到该服务器并解析？（切换后产品/项目/模块按新服务器重置）",
                    QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
                if ret != QMessageBox.Yes:
                    self.status_label.setText("已取消解析（服务器地址不同）")
                    return
                # 切换服务器：重置产品/项目/模块，不合并
                self.edit_zentao_base_url.setText(parsed["base_url"])
                self.filter_product.clear()
                self.filter_module.clear()
                zt_filters.pop("project", None)
                zt_filters.pop("product", None)
                zt_filters.pop("module_filter", None)
                filled.append(f"已切换服务器: {parsed['base_url']}")
            else:
                self.edit_zentao_base_url.setText(parsed["base_url"])
                filled.append(f"禅道地址={parsed['base_url']}")

        def _merge_ids(existing: str, new_val) -> str:
            """同服务器下把新ID合并进现有逗号列表（去重保序，清洗污染字符）"""
            existing = re.sub(r"[\[\]'\"]", "", existing or "")
            items = [x.strip() for x in existing.replace("，", ",").split(",")
                     if x.strip()]
            new_str = str(new_val).strip()
            if new_str and new_str not in items:
                items.append(new_str)
            return ",".join(items)

        if same_server:
            # 产品ID：与现有合并（同服务器多产品）
            if parsed["product_id"]:
                merged = _merge_ids(self.filter_product.text(), parsed["product_id"])
                self.filter_product.setText(merged)
                filled.append(f"产品ID={merged}")
            # 项目ID：写入配置（无GUI输入框，URL 自动解析即可）。
            # 现有值可能是 int/str/列表，先归一为字符串列表再合并
            if parsed["project_id"]:
                _cur = zt_filters.get("project")
                if _cur is None:
                    cur_projects = []
                elif isinstance(_cur, (list, tuple)):
                    cur_projects = [str(x).strip() for x in _cur
                                    if x not in (None, "")]
                else:
                    cur_projects = [x.strip() for x in
                                    str(_cur).replace("，", ",").split(",")
                                    if x.strip()]
                if str(parsed["project_id"]) not in cur_projects:
                    cur_projects.append(str(parsed["project_id"]))
                zt_filters["project"] = cur_projects or None
                filled.append(f"项目ID={parsed['project_id']}")
        else:
            # 新服务器：直接设置解析出的值
            if parsed["product_id"]:
                self.filter_product.setText(str(parsed["product_id"]))
                filled.append(f"产品ID={parsed['product_id']}")
            if parsed["project_id"]:
                zt_filters["project"] = [parsed["project_id"]]
                filled.append(f"项目ID={parsed['project_id']}")

        if parsed["branch_id"] is not None:
            zt_filters["branch"] = parsed["branch_id"]
            filled.append(f"分支ID={parsed['branch_id']}")

        # 同步"项目/执行ID"输入框（解析结果可能是单个或列表）
        _proj = zt_filters.get("project")
        if isinstance(_proj, (list, tuple)):
            self.filter_zt_project.setText(
                ",".join(str(x) for x in _proj if x not in (None, "")))
        else:
            self.filter_zt_project.setText(str(_proj) if _proj else "")
        # 模块ID：直接填入数字（不做名称转换）
        if parsed["module_id"]:
            self.filter_module.setText(str(parsed["module_id"]))
            filled.append(f"模块ID={parsed['module_id']}")
        elif parsed["product_id"] or parsed["base_url"]:
            self.filter_module.clear()

        if filled:
            self.status_label.setText("已解析: " + ", ".join(filled))
        else:
            self.status_label.setText("未能从URL中解析出有效信息")
            QMessageBox.information(
                self, "解析结果",
                "未能识别此URL格式。\n\n"
                "支持的格式示例：\n"
                "  bug-browse-11--byModule-136.html\n"
                "  bug-browse-11.html\n"
                "  project-bug-5.html\n"
                "  index.php?m=bug&f=browse&productID=324"
            )
            return

        # 将解析结果持久化到 YAML，避免重启后恢复旧值
        self._save_config_to_yaml()

    def _on_bug_url_parsed(self, info):
        """缺陷查看地址解析完成：回填产品/模块与项目/执行"""
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(100)
        self.progress_bar.setFormat("%p%")
        self._worker_finished(save_config=False)
        product = str(info.get("product") or "")
        project = str(info.get("project") or "")
        module = str(info.get("module") or "")
        if product:
            # 合并到已配置的产品ID（多产品场景下解析单个缺陷不得覆盖其他产品）
            cur = re.sub(r"[\[\]'\"]", "",
                         str(self.filter_product.text() or "")).strip()
            items = [x.strip() for x in cur.replace("，", ",").split(",")
                     if x.strip()]
            if product not in items:
                items.append(product)
            self.filter_product.setText(",".join(items))
        if module and module != "0":
            self.filter_module.setText(module)
        else:
            self.filter_module.clear()
        zt_filters = self.config.setdefault("zentao", {}).setdefault("filters", {})
        if project and project != "0":
            # 合并已有项目/执行ID（支持解析多个缺陷逐步补全）
            existing = zt_filters.get("project")
            if isinstance(existing, (list, tuple)):
                vals = [int(x) for x in existing if str(x).isdigit()]
            elif existing and str(existing).isdigit():
                vals = [int(existing)]
            else:
                vals = []
            pv = int(project)
            if pv not in vals:
                vals.append(pv)
            zt_filters["project"] = vals[0] if len(vals) == 1 else vals
            self.filter_zt_project.setText(",".join(str(x) for x in vals))
        else:
            # 缺陷未关联项目/执行：保留已累计解析的项目ID，不因单个缺陷清空
            logger.info("[解析] 缺陷 #%s 未关联项目/执行，保留现有项目ID",
                        info.get("id"))
        zt_filters.pop("project_id", None)
        zt_filters.pop("project_ids", None)
        logger.info("[解析] 缺陷 #%s -> 产品=%s 项目/执行=%s 模块=%s",
                    info.get("id"), product or "-", project or "-",
                    module or "-")
        self.status_label.setText(
            f"已解析缺陷 #{info.get('id')}: 产品={product or '-'} "
            f"项目/执行={project or '-'} 模块={module or '-'}")
        self._log(f"[解析] 缺陷 #{info.get('id')} -> 产品 {product}, "
                  f"项目/执行 {project}, 模块 {module}")
        self._save_config_to_yaml()

    def _on_test_auth(self):
        self._apply_filters_to_config()
        self.log_text.clear()
        self.status_label.setText("正在测试连接...")
        worker = AuthTestWorker(self.config, self)
        worker.progress.connect(self._on_progress_message)
        worker.finished.connect(self._on_auth_result)
        if not self._start_worker(worker):
            return
        worker.start()

    def _on_auth_result(self, success, message):
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(100)
        self.progress_bar.setFormat("%p%")
        self._worker_finished(save_config=success)
        self.status_label.setText(message.replace("\n", " | "))
        if not success:
            QMessageBox.warning(self, "连接测试", message)
        else:
            # 认证成功：动态加载当前禅道版本的状态码
            self._refresh_status_codes()
            QMessageBox.information(self, "连接测试", message)

    @staticmethod
    def _build_status_code_map(groups: dict) -> dict:
        """构建状态筛选映射；delay/postponed 也是未关闭状态，归入“激活”。"""
        open_codes = list((groups or {}).get("open") or
                          ["active", "confirmed"])
        closed_codes = list((groups or {}).get("closed") or
                            ["resolved", "closed"])
        for status in ("delay", "postponed"):
            if status not in open_codes and status not in closed_codes:
                open_codes.append(status)
        return {
            "激活": list(open_codes),
            "已关闭": list(closed_codes),
            "激活+已关闭": list(open_codes) + list(closed_codes),
        }

    def _refresh_status_codes(self):
        """从当前连接的禅道服务器动态获取状态码分组，更新 _status_code_map。

        复用 ZentaoClient 单例缓存，避免重复认证/扫描带来的网络请求与日志噪音。
        """
        # 外部TB 源不使用禅道状态码，直接跳过
        if self.config.get("source", {}).get("platform", "zentao") == "teambition":
            return
        zt_cfg = self.config.get("zentao", {})
        # 单例 key：base_url + account + password + branch（branch 变更也要
        # 重新刷新，否则提前 return 会跳过 set_branch_id 同步）
        cache_key = (zt_cfg.get("base_url", ""), zt_cfg.get("account", ""),
                     zt_cfg.get("password", ""),
                     str(zt_cfg.get("filters", {}).get("branch", "")))
        # 同一连接只动态刷新一次：本函数含 GUI 线程内的网络请求（认证 +
        # 状态接口 + 可能的浏览页预热，自建版含 api_delay），状态分组极少变化
        if getattr(self, "_status_refreshed_key", None) == cache_key:
            return
        # 方案需要 VPN 但当前不可达：跳过 GUI 线程内的状态刷新，
        # 否则会卡在连接/读取超时上（VPN 由后台 worker 建立）
        vpn_cfg = getattr(self, "_vpn_config", {}) or {}
        if vpn_cfg.get("enabled"):
            from src.vpn_client import is_reachable, parse_probe_target
            host, port = parse_probe_target(self._current_source_server())
            if host and port and not is_reachable(host, port, timeout=1.5):
                logger.info("VPN 未连接，跳过状态码刷新（避免界面卡顿）")
                return
        # 复用 ZentaoClient 全局缓存（_cloud_browse_cache 等是 class-level 实例共享）
        # 直接通过 source_factory 单例获取 client 即可
        try:
            from src.source_factory import _CLIENT_CACHE
            from src.zentao_client import ZentaoClient

            # 单例缓存 key 与 source_factory 保持一致（不含 branch）
            store_key = (zt_cfg.get("base_url", ""),
                         zt_cfg.get("account", ""),
                         zt_cfg.get("password", ""))
            client = _CLIENT_CACHE.get(store_key)
            if client is None:
                sync_cfg = self.config.get("sync", {})
                client = ZentaoClient(
                    base_url=zt_cfg.get("base_url", ""),
                    account=zt_cfg.get("account", ""),
                    password=zt_cfg.get("password", ""),
                    api_delay=sync_cfg.get("api_delay", 0.5),
                )
                client.authenticate()
                _CLIENT_CACHE[store_key] = client
            # 确保 branch_id 始终同步（即使是缓存的 client）
            filters = zt_cfg.get("filters", {})
            branch = filters.get("branch")
            if branch not in (None, ""):
                client.set_branch_id(int(branch))

            # 复用浏览页缓存（不主动发请求）；如果缓存空，则同步浏览一次
            if not client._cloud_browse_cache and client._cloud_session_auth:
                product_id = zt_cfg.get("filters", {}).get("product")
                # 多值时取第一个预热（缓存按产品索引，其余产品拉取时自建）
                if isinstance(product_id, (list, tuple)):
                    product_id = product_id[0] if product_id else None
                if product_id:
                    try:
                        client._cloud_get_browse(int(product_id),
                                                  params={"recPerPage": 200, "pageID": 1})
                    except Exception as e:
                        logger.debug("预热浏览页缓存失败: %s", e)

            groups = client.fetch_status_groups()
            if groups:
                self._status_code_map = self._build_status_code_map(groups)
                logger.info("动态加载状态码分组: %s", self._status_code_map)
                self._status_refreshed_key = cache_key
        except Exception as e:
            logger.warning("动态加载状态码失败，使用兜底: %s", e)

    def _on_list_bugs(self):
        # 先落盘 UI 当前筛选值，_refresh_status_codes 才能用最新 base_url/凭证
        self._apply_filters_to_config()
        self._refresh_status_codes()
        self.log_text.clear()
        self.status_label.setText("正在获取Bug列表...")
        worker = ListBugsWorker(self.config, parent=self)
        worker.progress.connect(self._on_progress_message)
        worker.finished.connect(self._on_list_result)
        worker.error.connect(self._on_worker_error)
        if not self._start_worker(worker):
            return
        worker.start()

    def _on_list_result(self, bugs):
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(100)
        self.progress_bar.setFormat("%p%")
        # 先取 worker 的 severity_labels 再调 _worker_finished（其内置空 _worker）
        sev_labels = getattr(self._worker, 'severity_labels', {}) if self._worker else {}
        self._worker_finished(save_config=True)
        sev_map = self.config.get("teambition", {}).get("severity_map", {})
        self._log(f"\n共 {len(bugs)} 条 Bug:\n")
        for bug in bugs[:100]:
            s = str(bug.severity).strip() if bug.severity else ""
            label = sev_labels.get(s, s) if sev_labels else s
            tb_sev = sev_map.get(s)
            if tb_sev is None and s.isdigit():
                tb_sev = sev_map.get(int(s))
            sev = f"{label}→{tb_sev}" if tb_sev is not None else (label or "-")
            assignee = (bug.assignedTo or "-")
            title = bug.title or ""
            self._log(f"#{bug.id}  [{bug.status}]  [{sev}]  @{assignee}\n    {title}")
        if len(bugs) > 100:
            self._log(f"\n仅显示前100条，共 {len(bugs)} 条")
        self.status_label.setText(f"共 {len(bugs)} 条Bug")

    def _on_dry_run(self):
        self._apply_filters_to_config()
        self._refresh_status_codes()
        self.log_text.clear()
        self.status_label.setText("试运行中...")
        worker = SyncWorker(self.config, dry_run=True,
                            dingtalk_bot=self._dingtalk_bot, parent=self)
        worker.progress.connect(self._on_sync_progress)
        worker.finished.connect(self._on_sync_result)
        worker.error.connect(self._on_worker_error)
        if not self._start_worker(worker):
            return
        worker.start()

    def _on_full_sync(self):
        self._apply_filters_to_config()
        self._refresh_status_codes()
        # 获取目标项目名称用于确认提示
        tb_cfg = self.config.get("teambition", {})
        project_cfg = tb_cfg.get("project", {})
        project_name = (
            project_cfg.get("name", "")
            or tb_cfg.get("belong_project_value", "")
            or tb_cfg.get("project_name", "")
            or "目标项目"
        )
        reply = QMessageBox.question(
            self, "确认同步",
            f"确定要正式同步到 {project_name} 项目吗？\n\n"
            f"此操作将在 Teambition「{project_name}」项目中创建/更新任务。",
            QMessageBox.Yes | QMessageBox.No,
        )
        if reply != QMessageBox.Yes:
            return

        self.log_text.clear()
        self.status_label.setText("同步中...")
        worker = SyncWorker(self.config, dry_run=False,
                            dingtalk_bot=self._dingtalk_bot, parent=self)
        worker.progress.connect(self._on_sync_progress)
        worker.finished.connect(self._on_sync_result)
        worker.error.connect(self._on_worker_error)
        if not self._start_worker(worker):
            return
        worker.start()

    # ── 定时同步 ──────────────────────────────────────

    def _start_schedule_timer(self):
        """启动定时同步检查器（每分钟检查一次）"""
        if self._schedule_timer is None:
            from gui.qt_compat import QTimer
            self._schedule_timer = QTimer(self)
            self._schedule_timer.timeout.connect(self._check_scheduled_sync)
            self._schedule_timer.start(60000)

    def _start_progress_watchdog(self):
        """进度条看门狗：与配置加载解耦，配置加载失败时也能兜底复位"""
        if self._progress_watchdog is not None:
            return
        from gui.qt_compat import QTimer
        self._progress_watchdog = QTimer(self)
        self._progress_watchdog.timeout.connect(self._reset_stuck_progress)
        self._progress_watchdog.start(2000)

    def _reset_stuck_progress(self):
        """空闲状态下若进度条仍为不确定模式（滚动），强制复位"""
        running = [
            w for w in (getattr(self, "_worker", None),
                        getattr(self, "_update_download_worker", None),
                        getattr(self, "_update_check_worker", None),
                        getattr(self, "_collab_worker", None))
            if w is not None and w.isRunning()
        ]
        if running:
            return
        if self.progress_bar.maximum() == 0:
            self.progress_bar.setRange(0, 100)
            self.progress_bar.setValue(0)
            self.progress_bar.setFormat("%p%")
            logger.info("进度条空闲残留已复位")

    def _load_scheduled_config(self):
        """启动时从 sync.yaml 加载定时同步配置"""
        sync_cfg = self.config.get("sync", {})
        scheduled = sync_cfg.get("scheduled_sync", {})
        if not isinstance(scheduled, dict):
            # 兼容旧版误存为 Python 字面量字符串的配置
            if isinstance(scheduled, str):
                try:
                    import ast
                    parsed = ast.literal_eval(scheduled)
                    if isinstance(parsed, dict):
                        scheduled = parsed
                except Exception as e:
                    logger.warning(
                        "定时同步配置格式无效，已使用默认值: %s", e)
            if not isinstance(scheduled, dict):
                scheduled = {}
        enabled = scheduled.get("enabled", False)
        # 定时导入方案（有序列表；空 = 按当前界面配置）
        profiles = scheduled.get("profiles") or []
        self._schedule_profiles = ([str(p) for p in profiles if p]
                                   if isinstance(profiles, list) else [])
        self._update_schedule_profiles_button()

        def _parse_time(value, default_h, default_m):
            """手写 YAML 的 time: 10:30 会被 PyYAML 解析为 int（六十进制，
            如 10:30→630），直接送 QTime.fromString 会抛 TypeError"""
            if isinstance(value, int):
                # 60 进制还原；超出范围则用默认值
                if 0 <= value < 24 * 60:
                    return QTime(value // 60, value % 60)
                return QTime(default_h, default_m)
            t_ = QTime.fromString(str(value or ""), "HH:mm")
            if not t_.isValid():
                t_ = QTime(default_h, default_m)
            return t_

        t = _parse_time(scheduled.get("time"), 9, 0)
        time2_enabled = bool(scheduled.get("time2_enabled", False))
        t2 = _parse_time(scheduled.get("time2"), 18, 0)
        # 屏蔽信号：逐项 set 会触发 _save_scheduled_config 用中间态
        # （time 未 set、days 未加载）多次写盘
        widgets = ([self.chk_scheduled, self.time_schedule,
                    self.chk_scheduled_notify, self.chk_time2,
                    self.time_schedule2, self.cmb_schedule_mode]
                   + list(self.chk_weekdays))
        for w in widgets:
            w.blockSignals(True)
        try:
            self.chk_scheduled.setChecked(enabled)
            self.time_schedule.setTime(t)
            self.time_schedule.setEnabled(enabled)
            self.chk_scheduled_notify.setEnabled(enabled)
            if scheduled.get("notify", True):
                self.chk_scheduled_notify.setChecked(True)
            self.chk_time2.setChecked(time2_enabled)
            self.chk_time2.setEnabled(enabled)
            self.time_schedule2.setTime(t2)
            self.time_schedule2.setEnabled(enabled and time2_enabled)
            # 同步周期：每天 / 每周
            mode = scheduled.get("mode", "daily")
            self.cmb_schedule_mode.setCurrentIndex(0 if mode == "daily" else 1)
            # 每周同步日（1=周一 ... 7=周日），默认工作日
            days = scheduled.get("days", [])
            if not days:
                days = [1, 2, 3, 4, 5]
            for i, chk in enumerate(self.chk_weekdays, start=1):
                chk.setChecked(i in days)
            self._update_weekday_enabled()
        finally:
            for w in widgets:
                w.blockSignals(False)

    def _on_scheduled_switch_changed(self):
        """开关状态变化：联动时间选择器 + 每周同步日 + 持久化"""
        enabled = self.chk_scheduled.isChecked()
        self.time_schedule.setEnabled(enabled)
        self.chk_scheduled_notify.setEnabled(enabled)
        self.chk_time2.setEnabled(enabled)
        self.time_schedule2.setEnabled(enabled and self.chk_time2.isChecked())
        self._update_weekday_enabled()
        self._save_scheduled_config()

    def _on_time2_changed(self):
        """第二时间点开关变化：联动其时间选择器 + 持久化"""
        self.time_schedule2.setEnabled(
            self.chk_scheduled.isChecked() and self.chk_time2.isChecked())
        self._save_scheduled_config()

    def _update_weekday_enabled(self):
        """根据同步周期更新星期选择的可用状态（每周模式启用，每天模式禁用）"""
        weekly = self.cmb_schedule_mode.currentIndex() == 1
        for chk in self.chk_weekdays:
            chk.setEnabled(weekly)

    def _on_schedule_mode_changed(self):
        """同步周期切换：每周模式启用星期选择，每天模式禁用"""
        self._update_weekday_enabled()
        self._save_scheduled_config()

    def _save_scheduled_config(self):
        """持久化定时同步配置到 sync.yaml"""
        mode = "daily" if self.cmb_schedule_mode.currentIndex() == 0 else "weekly"
        days = [i for i, chk in enumerate(self.chk_weekdays, start=1)
                if chk.isChecked()]
        scheduled = {
            "enabled": self.chk_scheduled.isChecked(),
            "time": self.time_schedule.time().toString("HH:mm"),
            "time2_enabled": self.chk_time2.isChecked(),
            "time2": self.time_schedule2.time().toString("HH:mm"),
            "notify": self.chk_scheduled_notify.isChecked(),
            "mode": mode,
            "days": days,
            "profiles": list(getattr(self, "_schedule_profiles", [])),
        }
        if "sync" not in self.config:
            self.config["sync"] = {}
        self.config["sync"]["scheduled_sync"] = scheduled
        try:
            from gui.yaml_utils import update_yaml_values
            sync_path = os.path.join(self._project_root, "configs", "sync.yaml")
            update_yaml_values(sync_path, {"scheduled_sync": scheduled})
        except Exception as e:
            logger.warning("保存定时同步配置失败: %s", e)
            self.status_label.setText(
                f"设置保存失败：定时同步配置未写入 sync.yaml（{e}）")

    def _check_scheduled_sync(self, now: QTime = None):
        """每分钟检查一次：是否到设定日期和时间触发定时同步

        支持一天最多两个时间点（time / time2_enabled+time2），
        每个时间点当天只触发一次（按 日期:时间 去重）。
        now: 可注入当前时间（测试用），默认取系统时间。
        """
        if not self.chk_scheduled.isChecked():
            return
        # 每周模式：检查今天是否在设定的同步日里（1=周一 ... 7=周日）
        if self.cmb_schedule_mode.currentIndex() == 1:
            today_dow = QDate.currentDate().dayOfWeek()
            checked_days = [i for i, chk in enumerate(self.chk_weekdays, start=1)
                            if chk.isChecked()]
            if today_dow not in checked_days:
                return
        if now is None:
            now = QTime.currentTime()
        targets = [self.time_schedule.time()]
        if self.chk_time2.isChecked():
            targets.append(self.time_schedule2.time())
        today = QDate.currentDate().toString("yyyy-MM-dd")
        now_min = now.hour() * 60 + now.minute()
        for target in targets:
            # 容忍 1 分钟窗口：休眠恢复/事件循环卡顿跨过目标分钟也能补触发
            # （去重键保证每个时间点当天只触发一次）
            target_min = target.hour() * 60 + target.minute()
            if 0 <= now_min - target_min <= 1:
                key = f"{today}:{target.toString('HH:mm')}"
                if key in self._scheduled_last_run_keys:
                    continue
                # 启动成功后才记录去重键：忙/失败时不消费，±1 分钟窗口内
                # 下一分钟还会重试，避免当天该时间点被永久跳过
                if self._run_scheduled_sync():
                    self._scheduled_last_run_keys.add(key)

    def _run_scheduled_sync(self) -> bool:
        """执行定时同步（不弹确认框，静默触发）。返回是否成功启动/已处理"""
        if self._has_running_task():
            self._log("定时同步跳过：有其他任务正在执行", "WARNING")
            return False
        names = list(getattr(self, "_schedule_profiles", []))
        profiles = []
        if names:
            all_profiles = load_profiles(self._ui_profiles_path())
            profiles, missing = resolve_profiles(all_profiles, names)
            if missing:
                self._log(f"[定时方案] 方案不存在，已跳过: "
                          f"{', '.join(missing)}", "WARNING")
            if not profiles:
                # 已选择方案但全部无效：不回退当前界面配置，本次跳过
                self._log("[定时方案] 所选方案均不存在，本次定时任务跳过",
                          "WARNING")
                if self.chk_scheduled_notify.isChecked():
                    QMessageBox.warning(
                        self, "定时任务跳过",
                        "所选定时导入方案均不存在，请重新选择。")
                return True  # 消费去重键，避免每分钟重试
        self.log_text.clear()
        now_str = QTime.currentTime().toString("HH:mm")
        if profiles:
            # 只执行所选方案，不再叠加当前界面配置
            self._log(f"=== 定时方案导入触发（{now_str}）: "
                      f"{len(profiles)} 个方案（仅执行所选方案） ===")
            self._scheduled_chain = {
                "queue": list(profiles),
                "pre": self._collect_ui_profile("__pre_schedule__"),
                "results": [],
                "total": len(profiles),
                "index": 0,
                "current": "",
            }
            return self._run_next_scheduled_profile()
        self._log(f"=== 定时同步触发（{now_str}）===")
        self.status_label.setText(f"定时同步执行中... ({now_str})")
        self._apply_filters_to_config()
        worker = SyncWorker(self.config, dry_run=False,
                            dingtalk_bot=self._dingtalk_bot, parent=self)
        worker.progress.connect(self._on_sync_progress)
        worker.finished.connect(self._on_scheduled_sync_result)
        worker.error.connect(self._on_worker_error)
        if not self._start_worker(worker):
            return False
        worker.start()
        return True

    def _on_scheduled_sync_result(self, stats_text):
        """定时同步完成：日志记录 + 可选弹窗提示"""
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(100)
        self.progress_bar.setFormat("%p%")
        self._worker_finished(save_config=True)
        self.status_label.setText(stats_text)
        self._log(f"定时同步完成: {stats_text}")
        if self.chk_scheduled_notify.isChecked():
            QMessageBox.information(self, "定时同步完成", stats_text)

    # ── 定时按方案导入 ────────────────────────────────

    def _update_schedule_profiles_button(self):
        if not hasattr(self, "btn_schedule_profiles"):
            return
        profiles = list(getattr(self, "_schedule_profiles", []))
        self.btn_schedule_profiles.setText(format_profiles_summary(profiles))
        tip = ("定时导入方案: " + format_profiles_summary(profiles, 200)
               if profiles else "未选择方案：定时任务按当前界面配置导入")
        self.btn_schedule_profiles.setToolTip(tip + "\n点击选择/排序")

    def _on_select_schedule_profiles(self):
        """打开方案选择框：勾选并排序定时导入方案"""
        from gui.schedule_profiles_dialog import ScheduleProfilesDialog
        names = [p.get("name")
                 for p in load_profiles(self._ui_profiles_path())
                 if p.get("name")]
        if not names:
            QMessageBox.information(
                self, "定时导入方案",
                "暂无已保存的界面方案，定时任务将按当前界面配置导入。\n\n"
                "如需按方案执行，请先在源平台行右侧「保存方案」。")
            return
        dlg = ScheduleProfilesDialog(names, self._schedule_profiles, self)
        if not exec_dialog(dlg):
            return
        self._schedule_profiles = dlg.selected_profiles()
        self._update_schedule_profiles_button()
        self._save_scheduled_config()
        self._log(f"[定时方案] 已选择: "
                  f"{format_profiles_summary(self._schedule_profiles)}")

    def _schedule_next_scheduled_profile(self):
        """当前方案结束后，间隔 10s 再执行下一个方案（最后一个直接收尾）。"""
        chain = getattr(self, "_scheduled_chain", None)
        if not chain:
            return
        if not chain["queue"]:
            self._run_next_scheduled_profile()
            return
        delay = int(getattr(self, "_scheduled_profile_interval_ms",
                            SCHEDULED_PROFILE_INTERVAL_MS))
        if delay <= 0:
            self._run_next_scheduled_profile()
            return
        seconds = delay / 1000.0
        self._log(f"[定时方案] 等待 {seconds:g} 秒后执行下一方案...")
        self.status_label.setText(
            f"定时方案等待中（{seconds:g}s 后执行下一方案）...")
        _single_shot(delay, self._run_next_scheduled_profile)

    def _run_next_scheduled_profile(self) -> bool:
        """执行链：按顺序启动下一个方案；队列空则收尾"""
        chain = getattr(self, "_scheduled_chain", None)
        if not chain:
            return False
        if not chain["queue"]:
            self._finish_scheduled_chain()
            return True
        profile = chain["queue"].pop(0)
        chain["index"] += 1
        name = profile.get("name", "")
        chain["current"] = name
        self._log(f"=== 定时方案 [{chain['index']}/{chain['total']}] "
                  f"{name} 开始 ===")
        self.status_label.setText(
            f"定时方案导入中 [{chain['index']}/{chain['total']}]: {name}")
        # 只执行所选方案自己的配置（不叠加当前界面）；跳过方案里的
        # 定时同步项，避免改掉正在运行的定时任务
        self._apply_ui_profile(profile, skip_schedule_fields=True)
        self._apply_filters_to_config()
        worker = SyncWorker(self.config, dry_run=False,
                            dingtalk_bot=self._dingtalk_bot, parent=self)
        worker.progress.connect(self._on_sync_progress)
        worker.finished.connect(self._on_scheduled_profile_result)
        worker.error.connect(self._on_scheduled_profile_error)
        if not self._start_worker(worker):
            chain["results"].append((name, "", "启动失败（有任务占用）"))
            self._log(f"[定时方案] {name} 启动失败，终止剩余方案", "WARNING")
            self._finish_scheduled_chain()
            return False
        worker.start()
        return True

    def _on_scheduled_profile_result(self, stats_text):
        chain = getattr(self, "_scheduled_chain", None)
        if not chain:
            self._on_scheduled_sync_result(stats_text)
            return
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(100)
        self.progress_bar.setFormat("%p%")
        self._worker_finished(save_config=False)
        name = chain.get("current", "")
        chain["results"].append((name, stats_text, None))
        self._log(f"[定时方案] {name} 完成: {stats_text}")
        self._schedule_next_scheduled_profile()

    def _on_scheduled_profile_error(self, msg, detail=""):
        chain = getattr(self, "_scheduled_chain", None)
        if not chain:
            self._on_worker_error(msg, detail)
            return
        name = chain.get("current", "")
        chain["results"].append((name, "", msg))
        self._log(f"[定时方案] {name} 失败: {msg}", "ERROR")
        if detail:
            logger.warning("[定时方案] %s 错误详情: %s", name, detail)
        self._worker = None
        self._set_busy(False)
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.setFormat("%p%")
        self._schedule_next_scheduled_profile()

    def _finish_scheduled_chain(self):
        """全部方案执行完毕：恢复触发前界面并汇总结果"""
        chain = getattr(self, "_scheduled_chain", None)
        self._scheduled_chain = None
        if not chain:
            return
        pre = chain.get("pre")
        if pre:
            self._apply_ui_profile(pre, skip_schedule_fields=True)
            self._apply_filters_to_config()
            try:
                self._save_config_to_yaml()
            except Exception as e:
                logger.warning("恢复运行前配置保存失败: %s", e)
        lines = []
        for name, stats, err in chain["results"]:
            lines.append(f"{name}: " + (f"失败 - {err}" if err else stats))
        summary = "\n".join(lines) if lines else "未执行任何方案"
        failed = sum(1 for _n, _s, err in chain["results"] if err)
        status = f"定时方案导入完成（成功 {len(chain['results']) - failed} / 失败 {failed}）"
        self._log(f"[定时方案] 全部完成（{len(chain['results'])} 个方案，"
                  f"失败 {failed} 个）\n{summary}")
        self.status_label.setText(status)
        if self.chk_scheduled_notify.isChecked():
            QMessageBox.information(self, "定时方案导入完成", summary)

    # ── 进度与结果 ──────────────────────────────────────

    def _on_sync_progress(self, current, total, message):
        # 任务已结束/已切换：忽略迟到的进度信号，避免把已复位的进度条
        # 再次置为滚动模式
        if getattr(self, "_worker", None) is None:
            return
        if total > 0:
            # 确定模式：显示百分比
            if self.progress_bar.maximum() == 0:
                self.progress_bar.setRange(0, 100)
            pct = int(current / total * 100)
            self.progress_bar.setValue(pct)
            self.progress_bar.setFormat(f"{message} %p%")
        else:
            # 不确定模式：动画滚动条，提示当前阶段
            self.progress_bar.setRange(0, 0)
            self.progress_bar.setFormat(message)
        self.status_label.setText(message)

    def _on_sync_result(self, stats_text):
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(100)
        self.progress_bar.setFormat("%p%")
        self._worker_finished(save_config=True)
        self.status_label.setText(stats_text)
        QMessageBox.information(self, "同步完成", stats_text)

    def _on_config(self):
        try:
            dlg = ConfigDialog(
                os.path.join(self._project_root, "configs"), parent=self)
            result = exec_dialog(dlg)
            if result == QDialog.Accepted:
                self._load_config()
        except Exception as e:
            logger.exception("打开配置对话框失败")
            QMessageBox.critical(
                self, "错误",
                f"无法打开配置对话框：{e}\n\n"
                f"请检查程序目录下 configs/ 是否存在且有读写权限。")

    # ── 通用回调 ──────────────────────────────────────

    def _on_progress_message(self, msg):
        self.status_label.setText(msg)
        # 列出/连接测试只发阶段文字、没有数量进度：用不确定模式表明
        # 程序仍在工作（否则进度条会长时间停在 0%）
        worker = getattr(self, "_worker", None)
        if worker is not None and worker.isRunning():
            self.progress_bar.setRange(0, 0)
            self.progress_bar.setFormat(msg)

    # ── 自动更新 ──────────────────────────────────────

    def _start_periodic_update_check(self):
        """周期性自动检查更新：每分钟 tick，按 check_interval_hours 判断是否复查

        update.yaml 的 check_interval_hours：0 或空 = 仅启动时检查一次（默认 8h）
        """
        try:
            interval = self.config.get("update", {}).get("check_interval_hours", 8)
        except Exception:
            interval = 24
        if not interval or interval <= 0:
            return
        from gui.qt_compat import QTimer
        self._last_update_check_ts = 0.0  # 启动后 2 秒的检查视为第一次
        self._update_check_timer = QTimer(self)
        self._update_check_timer.timeout.connect(self._check_periodic_update)
        self._update_check_timer.start(60000)

    def _check_periodic_update(self):
        """定时 tick：距上次检查超过间隔才发起（worker 忙时 60s 后重试）"""
        try:
            interval = self.config.get("update", {}).get("check_interval_hours", 8)
        except Exception:
            interval = 24
        if not interval or interval <= 0:
            return
        import time
        if time.time() - self._last_update_check_ts < interval * 3600:
            return
        # 不在此更新 ts：_check_for_updates 发起成功后会更新，
        # 若被 guard 拦截（任务/下载中）则 60s 后重试
        self._check_for_updates(manual=False)

    def _check_for_updates(self, manual=False):
        """后台检查更新（非阻塞）"""
        if getattr(self, "_scheduled_chain", None):
            if manual:
                QMessageBox.information(
                    self, "提示", "定时导入任务正在执行，请稍后再检查更新")
            return
        if self._worker and self._worker.isRunning():
            if manual:
                QMessageBox.information(self, "提示", "有任务正在执行，请稍后再检查更新")
            return
        if self._update_download_worker and self._update_download_worker.isRunning():
            if manual:
                QMessageBox.information(self, "提示", "正在下载更新，请等待完成")
            return
        if self._update_check_worker and self._update_check_worker.isRunning():
            if manual:
                # 正在跑的检查无论结果如何都会弹窗提示，无需补发
                QMessageBox.information(self, "提示",
                                        "正在检查更新，请稍候查看结果")
            return
        update_cfg = self.config.get("update", {})
        if not update_cfg.get("enabled", True):
            if manual:
                QMessageBox.information(self, "提示", "更新功能已禁用")
            return
        repo = update_cfg.get("repository", "")
        if not repo:
            if manual:
                QMessageBox.information(self, "提示", "未配置更新仓库地址")
            return

        self._manual_check_pending = manual
        if manual:
            self._set_busy(True)
        import time
        self._last_update_check_ts = time.time()
        self._update_check_worker = UpdateCheckWorker(self.config, parent=self)
        self._update_check_worker.progress.connect(self._on_update_check_progress)
        self._update_check_worker.finished.connect(self._on_update_check_result)
        self._update_check_worker.error.connect(self._on_update_check_error)
        self._update_check_worker.start()

    def _on_update_check_progress(self, msg):
        self.status_label.setText(msg)

    def _on_update_check_error(self, msg, detail):
        logger.warning("更新检查失败: %s\n%s", msg, detail)
        self.status_label.setText(f"更新检查失败: {msg}")
        if self._manual_check_pending:
            self._manual_check_pending = False
            self._set_busy(False)
            QMessageBox.warning(self, "更新检查失败", f"检查更新时出错:\n{msg}")
        self._update_check_worker = None

    def _on_update_check_result(self, result):
        """更新检查完成"""
        self._update_check_worker = None
        # 仅手动检查占用过 busy；自动检查不得清除（用户可能正在同步）
        was_manual = self._manual_check_pending
        self._manual_check_pending = False
        msg = result.get("message", "")
        if not result.get("has_update"):
            if was_manual:
                self._set_busy(False)
                QMessageBox.information(self, "检查更新", msg or "未发现新版本")
            elif "已是最新" in msg:
                self.status_label.setText(msg)
            return

        info = result.get("info")
        if not info:
            if was_manual:
                self._set_busy(False)
                QMessageBox.warning(
                    self, "检查更新",
                    "返回的版本信息不完整，请稍后重试。")
            return

        # 检查最低版本
        from gui.updater import compare_versions
        current = result.get("current", "")
        # 只显示当前版本更新说明：找到以 "v{info.version}" 开头的那一段
        # release_notes 格式：多版本用 \n\n 分隔，每段以 "vX.Y.Z ..." 开头
        notes_raw = info.release_notes or ""
        latest_notes = ""
        for segment in notes_raw.split("\n\n"):
            seg = segment.strip()
            if seg.startswith(f"v{info.version}"):
                latest_notes = seg
                break
        if not latest_notes:
            # 兜底：取首段（可能没有 vX.Y.Z 前缀）
            latest_notes = notes_raw.split("\n\n", 1)[0].strip()
        if info.min_version and compare_versions(current, info.min_version) > 0:
            if was_manual:
                self._set_busy(False)
            QMessageBox.warning(
                self, "版本过旧",
                f"当前版本 v{current} 低于最低可更新版本 v{info.min_version}，\n"
                f"请手动下载最新版本 v{info.version}。\n\n"
                f"更新说明:\n{latest_notes}"
            )
            return

        # 弹窗提示更新
        reply = QMessageBox.information(
            self, f"发现新版本 v{info.version}",
            f"当前版本: v{current}\n"
            f"最新版本: v{info.version} ({info.release_date})\n\n"
            f"更新说明:\n{latest_notes}\n\n"
            f"是否立即更新？",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.Yes,
        )
        if reply == QMessageBox.Yes:
            self._start_download_update(info, result.get("best_mirror"),
                                         result.get("sorted_mirrors", []))
        elif was_manual:
            self._set_busy(False)

    def _start_download_update(self, version_info, best_mirror, sorted_mirrors):
        """开始下载更新"""
        self._set_busy(True)
        self.status_label.setText("正在下载更新...")
        self.progress_bar.setRange(0, 0)

        self._update_download_worker = UpdateDownloadWorker(
            self.config, version_info, best_mirror, sorted_mirrors, parent=self
        )
        self._update_download_worker.progress.connect(self._on_update_download_progress)
        self._update_download_worker.finished.connect(self._on_update_download_result)
        self._update_download_worker.error.connect(self._on_update_download_error)
        self._update_download_worker.start()

    def _on_update_download_progress(self, downloaded, total, speed_msg):
        if getattr(self, "_update_download_worker", None) is None:
            return
        if total > 0:
            if self.progress_bar.maximum() == 0:
                self.progress_bar.setRange(0, 100)
            pct = int(downloaded / total * 100)
            self.progress_bar.setValue(pct)
            self.progress_bar.setFormat(f"{speed_msg} %p%")
        else:
            self.progress_bar.setRange(0, 0)
            self.progress_bar.setFormat(speed_msg)
        self.status_label.setText(speed_msg)

    def _on_update_download_result(self, bat_path):
        """下载完成，提示重启"""
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(100)
        self.progress_bar.setFormat("%p%")
        self._update_download_worker = None
        self._set_busy(False)
        self._update_bat_path = bat_path

        reply = QMessageBox.information(
            self, "下载完成",
            "新版本已下载并校验通过。\n"
            "点击「确定」将重启应用以完成更新。",
            QMessageBox.Ok | QMessageBox.Cancel,
            QMessageBox.Ok,
        )
        if reply == QMessageBox.Ok:
            self._apply_update_and_restart()

    def _on_update_download_error(self, msg, detail):
        self._update_download_worker = None
        self._set_busy(False)
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.setFormat("%p%")
        QMessageBox.critical(self, "更新失败", f"下载更新失败:\n{msg}")

    def _apply_update_and_restart(self):
        """执行 bat 替换脚本并退出"""
        import subprocess
        import os as _os
        bat_path = self._update_bat_path
        if not bat_path or not os.path.exists(bat_path):
            QMessageBox.warning(
                self, "更新失败",
                f"更新替换脚本不存在：\n{bat_path or '(未生成)'}\n\n"
                f"请重新检查更新并下载，或手动解压发布包覆盖安装。")
            return

        # 更新要替换 exe/_internal：任务运行中或存在其他窗口都会造成文件占用
        if getattr(self, "_worker", None) is not None and self._worker.isRunning():
            QMessageBox.warning(
                self, "更新暂缓",
                "有任务正在执行（同步/列出缺陷/附件上传等）。\n"
                "请等待任务完成后再点击更新，否则程序文件被占用会导致更新失败。")
            return
        if getattr(self, "_scheduled_chain", None):
            QMessageBox.warning(
                self, "更新暂缓",
                "定时导入任务正在执行，请等待完成后再更新。")
            return
        try:
            others = find_other_app_instances()
        except Exception:
            others = []
        if others:
            QMessageBox.warning(
                self, "请先关闭其他窗口",
                "检测到本程序还有 {0} 个窗口/实例正在运行（PID: {1}）。\n\n"
                "更新需要替换程序文件，请先关闭这些窗口后重新点击更新，"
                "否则会因文件占用导致升级失败。".format(
                    len(others), "、".join(str(p) for p in others)))
            return
        try:
            from src.vpn_client import terminate_active_connections
            exe_dir = _os.path.dirname(_os.path.abspath(sys.executable))
            killed = terminate_active_connections(exe_dir)
            if killed:
                logger.info("更新前已结束 %d 个 OpenConnect 进程", killed)
                import time
                time.sleep(1.0)
        except Exception as e:
            logger.warning("更新前清理 VPN 子进程失败（继续尝试更新）: %s", e)

        try:
            subprocess.Popen(
                ['cmd', '/c', bat_path],
                creationflags=(subprocess.CREATE_NEW_CONSOLE
                               | subprocess.CREATE_NEW_PROCESS_GROUP),
                cwd=os.path.dirname(bat_path),
                env={**_os.environ,
                     "TB_UPDATE_EXE": _os.path.abspath(sys.executable)},
            )
        except Exception as e:
            logger.exception("启动更新脚本失败")
            QMessageBox.critical(
                self, "更新失败",
                f"无法启动更新脚本：{e}\n\n"
                f"请手动运行 {bat_path}，或手动解压发布包覆盖安装。")
            return
        # 立即强制退出 Python 进程，不等 QThread / GC，
        # 让 _internal 里的 dll 句柄立即释放（避免 robocopy 失败）
        _os._exit(0)

    def _on_manual_check_update(self):
        """手动检查更新"""
        self._check_for_updates(manual=True)
