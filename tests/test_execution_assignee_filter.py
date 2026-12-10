"""执行接口列表返回英文账号时，指派人筛选需能匹配中文配置名"""
import pytest

from src.models import ZentaoBug
from src.zentao_client import ZentaoClient

pytest.importorskip("pypinyin")


def _client():
    c = ZentaoClient.__new__(ZentaoClient)
    c._cloud_session_auth = False
    c._execution_endpoint_ids = set()
    return c


def _bug(assignee, account="", status="active", opened="2026-12-08"):
    b = ZentaoBug(id=1, title="t")
    b.assignedTo = assignee
    b.assignedToAccount = account
    b.status = status
    b.openedDate = opened
    return b


class TestExecutionAssigneePinyin:
    def test_english_account_matches_chinese_config(self):
        c = _client()
        assert c._passes_filters_with_assignees(
            _bug("lishenping", "lishenping"), None, None, None,
            {"李深平"}) is True

    def test_other_account_does_not_match(self):
        c = _client()
        assert c._passes_filters_with_assignees(
            _bug("weiwenquan", "weiwenquan"), None, None, None,
            {"李深平"}) is False

    def test_direct_chinese_name_still_matches(self):
        c = _client()
        assert c._passes_filters_with_assignees(
            _bug("李深平"), None, None, None, {"李深平"}) is True

    def test_configured_english_account_matches(self):
        c = _client()
        assert c._passes_filters_with_assignees(
            _bug("lishenping", "lishenping"), None, None, None,
            {"lishenping"}) is True

    def test_pinyin_variants_rotation(self):
        c = _client()
        variants = c._pinyin_variants("李深平")
        assert "lishenping" in variants
        assert "shenpingli" in variants

    def test_fetch_bugs_keeps_execution_bug_with_account(self):
        """执行接口返回 assignedTo=lishenping，配置指派人=李深平 → 不应被过滤"""
        c = _client()
        c._execution_endpoint_ids = {649}
        raw = {
            "total": 1,
            "bugs": [{
                "id": 67836,
                "title": "【EVT】跌落现象",
                "status": "active",
                "assignedTo": "lishenping",
                "product": 413,
                "project": 649,
                "openedDate": "2026-12-08T10:12:52Z",
            }],
        }
        c._request = lambda *a, **k: raw
        bugs, _total = c.fetch_bugs(
            product_id=413, project_id=649,
            statuses=["active", "confirmed", "delay", "postponed"],
            assigned_to=["李深平"], page=1, limit=200)
        assert [b.id for b in bugs] == [67836]
