"""TCA Phase 2 测试：ZIP 安全解压（§7.2）、确定性清点（§7.3）、扫描服务（§7.4）。

分两层：
- 纯单元（zip 安全 / 清点）：不依赖数据库，任何环境可跑；
- 服务集成：走真实 MySQL（沿用 test_mysql_integration 的探测-跳过模式，
  本机 3306 不可达时整组跳过，不算作失败）。
"""

from __future__ import annotations

import io
import uuid
import zipfile
from datetime import datetime, timezone
from pathlib import Path

import pytest

from app.utils import tca_inventory, tca_zip


# —— §7.2 ZIP 安全 ——


def _make_zip(entries: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, data in entries.items():
            archive.writestr(name, data)
    return buffer.getvalue()


def test_zip_rejects_path_traversal():
    with pytest.raises(tca_zip.ZipSafetyError):
        tca_zip.extract_zip_safely(
            _make_zip({"../../evil.py": b"x"}),
            Path("tmp") / "a",
            max_zip_bytes=10 * 1024 * 1024,
            max_entries=100,
            max_single_file_bytes=1024 * 1024,
            max_total_uncompressed_bytes=10 * 1024 * 1024,
            max_ratio=100,
            max_files=100,
        )


def test_zip_rejects_absolute_path():
    for bad in ("/etc/evil.py", "C:/evil.py", "\\\\server\\share\\evil.py"):
        with pytest.raises(tca_zip.ZipSafetyError):
            tca_zip.extract_zip_safely(
                _make_zip({bad: b"x"}),
                Path("tmp") / "b",
                max_zip_bytes=10 * 1024 * 1024,
                max_entries=100,
                max_single_file_bytes=1024 * 1024,
                max_total_uncompressed_bytes=10 * 1024 * 1024,
                max_ratio=100,
                max_files=100,
            )


def test_zip_rejects_symlink_entry():
    info = zipfile.ZipInfo("link.py")
    info.external_attr = (0o120777 << 16)  # S_IFLNK
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(info, b"/etc/passwd")
    with pytest.raises(tca_zip.ZipSafetyError):
        tca_zip.extract_zip_safely(
            buffer.getvalue(),
            Path("tmp") / "c",
            max_zip_bytes=10 * 1024 * 1024,
            max_entries=100,
            max_single_file_bytes=1024 * 1024,
            max_total_uncompressed_bytes=10 * 1024 * 1024,
            max_ratio=100,
            max_files=100,
        )


def test_zip_rejects_oversize_zip():
    with pytest.raises(tca_zip.ZipSafetyError):
        tca_zip.extract_zip_safely(
            _make_zip({"a.py": b"x" * 100}),
            Path("tmp") / "d",
            max_zip_bytes=10,
            max_entries=100,
            max_single_file_bytes=1024 * 1024,
            max_total_uncompressed_bytes=10 * 1024 * 1024,
            max_ratio=100,
            max_files=100,
        )


def test_zip_rejects_zip_bomb_ratio():
    # DEFLATE 压 100000 个 '0'：压缩后仅几百字节，比 100 阈值大得多
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("bomb.txt", b"0" * 100000)
    with pytest.raises(tca_zip.ZipSafetyError):
        tca_zip.extract_zip_safely(
            buffer.getvalue(),
            Path("tmp") / "e",
            max_zip_bytes=10 * 1024 * 1024,
            max_entries=100,
            max_single_file_bytes=1024 * 1024,
            max_total_uncompressed_bytes=10 * 1024 * 1024,
            max_ratio=100,
            max_files=100,
        )


def test_zip_rejects_duplicate_paths():
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("a.py", b"x")
        archive.writestr("a.py", b"y")
    with pytest.raises(tca_zip.ZipSafetyError):
        tca_zip.extract_zip_safely(
            buffer.getvalue(),
            Path("tmp") / "f",
            max_zip_bytes=10 * 1024 * 1024,
            max_entries=100,
            max_single_file_bytes=1024 * 1024,
            max_total_uncompressed_bytes=10 * 1024 * 1024,
            max_ratio=100,
            max_files=100,
        )


def test_zip_skips_sensitive_and_excluded(tmp_path):
    result = tca_zip.extract_zip_safely(
        _make_zip(
            {
                "src/app.py": b"x = 1\n",
                "src/.env": b"SECRET=1\n",
                "src/id_rsa": b"fake-key\n",
                "src/cert.pem": b"fake-cert\n",
                "node_modules/junk/index.js": b"junk\n",
                "README.md": b"# demo\n",
            }
        ),
        tmp_path,
        max_zip_bytes=10 * 1024 * 1024,
        max_entries=100,
        max_single_file_bytes=1024 * 1024,
        max_total_uncompressed_bytes=10 * 1024 * 1024,
        max_ratio=100,
        max_files=100,
    )
    extracted = {f.path for f in result.files}
    assert extracted == {"src/app.py", "README.md"}
    assert "src/.env" in result.skipped_sensitive
    assert "src/id_rsa" in result.skipped_sensitive
    assert "src/cert.pem" in result.skipped_sensitive
    assert "node_modules/junk/index.js" in result.skipped_excluded


def test_zip_rejects_bad_zip():
    with pytest.raises(tca_zip.ZipSafetyError):
        tca_zip.extract_zip_safely(
            b"not a zip",
            Path("tmp") / "g",
            max_zip_bytes=10 * 1024 * 1024,
            max_entries=100,
            max_single_file_bytes=1024 * 1024,
            max_total_uncompressed_bytes=10 * 1024 * 1024,
            max_ratio=100,
            max_files=100,
        )


# —— §7.3 确定性清点 ——


@pytest.fixture()
def sample_project(tmp_path) -> Path:
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "main.py").write_text(
        "import os\n\n"
        "from fastapi import FastAPI\n\n"
        "@app.get('/x')\n"
        "def handler():\n"
        "    return {'ok': True}\n\n"
        "class Service:\n"
        "    def run(self):\n"
        "        return 1\n",
        encoding="utf-8",
    )
    (tmp_path / "app" / "utils.js").write_text(
        "function helper() { return 1 }\nconst answer = 42\n",
        encoding="utf-8",
    )
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_main.py").write_text(
        "def test_handler():\n    assert True\n",
        encoding="utf-8",
    )
    (tmp_path / "README.md").write_text("# demo project\n", encoding="utf-8")
    (tmp_path / "requirements.txt").write_text("fastapi\nuvicorn\n", encoding="utf-8")
    return tmp_path


