"""ICT 测试共用的隔离环境：临时 SQLite 库 + 临时数据根 + 仓库内真实 vendor 资源。

不是测试模块（文件名不以 test_ 开头），由 test_ict_*.py 显式导入。
"""

from __future__ import annotations

import hashlib
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import scoped_session, sessionmaker

BACKEND_ROOT = Path(__file__).resolve().parents[1]
RESOURCES_ROOT = BACKEND_ROOT / "resources"
BANK_PATH = RESOURCES_ROOT / "skills" / "interview-code-tracing" / "references" / "question-bank.md"


@pytest.fixture
def ict_env(tmp_path):
    """每个用例独立的 SQLite 文件库、临时 ict_data_root，并指向真实 resources。"""
    from app.core.config import settings
    from app.repositories.mysql_base import Base, DatabaseManager
    from app.utils import ResourceUtils

    db_path = tmp_path / "ict_test.db"
    engine = create_engine(
        f"sqlite:///{db_path.as_posix()}",
        future=True,
        connect_args={"check_same_thread": False, "timeout": 30},
    )
    Base.metadata.create_all(bind=engine)
    factory = scoped_session(
        sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    )
    original_get = DatabaseManager.__dict__["get_session"]
    original_remove = DatabaseManager.__dict__["remove_session"]
    original_ensure = DatabaseManager.__dict__["ensure_tables"]
    DatabaseManager.get_session = classmethod(lambda cls: factory())
    DatabaseManager.remove_session = classmethod(lambda cls: factory.remove())
    DatabaseManager.ensure_tables = classmethod(lambda cls: None)

    old_resources = ResourceUtils._RESOURCE_PATH
    old_data_root = settings.ict_data_root
    ResourceUtils.init(str(RESOURCES_ROOT))
    data_root = tmp_path / "data"
    settings.ict_data_root = str(data_root)
    try:
        yield SimpleNamespace(
            engine=engine,
            factory=factory,
            data_root=data_root,
            tmp_path=tmp_path,
            db_path=db_path,
        )
    finally:
        DatabaseManager.get_session = original_get
        DatabaseManager.remove_session = original_remove
        DatabaseManager.ensure_tables = original_ensure
        ResourceUtils._RESOURCE_PATH = old_resources
        settings.ict_data_root = old_data_root
        factory.remove()
        engine.dispose()


def make_conversation(conversation_id: str, owner_key: str, *, title: str = "ICT 测试会话") -> str:
    from app.repositories import ConversationRepository, DatabaseManager

    session = DatabaseManager.get_session()
    now = datetime.now()
    try:
        ConversationRepository().create(
            session,
            conversation_id=conversation_id,
            title=title,
            mode="agent",
            owner_key=owner_key,
            created_at=now,
            updated_at=now,
        )
        session.commit()
    finally:
        session.close()
    return conversation_id


def load_round(round_id: str):
    from app.repositories import DatabaseManager, IctRoundRepository

    session = DatabaseManager.get_session()
    try:
        return IctRoundRepository().get_by_round_id(session, round_id)
    finally:
        session.close()


def update_round_row(round_id: str, **fields) -> None:
    from app.repositories import DatabaseManager, IctRoundRepository

    session = DatabaseManager.get_session()
    try:
        with session.begin():
            entity = IctRoundRepository().get_by_round_id(session, round_id)
            for key, value in fields.items():
                setattr(entity, key, value)
    finally:
        session.close()


def owner_root_for(ict_env, owner_key: str) -> Path:
    from app.services.ict_training_service import owner_hash_for
    from app.core.ownership import storage_owner_key

    return ict_env.data_root / owner_hash_for(storage_owner_key(owner_key))


def sha256_file(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def answer_of(question_id: str) -> str:
    from app.services.ict_question_bank import load_question_bank

    question = load_question_bank().get(question_id)
    assert question is not None
    return question.answer


def wrong_choice_for(question: dict) -> str:
    correct = answer_of(question["question_id"])
    return next(key for key in ("A", "B", "C", "D") if key != correct)


def option_text(question: dict, key: str) -> str:
    for option in question["options"]:
        if option["key"] == key:
            return option["text"]
    raise AssertionError(f"option {key} not found")