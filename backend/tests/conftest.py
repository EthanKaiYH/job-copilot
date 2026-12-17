"""pytest 公共夹具。"""

from __future__ import annotations

import os
import sys
from pathlib import Path

# 保证从任意目录运行 pytest 时都能导入 backend/app 包
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

# 远端库护栏第一道（ISSUE-15）：进程环境变量优先级高于 .env 文件，直接赋值强制覆盖
# （不能用 setdefault——开发者 shell 里可能已经导出了远端值）。必须放在任何 app.*
# 导入之前，否则 settings 在 import 阶段就会读到远端地址。
if os.environ.get("ALLOW_REMOTE_DB_TESTS") != "1":
    os.environ["MYSQL_HOST"] = "127.0.0.1"
    os.environ["MYSQL_PORT"] = "1"
    os.environ["DASHSCOPE_API_KEY"] = "sk-test-disabled"
    os.environ["DEEPSEEK_API_KEY"] = ""

import pytest

from _db_guard import assert_local_db
from app.core.config import settings
from app.utils import ResourceUtils


def pytest_sessionstart(session):
    """第二道护栏：settings 组装完成后确认数据库指向本机，非回环直接退出。"""
    try:
        assert_local_db(
            settings.mysql_host,
            allow_remote=os.environ.get("ALLOW_REMOTE_DB_TESTS") == "1",
        )
    except RuntimeError as exc:
        pytest.exit(str(exc), returncode=3)


@pytest.fixture(scope="session", autouse=True)
def _isolated_resources(tmp_path_factory):
    """把资源目录指到临时目录，避免单测读写真实 resources/。"""
    ResourceUtils.init(str(tmp_path_factory.mktemp("resources")))
    yield


@pytest.fixture(autouse=True)
def _no_llm_usage_log(monkeypatch):
    """默认关掉 LLM 计量落库：没有 DB 打桩的测试（perf_trace 系）否则会把
    llm_usage 行写进本机真实 MySQL——既污染开发库，每次落库还要等连接。
    需要真跑计量的用例（test_llm_usage_quota）自己用 monkeypatch 打开。"""
    monkeypatch.setattr(settings, "llm_usage_log", False)


@pytest.fixture(autouse=True)
def _no_rate_limit(monkeypatch):
    """默认关掉限流：app.main 是全套件共享的单例，计数跨测试累计，
    第 11 次 chat 就会把无关用例打成 429。限流自身的测试（test_rate_limit）
    自建独立 app，并在自己的夹具里显式打开。"""
    monkeypatch.setattr(settings, "rate_limit_enabled", False)


@pytest.fixture(autouse=True)
def _no_quota(monkeypatch):
    """默认关掉配额：任何走 chat 端点的用例都会去查 llm_usage 表判配额，而那张表
    是线上全站 token 熔断的数据源，单测不该依赖它——2026-11-11 的离线评测曾把线上
    预算烧穿，导致线上 chat 对所有访客返回 429。配额自身的用例
    （test_llm_usage_quota 的 quota_on 夹具）会显式打开，不受影响。"""
    monkeypatch.setattr(settings, "quota_enabled", False)
