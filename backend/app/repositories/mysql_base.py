from __future__ import annotations

import logging
from dataclasses import dataclass

from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import Session, declarative_base, scoped_session, sessionmaker

from app.core.config import settings

logger = logging.getLogger(__name__)


Base = declarative_base()

# 项目没有迁移框架：create_all 只建新表，不会给已有表加列。
# 这里登记"后加的列"，启动时幂等补齐，避免忘了跑手工 SQL 就在查询时 1054 报错。
_COLUMN_PATCHES = {
    "conversations": {
        "pinned_at": "ALTER TABLE conversations ADD COLUMN pinned_at DATETIME NULL",
        # 索引必须与列写在同一条 ALTER 里：模型上的 index=True 只对 create_all
        # 新建的表生效，已有表不会因为改了模型就长出索引。
        "owner_key": (
            "ALTER TABLE conversations "
            "ADD COLUMN owner_key VARCHAR(64) NOT NULL DEFAULT '', "
            "ADD INDEX idx_conversations_owner (owner_key)"
        ),
    },
    # 管理员编辑/软删的变更追踪（ISSUE-03b）。新列都带默认值，对旧行安全：
    # 已有条目从 version=1 起算，updated_at/updated_by 为空表示从未被编辑过。
    "knowledge_entries": {
        "version": "ALTER TABLE knowledge_entries ADD COLUMN version INT NOT NULL DEFAULT 1",
        "updated_at": "ALTER TABLE knowledge_entries ADD COLUMN updated_at DATETIME NULL",
        "updated_by": "ALTER TABLE knowledge_entries ADD COLUMN updated_by VARCHAR(64) NOT NULL DEFAULT ''",
    },
}

# 后补的索引：列早已存在（只给模型加 index=True 长不出来），单独 ALTER 补。
# 与 _COLUMN_PATCHES 分开登记是因为幂等判据不同：一个看列名，一个看索引名。
# 这两条是全站最高频查询（每轮 chat 的历史加载、每次会话详情都走
# list_by_conversation_id），MySQL 8 的 ADD INDEX 走 INPLACE 不锁表，
# 消息表涨到十万行级也秒级完成。演进方向（Alembic 取代这两张补丁表）
# 见 docs/2026-10-31-企业级演进路线.md。
_INDEX_PATCHES = {
    "conversation_messages": {
        "idx_messages_conversation": (
            "ALTER TABLE conversation_messages "
            "ADD INDEX idx_messages_conversation (conversation_id)"
        ),
    },
    "conversation_documents": {
        "idx_documents_conversation": (
            "ALTER TABLE conversation_documents "
            "ADD INDEX idx_documents_conversation (conversation_id)"
        ),
    },
}