def test_inventory_python_ast_exact_lines(sample_project):
    inv = tca_inventory.build_inventory(sample_project, max_file_bytes=64 * 1024, max_files=100)
    main_file = next(f for f in inv.files if f.path == "app/main.py")
    names = {s.name: s for s in main_file.symbols}
    assert "Service" in names and names["Service"].kind == "class"
    assert names["Service"].line_start == 9 and names["Service"].line_end == 11
    handler = names["handler"]
    assert handler.line_start == 6 and handler.line_end == 7
    assert handler.args == []
    assert any(s.kind == "import" for s in main_file.symbols)

    js_file = next(f for f in inv.files if f.path == "app/utils.js")
    js_names = {s.name for s in js_file.symbols}
    assert {"helper", "answer"} <= js_names
    helper = next(s for s in js_file.symbols if s.name == "helper")
    assert helper.line_end is None  # 正则提取拿不到结束行：禁猜


def test_inventory_test_and_readme_flags(sample_project):
    inv = tca_inventory.build_inventory(sample_project, max_file_bytes=64 * 1024, max_files=100)
    test_file = next(f for f in inv.files if f.path == "tests/test_main.py")
    assert test_file.is_test is True
    readme = next(f for f in inv.files if f.path == "README.md")
    assert readme.is_readme is True
    assert readme.is_context_only is True
    assert "README.md" in inv.readme_contexts
    deps = inv.deps.get("requirements.txt")
    assert deps == ["fastapi", "uvicorn"]


