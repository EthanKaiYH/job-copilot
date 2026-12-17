"""D1/D2：所有 require_admin 入口的 403 与零业务副作用回归。

匿名和无效 token 使用同一组真实路由、方法和合法请求体；管理员阳性对照
证明这些请求不会停在 422，也防止依赖被误改成“永远 403”后测试仍然通过。
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest


_KB_GETTER = "app.api.knowledge.get_builtin_knowledge_service"
_ADMIN_ROUTES = [
    {
        "id": "entries-read-sensitive",
        "method": "GET",
        "path": "/api/v1/knowledge/entries?status=approved&limit=1",
        "json": None,
        "target": _KB_GETTER,
        "service_method": "list_entries",
    },
    {
        "id": "entries-model-and-write",
        "method": "POST",
        "path": "/api/v1/knowledge/entries",
        "json": {"content": "面试常见技术问题"},
        "target": _KB_GETTER,
        "service_method": "add_entry",
    },
    {
        "id": "entry-update-write",
        "method": "PUT",
        "path": "/api/v1/knowledge/entries/ke_x",
        "json": {"title": "新标题"},
        "target": _KB_GETTER,
        "service_method": "update_entry",
    },
    {
        "id": "entry-delete-write",
        "method": "DELETE",
        "path": "/api/v1/knowledge/entries/ke_x",
        "json": None,
        "target": _KB_GETTER,
        "service_method": "remove_entry",
    },
    {
        "id": "import-write",
        "method": "POST",
        "path": "/api/v1/knowledge/import",
        "json": {
            "entries": [{"title": "t", "category": "general", "content": "c"}],
            "dry_run": False,
        },
        "target": _KB_GETTER,
        "service_method": "import_entries",
    },
    {
        "id": "rebuild-model-and-write",
        "method": "POST",
        "path": "/api/v1/knowledge/rebuild",
        "json": None,
        "target": _KB_GETTER,
        "service_method": "rebuild_index",
    },
    {
        "id": "self-expand-model-and-write",
        "method": "POST",
        "path": "/api/v1/knowledge/self-expand",
        "json": {"count": 1},
        "target": _KB_GETTER,
        "service_method": "self_expand",
    },
    {
        "id": "export-read-sensitive",
        "method": "GET",
        "path": "/api/v1/knowledge/export?status=approved",
        "json": None,
        "target": _KB_GETTER,
        "service_method": "export_entries",
    },
    {
        "id": "keycheck-model-and-sensitive",
        "method": "GET",
        "path": "/api/v1/system/keycheck",
        "json": None,
        "target": "app.api.system.check_all",
        "service_method": None,
        "positive": MagicMock(all_passed=True, results=[]),
    },
    {
        "id": "stats-summary-read-sensitive",
        "method": "GET",
        "path": "/api/v1/admin/stats/summary?hours=1",
        "json": None,
        "target": "app.api.admin.admin_summary",
        "service_method": None,
        "positive": {"total": {}},
    },
    {
        "id": "stats-recent-read-sensitive",
        "method": "GET",
        "path": "/api/v1/admin/stats/usage/recent?limit=1",
        "json": None,
        "target": "app.api.admin.recent_usage",
        "service_method": None,
        "positive": [],
    },
    {
        "id": "site-profile-publish-write",
        "method": "POST",
        "path": "/api/v1/admin/profile/site/publish",
        "json": {"conversation_id": "c_test"},
        "target": "app.services.site_profile_service.ingest_site_profile",
        "service_method": None,
        "positive": {"version": 1},
    },
]


@pytest.fixture()
def client():
    from fastapi.testclient import TestClient

    from app.main import app

    return TestClient(app, raise_server_exceptions=False)


def _admin_headers():
    from app.core.security import create_token

    return {"X-Admin-Token": create_token("admin")}


def _knowledge_service_double():
    service = MagicMock()
    service.list_entries.return_value = []
    service.add_entry.return_value = {
        "approved": True,
        "entry_id": "ke_test",
        "review": {"reason": ""},
    }
    service.update_entry.return_value = {"entry_id": "ke_x", "version": 2}
    service.remove_entry.return_value = None
    service.import_entries.return_value = {
        "dry_run": False,
        "new": 1,
        "duplicate": 0,
        "invalid": 0,
        "details": [],
    }
    service.rebuild_index.return_value = {"chunk_count": 0}
    service.self_expand.return_value = {"added": [], "rejected": []}
    service.export_entries.return_value = {
        "schema_version": 1,
        "exported_at": "t",
        "count": 0,
        "sha256": "a" * 64,
        "entries": [],
    }
    return service


@pytest.mark.parametrize("case", _ADMIN_ROUTES, ids=lambda case: case["id"])
@pytest.mark.parametrize(
    "headers",
    [{}, {"X-Admin-Token": "definitely-not-a-valid-admin-token"}],
    ids=["anonymous", "invalid-token"],
)
def test_admin_rejection_has_no_business_side_effects(
    client, monkeypatch, case, headers
):
    side_effects = []

    def forbidden(*args, **kwargs):
        side_effects.append((args, kwargs))
        raise AssertionError("被拒绝请求触发了业务替身")

    monkeypatch.setattr(case["target"], forbidden)

    response = client.request(
        case["method"], case["path"], headers=headers, json=case["json"]
    )

    assert response.status_code == 403
    assert response.json()["detail"] == "需要管理员权限"
    assert side_effects == []


@pytest.mark.parametrize("case", _ADMIN_ROUTES, ids=lambda case: case["id"])
def test_correct_admin_token_reaches_only_the_expected_business_call(
    client, monkeypatch, case
):
    service_method = case["service_method"]
    if service_method is not None:
        service = _knowledge_service_double()
        getter = MagicMock(return_value=service)
        monkeypatch.setattr(case["target"], getter)
        business_call = getattr(service, service_method)
    else:
        getter = None
        service = None
        business_call = MagicMock(return_value=case["positive"])
        monkeypatch.setattr(case["target"], business_call)

    response = client.request(
        case["method"],
        case["path"],
        headers=_admin_headers(),
        json=case["json"],
    )

    assert response.status_code == 200, response.text
    assert response.json()["code"] == "success"
    business_call.assert_called_once()
    if getter is not None:
        getter.assert_called_once_with()
        assert len(service.method_calls) == 1