@dataclass
class DatabaseManager:
    _engine = None
    _session_factory = None
    _config_fingerprint = None
    _tables_ready = False

    @classmethod
    def _build_config_fingerprint(cls, config: dict) -> tuple:
        return (
            config.get("MYSQL_HOST"),
            config.get("MYSQL_PORT"),
            config.get("MYSQL_USER"),
            config.get("MYSQL_PASSWORD"),
            config.get("MYSQL_DATABASE"),
            config.get("MYSQL_CHARSET"),
            config.get("MYSQL_POOL_SIZE"),
            config.get("MYSQL_POOL_RECYCLE"),
        )

    @classmethod
    def _build_url(cls, config: dict) -> str:
        return (
            f"mysql+pymysql://{config['MYSQL_USER']}:{config['MYSQL_PASSWORD']}"
            f"@{config['MYSQL_HOST']}:{config['MYSQL_PORT']}/{config['MYSQL_DATABASE']}"
            f"?charset={config.get('MYSQL_CHARSET', 'utf8mb4')}"
        )

    @classmethod
    def _settings_as_config(cls) -> dict:
        return {
            "MYSQL_HOST": settings.mysql_host,
            "MYSQL_PORT": settings.mysql_port,
            "MYSQL_USER": settings.mysql_user,
            "MYSQL_PASSWORD": settings.mysql_password,
            "MYSQL_DATABASE": settings.mysql_database,
            "MYSQL_CHARSET": settings.mysql_charset,
            "MYSQL_POOL_SIZE": settings.mysql_pool_size,
            "MYSQL_POOL_RECYCLE": settings.mysql_pool_recycle,
        }

    @classmethod
    def _ensure_engine(cls):
        config = cls._settings_as_config()
        fingerprint = cls._build_config_fingerprint(config)
        if cls._engine is not None and cls._config_fingerprint == fingerprint:
            return

        engine = create_engine(
            cls._build_url(config),
            pool_pre_ping=True,
            pool_recycle=config.get("MYSQL_POOL_RECYCLE", 3600),
            pool_size=config.get("MYSQL_POOL_SIZE", 5),
            future=True,
        )
        cls._engine = engine
        cls._session_factory = scoped_session(
            sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
        )
        cls._config_fingerprint = fingerprint
        cls._tables_ready = False

    @classmethod
    def ensure_tables(cls):
        cls._ensure_engine()
        if cls._tables_ready:
            return
        Base.metadata.create_all(bind=cls._engine)
        cls._ensure_columns()
        cls._tables_ready = True

    @classmethod
    def _ensure_columns(cls):
        """幂等补列 + 补索引：缺哪个补哪个，已存在则跳过。

        失败只告警不抛——DBA 账号没有 ALTER 权限时仍要能启动，
        留一条明确的错误日志比直接崩更好排查。
        """
        inspector = inspect(cls._engine)
        for table, patches in _COLUMN_PATCHES.items():
            try:
                existing = {column["name"] for column in inspector.get_columns(table)}
            except Exception:  # 表还不存在/无权限查看，交给 create_all 的既有行为
                continue
            for column, ddl in patches.items():
                if column in existing:
                    continue
                try:
                    with cls._engine.begin() as connection:
                        connection.execute(text(ddl))
                    logger.warning("已自动补列 %s.%s", table, column)
                except Exception as exc:  # noqa: BLE001
                    logger.error("自动补列失败 %s.%s：%s（请手工执行：%s）", table, column, exc, ddl)
        for table, patches in _INDEX_PATCHES.items():
            try:
                existing = {index["name"] for index in inspector.get_indexes(table)}
            except Exception:
                continue
            for index_name, ddl in patches.items():
                if index_name in existing:
                    continue
                try:
                    with cls._engine.begin() as connection:
                        connection.execute(text(ddl))
                    logger.warning("已自动补索引 %s.%s", table, index_name)
                except Exception as exc:  # noqa: BLE001
                    logger.error("自动补索引失败 %s.%s：%s（请手工执行：%s）", table, index_name, exc, ddl)
        inspector.clear_cache()

    @classmethod
    def get_session(cls):
        cls.ensure_tables()
        return cls._session_factory()

    @classmethod
    def get_owned_session(cls):
        """创建由调用方独占并负责关闭的非 scoped Session。

        终态收尾可能在生成器 finalization 的任意线程执行，不能把该线程的
        scoped Session 当成自己的事务。这里只从模板 Session 解析同一个 engine，
        不在模板上执行 SQL；新 Session 首次执行 SQL 时从池中取得自己的连接。
        若解析 engine 时新建了 scoped Session，则仅移除这个由本方法创建的实例；
        已经存在于当前线程的 Session（包括其活跃事务）一律原样保留。
        """
        cls.ensure_tables()
        factory = cls._session_factory
        had_registered_session = bool(factory is not None and factory.registry.has())
        template = cls.get_session()
        created_scoped = bool(
            factory is not None
            and not had_registered_session
            and factory.registry.has()
            and factory() is template
        )
        try:
            bind = template.get_bind()
            # 复用 Session 类型，避免每次查询/收尾都建立新工厂和动态子类。
            return Session(bind=bind, autoflush=False, expire_on_commit=False)
        finally:
            if created_scoped:
                cls.remove_session()

    @classmethod
    def session_in_transaction(cls) -> bool:
        """只读取本线程已有 Session，不为了 ownership 判断创建 Session 或连接。"""
        factory = cls._session_factory
        if factory is None or not factory.registry.has():
            return False
        return factory().in_transaction()

    @classmethod
    def remove_session(cls):
        """释放本线程 Session；连接失效时也要清 registry，避免污染后续请求。"""
        factory = cls._session_factory
        if factory is None:
            return
        session = factory() if factory.registry.has() else None
        try:
            factory.remove()
        except Exception as exc:  # noqa: BLE001 清理路径不能掩盖原始业务结果
            logger.warning("Session 关闭失败，改为失效并清理（%s）", type(exc).__name__)
            try:
                if session is not None:
                    session.invalidate()
            except Exception as invalidate_exc:  # noqa: BLE001
                logger.warning("Session 失效处理失败（%s）", type(invalidate_exc).__name__)
            finally:
                factory.registry.clear()