def test_inventory_parse_error_fallback(tmp_path):
    bad = tmp_path / "bad.py"
    bad.write_text("def broken(:\n", encoding="utf-8")
    inv = tca_inventory.build_inventory(tmp_path, max_file_bytes=64 * 1024, max_files=100)
    inv_file = inv.files[0]
    assert inv_file.symbols, "语法错误文件应走正则兜底"
    assert inv_file.symbols[0].line_end is None
    assert inv.stats["python_parse_errors"] == 1


def test_inventory_truncates_on_file_cap(tmp_path):
    for i in range(20):
        (tmp_path / f"f{i}.py").write_text("x = 1\n", encoding="utf-8")
    inv = tca_inventory.build_inventory(tmp_path, max_file_bytes=64 * 1024, max_files=5)
    assert len(inv.files) == 5
    assert inv.stats["files_truncated"] == 5


def test_diff_inventories():
    def inv_with(paths):
        inv = tca_inventory.Inventory()
        for p in paths:
            inv.files.append(
                tca_inventory.InventoryFile(path=p, size=10, language="python",
                                           is_test=False, is_readme=False, is_context_only=False)
            )
        return inv

    old = inv_with(["a.py", "b.py"])
    new = inv_with(["b.py", "c.py"])
    diff = tca_inventory.diff_inventories(old, new)
    assert diff["added_files"] == ["c.py"]
    assert diff["removed_files"] == ["a.py"]


# —— §7.4 扫描服务（集成） ——


def _db_available() -> bool:
    """TCP 预检 + 指向 docker-compose.dev.yml 的 127.0.0.1:3307 测试库。

    conftest 把 MYSQL_PORT 强制为 1，这里像 test_mysql_integration.py
    一样把 settings/DatabaseManager 指向测试库，指纹变化后下一次
    get_session 走新引擎；不可达时秒级跳过。
    """
    import os
    import socket

    host = os.environ.get("TEST_MYSQL_HOST", "127.0.0.1")
    port = int(os.environ.get("TEST_MYSQL_PORT", "3307"))
    try:
        with socket.create_connection((host, port), timeout=2):
            pass
    except OSError:
        return False
    try:
        from app.core.config import settings
        from app.repositories.mysql_base import DatabaseManager

        monkeypatch = pytest.MonkeyPatch()
        monkeypatch.setattr(settings, "mysql_host", host)
        monkeypatch.setattr(settings, "mysql_port", port)
        monkeypatch.setattr(settings, "mysql_user", os.environ.get("TEST_MYSQL_USER", "jc_test"))
        monkeypatch.setattr(settings, "mysql_password", os.environ.get("TEST_MYSQL_PASSWORD", "jc_test_only"))
        monkeypatch.setattr(settings, "mysql_database", os.environ.get("TEST_MYSQL_DATABASE", "job_copilot_test"))
        saved = {
            name: getattr(DatabaseManager, name)
            for name in ("_engine", "_session_factory", "_config_fingerprint", "_tables_ready")
        }
        for name in saved:
            setattr(DatabaseManager, name, None)
        DatabaseManager._tables_ready = False
        DatabaseManager.ensure_tables()
        return True
    except Exception:  # noqa: BLE001 本机 MySQL 不可达时跳过
        return False


pytestmark_skip_db = pytest.mark.skipif(not _db_available(), reason="本机 MySQL 不可用")


@pytest.fixture()
def scan_project(tmp_path, monkeypatch):
    """构造一个小项目 ZIP（LLM 知识点提取关闭 → inventory_only 降级态）。"""
    project_dir = tmp_path / "proj"
    (project_dir / "src").mkdir(parents=True)
    (project_dir / "src" / "calc.py").write_text(
        "class Calculator:\n"
        "    def add(self, a, b):\n"
        "        return a + b\n",
        encoding="utf-8",
    )
    (project_dir / "src" / "calc.js").write_text(
        "export function multiply(a, b) { return a * b }\n",
        encoding="utf-8",
    )
    (project_dir / "requirements.txt").write_text("pytest\n", encoding="utf-8")

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for path in (project_dir).rglob("*"):
            if path.is_file():
                archive.write(path, path.relative_to(project_dir).as_posix())
    zip_bytes = buffer.getvalue()

    monkeypatch.setattr(settings, "tca_llm_kp_enabled", False)
    return zip_bytes


