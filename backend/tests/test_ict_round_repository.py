"""ICT 轮次持久化：乐观锁版本、活跃占用唯一键与归属哈希。"""

from __future__ import annotations

from datetime import datetime

import pytest
from sqlalchemy.exc import IntegrityError

from _ict_fixtures import ict_env  # noqa: F401 - pytest fixture


def _new_round_kwargs(round_id: str, conversation_id: str, owner_key: str = "v_owner", active_key="__default__"):
    now = datetime.now()
    return dict(
        round_id=round_id,
        conversation_id=conversation_id,
        owner_key=owner_key,
        owner_hash="hash_" + owner_key,
        skill_name="interview-code-tracing",
        mode="simulation",
        state="answering",
        parent_round_id="",
        directions="[]",
        requested_question_count=5,
        actual_question_count=5,
        question_set_json="{}",
        answers_json="{}",
        answered_count=0,
        correct_count=0,
        incorrect_count=0,
        skipped_count=0,
        hinted_count=0,
        review_json="",
        archive_json="",
        data_root="/tmp/never-used",
        score_sha256="",
        active_key=conversation_id if active_key == "__default__" else active_key,
        version=1,
        created_at=now,
        updated_at=now,
        completed_at=None,
    )


def test_active_key_unique_allows_only_one_active_round_per_conversation(ict_env):  # noqa: F811
    from app.repositories import DatabaseManager, IctRoundRepository

    repo = IctRoundRepository()
    session = DatabaseManager.get_session()
    try:
        with session.begin():
            repo.create(session, **_new_round_kwargs("20261222-000001-aaaaaaaa", "conv_1"))
        with pytest.raises(IntegrityError):
            with session.begin():
                repo.create(session, **_new_round_kwargs("20261222-000002-bbbbbbbb", "conv_1"))
    finally:
        session.rollback()
        session.close()

    # 另一个会话不受影响
    session = DatabaseManager.get_session()
    try:
        with session.begin():
            repo.create(session, **_new_round_kwargs("20261222-000003-cccccccc", "conv_2"))
    finally:
        session.close()

    # 第一轮完成后 active_key 置 NULL：同会话可再开新轮次，历史行互不冲突
    session = DatabaseManager.get_session()
    try:
        with session.begin():
            first = repo.get_by_round_id(session, "20261222-000001-aaaaaaaa")
            first.state = "completed"
            first.active_key = None
            repo.save(session, first)
        with session.begin():
            repo.create(session, **_new_round_kwargs("20261222-000004-dddddddd", "conv_1"))
    finally:
        session.close()


def test_save_bumps_version_and_updated_at(ict_env):  # noqa: F811
    from app.repositories import DatabaseManager, IctRoundRepository

    repo = IctRoundRepository()
    session = DatabaseManager.get_session()
    try:
        with session.begin():
            entity = repo.create(session, **_new_round_kwargs("20261222-000010-eeeeeeee", "conv_v"))
            assert entity.version == 1
            first_updated = entity.updated_at
            repo.save(session, entity)
            assert entity.version == 2
            assert entity.updated_at >= first_updated
        with session.begin():
            entity = repo.get_by_round_id(session, "20261222-000010-eeeeeeee", for_update=True)
            repo.save(session, entity)
        loaded = repo.get_by_round_id(session, "20261222-000010-eeeeeeee")
        assert loaded.version == 3
    finally:
        session.close()


def test_repository_queries_active_and_lists_by_conversation(ict_env):  # noqa: F811
    from app.repositories import DatabaseManager, IctRoundRepository

    repo = IctRoundRepository()
    session = DatabaseManager.get_session()
    try:
        with session.begin():
            r1 = repo.create(session, **_new_round_kwargs("20261222-000020-11111111", "conv_q"))
            r1.state = "completed"
            r1.active_key = None
            repo.save(session, r1)
            repo.create(session, **_new_round_kwargs("20261222-000021-22222222", "conv_q"))
        active = repo.get_active_by_conversation(session, "conv_q")
        assert active is not None and active.round_id == "20261222-000021-22222222"
        rows = repo.list_by_conversation(session, "conv_q")
        assert [row.round_id for row in rows] == [
            "20261222-000020-11111111",
            "20261222-000021-22222222",
        ]
        assert repo.get_active_by_conversation(session, "conv_none") is None
    finally:
        session.close()


def test_owner_hash_never_uses_raw_owner_as_directory_name():
    from app.core.ownership import ADMIN_OWNER
    from app.services.ict_training_service import owner_hash_for

    visitor = "v_abc123"
    user = "u_42"
    assert owner_hash_for(visitor) == owner_hash_for(visitor)
    assert owner_hash_for(visitor) != owner_hash_for(user)
    for raw in (visitor, user, "demo"):
        hashed = owner_hash_for(raw)
        assert len(hashed) == 32
        assert raw not in hashed
        assert hashed != raw
    # 管理员哨兵 "*" 必须按落库归属 "admin" 归一后再哈希
    assert owner_hash_for(ADMIN_OWNER) == owner_hash_for("admin")