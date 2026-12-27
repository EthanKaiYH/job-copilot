"""Phase 1 骨架冒烟测试：TCA 模块导入、技能注册、模板加载器边界、API 路由。

conftest 的 _isolated_resources 会把资源目录指到临时目录，因此模板边界测试
先把真实技能目录复制进隔离根，再对副本验证（与 test_resume_template 同思路）。
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

_REAL_SKILL = Path(__file__).resolve().parents[1] / "resources" / "skills" / "technical-competency-auditor"


def test_tca_modules_import():
    from app.repositories import (
        TcaProject,
        TcaProjectRepository,
        TcaScanSnapshot,
        TcaScanSnapshotRepository,
    )
    from app.schemas.tca import TcaProjectCreate, TcaProjectOut, TcaScanSnapshotOut
    from app.services import tca_project_service
    from app.utils import tca_resource_loader

    assert TcaProject is not None
    assert TcaProjectRepository is not None
    assert TcaScanSnapshot is not None
    assert TcaScanSnapshotRepository is not None
    assert TcaProjectCreate is not None
    assert TcaProjectOut is not None
    assert TcaScanSnapshotOut is not None
    assert tca_project_service is not None
    assert tca_resource_loader is not None


def test_tca_skill_registered_not_exposed():
    from app.utils.skill_loader import SKILL_META

    meta = SKILL_META.get("technical-competency-auditor")
    assert meta is not None
    assert meta["group"] == "能力评估"
    assert meta["exposed"] is False


@pytest.fixture()
def isolated_skill(tmp_path, monkeypatch):
    """把真实 TCA 技能目录复制进隔离资源根，返回技能目录路径。"""
    from app.utils import ResourceUtils

    root = tmp_path / "resources"
    root.mkdir()
    target = root / "skills" / "technical-competency-auditor"
    shutil.copytree(_REAL_SKILL, target)
    monkeypatch.setattr(ResourceUtils, "_RESOURCE_PATH", str(root))
    return target


def test_tca_template_loader_boundaries(isolated_skill):
    from app.utils import tca_resource_loader

    templates = tca_resource_loader.list_templates()
    assert templates, "TCA 技能目录下应至少有 1 个 .md 模板"
    assert all(t.startswith("templates/") and t.endswith(".md") for t in templates)

    # 正常模板可读
    content = tca_resource_loader.load_template(templates[0])
    assert isinstance(content, str) and len(content) > 0

    # 非 .md 一律拒绝
    with pytest.raises((ValueError, FileNotFoundError)):
        tca_resource_loader.load_template("templates/evil.py")

    # 路径穿越一律拒绝
    with pytest.raises((ValueError, FileNotFoundError)):
        tca_resource_loader.load_template("templates/../../SKILL.md")
    with pytest.raises((ValueError, FileNotFoundError)):
        tca_resource_loader.load_template("../../etc/passwd")


def test_tca_api_routes_registered():
    from app.api import tca as tca_api

    paths = {route.path for route in tca_api.router.routes}
    assert "/api/v1/tca/projects" in paths
    assert "/api/v1/tca/projects/{project_id}" in paths