from app.core.config import settings  # noqa: E402


@pytestmark_skip_db
def test_run_scan_inventory_only(tmp_path, scan_project):
    from app.repositories import DatabaseManager, TcaProjectRepository
    from app.services import tca_scan_service

    session = DatabaseManager.get_session()
    # 每次运行用唯一项目 ID：固定 ID + commit 会让失败运行的残留数据阻塞下一次
    try:
        project = TcaProjectRepository.create(
            session,
            project_id=f"test-{uuid.uuid4().hex[:12]}",
            owner_key="admin",
            name="Test Project",
            slug=f"test-{uuid.uuid4().hex[:8]}",
            source_type="zip",
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        scan = tca_scan_service.run_project_scan(session, project, scan_project, "admin")
        session.commit()

        assert scan.status == tca_scan_service.SCAN_INVENTORY_ONLY
        detail = tca_scan_service.get_scan_detail(session, scan)
        assert detail["file_count"] == 3
        assert detail["evidence_count"] > 0
        assert detail["kp_count"] == 0  # LLM 关闭 → 无知识点
        assert "LLM 知识点提取已关闭" in detail["errors"][0]

        # 证据可查：符号 + 行号落库
        from app.repositories import TcaEvidenceRepository

        evidences = TcaEvidenceRepository.list_by_project(session, project.project_id, "admin")
        calc = next(e for e in evidences if e.file_path == "src/calc.py" and e.symbol == "Calculator")
        assert calc.symbol == "Calculator"
        assert calc.line_start == 1
        assert calc.fact_status == "VERIFIED"

        # 第二次扫描：diff 应报新增（同内容）
        scan2 = tca_scan_service.run_project_scan(session, project, scan_project, "admin")
        session.commit()
        detail2 = tca_scan_service.get_scan_detail(session, scan2)
        assert detail2["diff"]["added_file_count"] == 0
        assert detail2["diff"]["removed_file_count"] == 0
    finally:
        DatabaseManager.remove_session()


@pytestmark_skip_db
def test_scan_then_knowledge_review(tmp_path, scan_project):
    from app.repositories import DatabaseManager, TcaProjectRepository
    from app.services import tca_scan_service

    session = DatabaseManager.get_session()
    # 每次运行用唯一项目 ID：固定 ID + commit 会让失败运行的残留数据阻塞下一次
    try:
        project = TcaProjectRepository.create(
            session,
            project_id=f"test2-{uuid.uuid4().hex[:12]}",
            owner_key="admin",
            name="Test Project 2",
            slug=f"test2-{uuid.uuid4().hex[:8]}",
            source_type="zip",
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        tca_scan_service.run_project_scan(session, project, scan_project, "admin")
        session.commit()

        # 知识点审核：非法值被拒
        from app.repositories import TcaKnowledgePointRepository

        kp = TcaKnowledgePointRepository.create(
            session,
            knowledge_id=f"{project.project_id}.core-calc.basic",
            project_id=project.project_id,
            owner_key="admin",
            scan_id="scan_manual",
            domain="core",
            topic_slug="calc",
            title="基础计算",
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        session.commit()
        with pytest.raises(ValueError):
            tca_scan_service.update_knowledge_point(
                session, kp, {"review_status": "deleted"}
            )
        entity = tca_scan_service.update_knowledge_point(
            session, kp, {"review_status": "confirmed", "personal_level": "L1"}
        )
        session.commit()
        assert entity.review_status == "confirmed"
        assert entity.personal_level == "L1"
    finally:
        DatabaseManager.remove_session()


@pytestmark_skip_db
def test_tca_scan_api_routes():
    from app.api import tca as tca_api

    paths = {route.path for route in tca_api.router.routes}
    assert "/api/v1/tca/projects/{project_id}/scans" in paths
    assert "/api/v1/tca/scans/{scan_id}" in paths
    assert "/api/v1/tca/projects/{project_id}/knowledge" in paths
    assert "/api/v1/tca/knowledge/{knowledge_id}" in paths
    assert "/api/v1/tca/evidence/{evidence_id}" in paths
