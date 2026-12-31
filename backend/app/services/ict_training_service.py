"""业务代码推演（ICT）训练服务：开局、首答、提示、交卷判题、错题复练与归档。

职责边界（与上游 `interview-code-tracing` 技能分工）：
- 题库、判题卡、首答与状态全部由服务端掌握，公开响应只返回当前阶段允许的
  内容（发题时只有题面/代码/选项；复盘后才公开正解与解释）。
- 判题是确定性的：选择题对比选项字母；自写结论按归一化文本比对正确选项。
  "开放步骤/业务含义"的辅助评价只能写入 `open_feedback`，绝不能改判分。
- 训练归档严格走上游契约：写临时 JSON → 以固定数组参数调用
  `skills/interview-code-tracing/scripts/archive_round.py --root <owner_root>` →
  校验产物 → 成功后才记 `completed`。失败保持 `reviewing` 并暴露原因，可重试。
- 同一会话同一时间只允许一个活跃轮次（`active_key` 唯一 + 会话行锁），
  同一轮次的写操作使用 round 行锁与本进程互斥锁串行化。
"""

from __future__ import annotations

import contextlib
import csv
import hashlib
import io
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any, Callable
from uuid import uuid4

from sqlalchemy.exc import IntegrityError

from app.core.config import settings
from app.core.ownership import (
    ADMIN_OWNER,
    ADMIN_OWNER_KEY,
    DEMO_OWNER,
    LEGACY_OWNER,
    can_access,
    is_readonly,
    storage_owner_key,
)
from app.repositories import DatabaseManager
from app.repositories.conversation_repository import ConversationRepository
from app.repositories.ict_round_repository import (
    ACTIVE_ROUND_STATES,
    IctRound,
    IctRoundRepository,
    ROUND_MODE_RETRY,
    ROUND_MODE_SIMULATION,
    ROUND_MODE_SINGLE,
    ROUND_STATE_ANSWERING,
    ROUND_STATE_COMPLETED,
    ROUND_STATE_REVIEWING,
)
from app.repositories.rcc_round_repository import RccRoundRepository
from app.services.ict_question_bank import (
    DEFAULT_DIFFICULTY,
    ICT_ARCHIVE_SCRIPT_RELATIVE_PATH,
    ICT_SKILL_NAME,
    IctQuestion,
    IctQuestionBank,
    QuestionBankError,
    interpret_answer,
    load_question_bank,
    normalize_question_id,
    normalize_text_for_compare,
)
from app.utils import ResourceUtils

logger = logging.getLogger(__name__)

# <backend>/data/ict
DEFAULT_ICT_DATA_ROOT = Path(__file__).resolve().parents[2] / "data" / "ict"
LOCAL_TIME = timezone(timedelta(hours=8))
ROUND_ID_PATTERN = re.compile(r"^[0-9]{8}-[0-9]{6}-[0-9a-f]{8}$")

NOT_FOUND_MESSAGE = "训练轮次不存在"
ARTIFACT_NOT_FOUND_MESSAGE = "训练产物不存在"
READONLY_MESSAGE = "演示会话只读，请新建对话后使用"
ACTIVE_CONFLICT_MESSAGE = "当前会话已有进行中的 ICT 训练轮次，请先完成当前轮次或新建会话后再开始新的训练"
ARTIFACT_NAMES = ("score.md", "index.csv")
ARTIFACT_URL_PREFIX = "/api/v1/training/ict/rounds"

ANSWER_INSTRUCTIONS = (
    "作答要求：每题给出唯一选项（A/B/C/D）和关键理由；可按题号一次或分批提交，"
    "例如「第 1 题：C，因为…」；没把握可以明确要求提示；都答完（或要跳过剩余题）后说「交卷」。"
)
SINGLE_INSTRUCTIONS = "作答要求：给出唯一选项（A/B/C/D）和关键理由；提交后立即判题并讲解。"
RETRY_INSTRUCTIONS = "作答要求：这是错题复练，给出唯一选项（A/B/C/D）和关键理由；提交后立即判题并讲解。"

MODE_LABELS = {ROUND_MODE_SIMULATION: "二面模拟", ROUND_MODE_SINGLE: "单题练习", ROUND_MODE_RETRY: "错题复练"}

# 进程内互斥：SQLite 单测里 SELECT ... FOR UPDATE 不生效，用它兜底串行化；
# MySQL 跨进程由会话行锁 / round 行锁 + active_key 唯一索引兜底。
_LOCKS_GUARD = threading.Lock()
_ROUND_LOCKS: dict[str, list[Any]] = {}
_CONVERSATION_LOCKS: dict[str, list[Any]] = {}


@contextmanager
def _named_lock(store: dict[str, list[Any]], key: str):
    with _LOCKS_GUARD:
        entry = store.get(key)
        if entry is None:
            entry = [threading.Lock(), 0]
            store[key] = entry
        entry[1] += 1
        lock = entry[0]
    acquired = False
    try:
        lock.acquire()
        acquired = True
        yield
    finally:
        if acquired:
            lock.release()
        with _LOCKS_GUARD:
            entry[1] -= 1
            if entry[1] == 0 and store.get(key) is entry:
                store.pop(key, None)


@contextmanager
def _ict_archive_lock(owner_root: Path):
    """与上游 archive_round.py 保持一致的 owner 级跨进程文件锁。"""
    with (owner_root / ".code-tracing.lock").open("a+b") as lock:
        lock.seek(0)
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                lock.seek(0)
                with contextlib.suppress(OSError):
                    msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                yield
            finally:
                with contextlib.suppress(OSError):
                    fcntl.flock(lock, fcntl.LOCK_UN)


class IctError(ValueError):
    """ICT 训练业务错误（可直接展示给用户）。"""


class IctNotFound(IctError):
    """轮次/会话/产物不存在或越权（同一句文案，避免存在性探测）。"""


class IctConflict(IctError):
    """会话已有活跃轮次或状态机不允许的操作。"""


class IctArchiveError(IctError):
    """归档脚本执行失败（越界、超时、非零退出或产物缺失）。"""


@dataclass(frozen=True)
class _ArchiveSnapshot:
    """事务外归档子进程所需的不可变字段快照（不携带 ORM 实例或 DB 连接）。"""

    round_id: str
    owner_hash: str
    data_root: str
    review_json: str


def resolve_ict_data_root() -> Path:
    raw = (getattr(settings, "ict_data_root", "") or "").strip()
    return (Path(raw) if raw else DEFAULT_ICT_DATA_ROOT).expanduser().resolve()


def owner_hash_for(owner_key: str) -> str:
    """把归属 key 转成数据目录名：不直接使用原始 owner / 访客 ID / 用户 ID。"""
    key = storage_owner_key(owner_key) if owner_key == ADMIN_OWNER else (owner_key or "")
    return hashlib.sha256(f"ict-owner-v1:{key}".encode("utf-8")).hexdigest()[:32]


def _loads(text: str, default: Any = None) -> Any:
    if not text:
        return default
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return default


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


def _now_iso(now: datetime | None = None) -> str:
    return (now or datetime.now()).isoformat(timespec="seconds")


def _public_option_text(question_snap: dict, key: str) -> str:
    for option in question_snap["public"].get("options", []):
        if option.get("key") == key:
            return option.get("text", "")
    return ""


def _empty_record(question_id: str) -> dict[str, Any]:
    return {
        "question_id": question_id,
        "status": "pending",
        "hinted": False,
        "revealed": False,
        "hint_text": "",
        "first_answer": None,
        "followups": [],
        "judged_at": "",
        "open_feedback": "",
    }


@dataclass
class IctTrainingService:
    """ICT 训练服务（无全局可变状态；每次调用自建 DB 会话与事务）。"""

    question_bank_path: str | None = None
    python_executable: str = ""
    archive_timeout_seconds: int = 30

    def __post_init__(self) -> None:
        self.database_manager = DatabaseManager()
        self.round_repository = IctRoundRepository()
        self.conversation_repository = ConversationRepository()

    # ------------------------------------------------------------------
    # 基础工具
    # ------------------------------------------------------------------

    @staticmethod
    def _round_owned_for_write(entity: "IctRound | None", owner_key: str) -> bool:
        """写 / 恢复 / 派生操作要求轮次落库归属与当前身份的落库归属完全一致。

        只读查询（status / get_public_round / get_artifact）仍允许管理员 `*` 查看
        任意轮次；管理员写操作只能作用于自己落库为 `admin` 的轮次，不能劫持访客轮次。
        """
        return entity is not None and entity.owner_key == storage_owner_key(owner_key)

    def _load_bank(self) -> IctQuestionBank:
        return load_question_bank(self.question_bank_path)

    def _new_round_id(self) -> str:
        return datetime.now(LOCAL_TIME).strftime("%Y%m%d-%H%M%S-") + uuid4().hex[:8]

    def _owner_hash(self, owner_key: str) -> str:
        storage_key = storage_owner_key(owner_key)
        return owner_hash_for(storage_key)

    def _data_root_for(self, owner_key: str) -> Path:
        return (resolve_ict_data_root() / self._owner_hash(owner_key)).resolve()

    def _check_conversation(self, session, conversation_id: str, owner_key: str, *, writable: bool):
        conversation = self.conversation_repository.get_by_conversation_id_for_update(session, conversation_id)
        if conversation is None or not can_access(conversation.owner_key, owner_key):
            raise IctNotFound("会话不存在")
        if writable:
            if owner_key == ADMIN_OWNER and conversation.owner_key not in (
                ADMIN_OWNER_KEY,
                DEMO_OWNER,
                LEGACY_OWNER,
            ):
                raise IctNotFound("会话不存在")
            if is_readonly(conversation.owner_key, owner_key):
                raise PermissionError(READONLY_MESSAGE)
        return conversation

    def _check_round_writable(self, session, entity: IctRound, owner_key: str, conversation_id: str | None = None) -> None:
        if not self._round_owned_for_write(entity, owner_key):
            raise IctNotFound(NOT_FOUND_MESSAGE)
        conversation = self.conversation_repository.get_by_conversation_id(session, entity.conversation_id)
        if conversation is None or not can_access(conversation.owner_key, owner_key):
            raise IctNotFound(NOT_FOUND_MESSAGE)
        if is_readonly(conversation.owner_key, owner_key):
            raise PermissionError(READONLY_MESSAGE)
        if conversation_id is not None and entity.conversation_id != conversation_id:
            raise IctConflict("该训练轮次不属于当前会话，请使用 resume 恢复后再继续")

    # ------------------------------------------------------------------
    # 选题
    # ------------------------------------------------------------------

    @staticmethod
    def _pick_least_used(questions: list[IctQuestion], q_counts: Counter) -> IctQuestion:
        return sorted(
            questions,
            key=lambda q: (q_counts.get(q.question_id, 0), int(q.question_id[1:])),
        )[0]

    @staticmethod
    def _canonical_directions(bank: IctQuestionBank, raw_directions: list[str] | str | None) -> list[str]:
        if raw_directions is None:
            return []
        if isinstance(raw_directions, str):
            raw_directions = [raw_directions]
        names = bank.direction_names()
        canonical: list[str] = []
        for item in raw_directions:
            text = (item or "").strip()
            if not text:
                continue
            if text in names:
                name = text
            else:
                matches = [candidate for candidate in names if text in candidate or candidate in text]
                if len(matches) != 1:
                    raise IctError(f"未知的练习方向「{text}」；可选方向：{'、'.join(names)}")
                name = matches[0]
            if name not in canonical:
                canonical.append(name)
        return canonical

    @staticmethod
    def _normalize_language(language: str) -> str:
        value = (language or "").strip().lower()
        if not value:
            return ""
        if value in {"python", "py"}:
            return "python"
        if value in {"sql", "sqlite", "sqlite sql", "sqlite3"}:
            return "sql"
        raise IctError("language 仅支持 python 或 sql")

    def _practice_counts(self, session, conversation_id: str) -> tuple[Counter, Counter]:
        """本轮对话里各题 / 各方向已经出现过的次数（连续练习优先换方向换题）。"""
        q_counts: Counter = Counter()
        d_counts: Counter = Counter()
        for entity in self.round_repository.list_by_conversation(session, conversation_id):
            question_set = _loads(entity.question_set_json, {}) or {}
            for snap in question_set.get("questions", []):
                qid = snap.get("question_id", "")
                direction = snap.get("public", {}).get("direction", "")
                if qid:
                    q_counts[qid] += 1
                if direction:
                    d_counts[direction] += 1
        return q_counts, d_counts

    def _select_default_questions(
        self,
        bank: IctQuestionBank,
        count: int,
        q_counts: Counter,
        d_counts: Counter,
        language: str,
    ) -> list[IctQuestion]:
        names = bank.direction_names()
        eligible_dirs: list[str] = []
        for direction in names:
            questions = [q for q in bank.by_direction(direction) if not language or q.language == language]
            if questions:
                eligible_dirs.append(direction)
        if not eligible_dirs:
            raise IctError("题库中没有符合语言约束的题目")

        eligible_dirs.sort(key=lambda d: (d_counts.get(d, 0), names.index(d)))
        picked: list[IctQuestion] = []
        picked_dirs: list[str] = []
        used_ids: set[str] = set()

        for direction in eligible_dirs:
            if len(picked) >= count:
                break
            candidates = [
                q
                for q in bank.by_direction(direction)
                if (not language or q.language == language) and q.question_id not in used_ids
            ]
            if not candidates:
                continue
            question = self._pick_least_used(candidates, q_counts)
            picked.append(question)
            picked_dirs.append(direction)
            used_ids.add(question.question_id)

        # 默认模式（未限定方向/语言）在题数 >= 2 时同时覆盖 Python 与 SQLite SQL。
        if not language and count >= 2 and len(picked) >= 2:
            for missing in ("python", "sql"):
                if missing in {q.language for q in picked}:
                    continue
                replaced = False
                # 先尝试把已选方向换成该语言的另一道题
                for index, direction in enumerate(picked_dirs):
                    alternatives = [
                        q
                        for q in bank.by_direction(direction)
                        if q.language == missing and q.question_id not in used_ids
                    ]
                    if alternatives:
                        alternative = self._pick_least_used(alternatives, q_counts)
                        used_ids.discard(picked[index].question_id)
                        used_ids.add(alternative.question_id)
                        picked[index] = alternative
                        replaced = True
                        break
                if replaced:
                    continue
                # 再尝试把一个已选方向整体换成含该语言题目、未入选的次少练习方向
                other_lang = "python" if missing == "sql" else "sql"
                for index in range(len(picked) - 1, -1, -1):
                    # 当前只覆盖了另一种语言且被换的正是它唯一一道题：换掉就两头空了
                    if picked[index].language == other_lang and sum(
                        1 for q in picked if q.language == other_lang
                    ) == 1:
                        continue
                    candidate_dirs = [
                        d
                        for d in eligible_dirs
                        if d not in picked_dirs
                        and any(q.language == missing for q in bank.by_direction(d))
                    ]
                    if not candidate_dirs:
                        continue
                    new_dir = candidate_dirs[0]
                    alternatives = [
                        q
                        for q in bank.by_direction(new_dir)
                        if q.language == missing and q.question_id not in used_ids
                    ]
                    if not alternatives:
                        continue
                    alternative = self._pick_least_used(alternatives, q_counts)
                    used_ids.discard(picked[index].question_id)
                    used_ids.add(alternative.question_id)
                    picked[index] = alternative
                    picked_dirs[index] = new_dir
                    replaced = True
                    break

        # 题数超过方向数时，从剩余题里补足
        if len(picked) < count:
            remaining = [
                q
                for q in bank.questions
                if (not language or q.language == language) and q.question_id not in used_ids
            ]
            remaining.sort(
                key=lambda q: (
                    d_counts.get(q.direction, 0),
                    q_counts.get(q.question_id, 0),
                    int(q.question_id[1:]),
                )
            )
            for question in remaining:
                if len(picked) >= count:
                    break
                picked.append(question)
                used_ids.add(question.question_id)

        picked = picked[:count]
        dir_index = {name: idx for idx, name in enumerate(names)}
        picked.sort(key=lambda q: (dir_index.get(q.direction, 0), int(q.question_id[1:])))
        return picked

    def _select_questions_for_directions(
        self,
        bank: IctQuestionBank,
        canonical_dirs: list[str],
        count: int,
        language: str,
        q_counts: Counter,
        d_counts: Counter,
        notes: list[str],
    ) -> list[IctQuestion]:
        ordered_dirs = sorted(
            canonical_dirs, key=lambda d: (d_counts.get(d, 0), canonical_dirs.index(d))
        )
        picked: list[IctQuestion] = []
        used_ids: set[str] = set()
        progressed = True
        while len(picked) < count and progressed:
            progressed = False
            for direction in ordered_dirs:
                if len(picked) >= count:
                    break
                candidates = [
                    q
                    for q in bank.by_direction(direction)
                    if (not language or q.language == language) and q.question_id not in used_ids
                ]
                if not candidates:
                    continue
                question = self._pick_least_used(candidates, q_counts)
                picked.append(question)
                used_ids.add(question.question_id)
                progressed = True
        if len(picked) < count:
            notes.append(
                f"所选方向下可用题目不足：请求 {count} 道，实际可发 {len(picked)} 道（已按题库可用量出题）。"
            )
        dir_index = {name: idx for idx, name in enumerate(bank.direction_names())}
        picked.sort(key=lambda q: (dir_index.get(q.direction, 0), int(q.question_id[1:])))
        return picked

    def _select_simulation_questions(
        self,
        bank: IctQuestionBank,
        directions: list[str] | str | None,
        language: str,
        difficulty: str,
        question_count: int,
        position: str,
        q_counts: Counter,
        d_counts: Counter,
    ) -> tuple[list[IctQuestion], list[str], int]:
        notes: list[str] = []
        requested = question_count if question_count and question_count > 0 else 5
        if question_count < 0:
            raise IctError("question_count 必须为正整数")
        if requested > len(bank.questions):
            notes.append(f"题库共 {len(bank.questions)} 道题，请求 {requested} 道，已按题库上限出题。")
            requested = len(bank.questions)

        diff = (difficulty or "").strip()
        if diff and diff not in {"standard", "标准", "标准难度", "normal"}:
            notes.append(f"题库未标注难度分级，无法满足难度约束「{diff}」，已按标准难度出题。")

        if position and position.strip():
            notes.append(
                f"题库未按岗位标注，无法按岗位「{position.strip()}」筛选；已按本轮方向/默认规则出题。"
            )

        canonical_dirs = self._canonical_directions(bank, directions)
        lang = self._normalize_language(language)

        if canonical_dirs:
            picked = self._select_questions_for_directions(
                bank, canonical_dirs, requested, lang, q_counts, d_counts, notes
            )
        else:
            picked = self._select_default_questions(bank, requested, q_counts, d_counts, lang)
            if len(picked) < requested:
                notes.append(
                    f"题库可用题目不足：请求 {requested} 道，实际可发 {len(picked)} 道（已按题库可用量出题）。"
                )
        if not picked:
            raise IctError("题库中没有符合条件的题目，请调整方向、语言或题数约束。")
        return picked, notes, requested

    def _select_single_question(
        self,
        bank: IctQuestionBank,
        question_id: str,
        directions: list[str] | str | None,
        language: str,
        q_counts: Counter,
    ) -> IctQuestion:
        lang = self._normalize_language(language)
        canonical_dirs = self._canonical_directions(bank, directions)
        if question_id and question_id.strip():
            question = bank.get(normalize_question_id(question_id))
            if question is None:
                ids = "、".join(q.question_id for q in bank.questions)
                raise IctError(f"题号「{question_id}」不存在；可用题号：{ids}")
            if lang and question.language != lang:
                raise IctError(f"题目 {question.question_id} 是 {question.language} 题，不符合 language={language}")
            if canonical_dirs and question.direction not in canonical_dirs:
                raise IctError(
                    f"题目 {question.question_id} 属于方向「{question.direction}」，不在指定方向内"
                )
            return question
        pool = list(bank.questions)
        if canonical_dirs:
            pool = [q for q in pool if q.direction in canonical_dirs]
        if lang:
            pool = [q for q in pool if q.language == lang]
        if not pool:
            raise IctError("题库中没有符合条件的题目，请调整方向或语言约束。")
        return self._pick_least_used(pool, q_counts)

    # ------------------------------------------------------------------
    # 开局：二面模拟 / 单题练习
    # ------------------------------------------------------------------

    def start(
        self,
        conversation_id: str,
        owner_key: str,
        *,
        mode: str = ROUND_MODE_SIMULATION,
        directions: list[str] | str | None = None,
        language: str = "",
        difficulty: str = "",
        question_count: int = 0,
        question_id: str = "",
        position: str = "",
    ) -> dict[str, Any]:
        if mode == ROUND_MODE_RETRY:
            return self.retry(conversation_id, owner_key, question_id=question_id)
        if mode not in (ROUND_MODE_SIMULATION, ROUND_MODE_SINGLE):
            raise IctError("mode 只支持 simulation、single 或 retry")

        bank = self._load_bank()
        notes: list[str] = []

        with _named_lock(_CONVERSATION_LOCKS, conversation_id):
            session = self.database_manager.get_session()
            try:
                with session.begin():
                    self._check_conversation(session, conversation_id, owner_key, writable=True)
                    active = self.round_repository.get_active_by_conversation(session, conversation_id)
                    if active is not None:
                        raise IctConflict(
                            f"{ACTIVE_CONFLICT_MESSAGE}（当前活跃轮次 round_id={active.round_id}）"
                        )
                    if RccRoundRepository().get_active_by_conversation(
                        session, conversation_id, lock=True
                    ) is not None:
                        raise IctConflict(
                            "当前会话已有进行中的 RCC 训练，请先完成当前 RCC 训练或新建会话后再开始 ICT 训练"
                        )
                    q_counts, d_counts = self._practice_counts(session, conversation_id)

                    if mode == ROUND_MODE_SINGLE:
                        question = self._select_single_question(
                            bank, question_id, directions, language, q_counts
                        )
                        selected = [question]
                        requested = 1
                        snapshot_questions = [question.snapshot(1)]
                    else:
                        selected, notes, requested = self._select_simulation_questions(
                            bank, directions, language, difficulty, question_count, position, q_counts, d_counts
                        )
                        snapshot_questions = [
                            question.snapshot(index + 1) for index, question in enumerate(selected)
                        ]

                    directions_list = list(dict.fromkeys(q.direction for q in selected))
                    now = datetime.now()
                    round_id = self._new_round_id()
                    storage_key = storage_owner_key(owner_key)
                    question_set = {
                        "schema": 1,
                        "skill_name": ICT_SKILL_NAME,
                        "bank_version": bank.bank_version(),
                        "bank_source_sha256": bank.source_sha256,
                        "questions": snapshot_questions,
                        "voided": [],
                    }
                    try:
                        entity = self.round_repository.create(
                            session,
                            round_id=round_id,
                            conversation_id=conversation_id,
                            owner_key=storage_key,
                            owner_hash=self._owner_hash(owner_key),
                            skill_name=ICT_SKILL_NAME,
                            mode=mode,
                            state=ROUND_STATE_ANSWERING,
                            parent_round_id="",
                            directions=_dumps(directions_list),
                            requested_question_count=requested,
                            actual_question_count=len(snapshot_questions),
                            question_set_json=_dumps(question_set),
                            answers_json=_dumps({}),
                            answered_count=0,
                            correct_count=0,
                            incorrect_count=0,
                            skipped_count=0,
                            hinted_count=0,
                            review_json="",
                            archive_json="",
                            data_root=str(self._data_root_for(owner_key)),
                            score_sha256="",
                            active_key=conversation_id,
                            version=1,
                            created_at=now,
                            updated_at=now,
                            completed_at=None,
                        )
                    except IntegrityError:
                        raise IctConflict(ACTIVE_CONFLICT_MESSAGE) from None
                    view = self._public_view(entity)
            except IntegrityError:
                raise IctConflict(ACTIVE_CONFLICT_MESSAGE) from None
            finally:
                session.close()

        instructions = (
            SINGLE_INSTRUCTIONS if mode == ROUND_MODE_SINGLE else ANSWER_INSTRUCTIONS
        )
        return {
            "ok": True,
            "action": "start",
            "message": f"已开始{('单题练习' if mode == ROUND_MODE_SINGLE else '二面模拟')}（round_id={view['round_id']}，共 {view['actual_count']} 题）。",
            "round": view,
            "questions_markdown": self.questions_sheet(view),
            "answer_instructions": instructions,
            "notes": notes,
        }

    # ------------------------------------------------------------------
    # 首答、提示、直接看答案
    # ------------------------------------------------------------------

    @staticmethod
    def _resolve_qid(
        raw: str,
        question_set: dict[str, Any],
        answers: dict[str, Any],
    ) -> tuple[str | None, str]:
        qmap = {snap["question_id"]: snap for snap in question_set.get("questions", [])}
        display_map = {snap["public"]["display_no"]: snap["question_id"] for snap in question_set.get("questions", [])}
        text = (raw or "").strip()
        if not text:
            return None, "缺少题号"
        normalized = normalize_question_id(text)
        if text.isdecimal():
            number = int(text)
            if number in display_map:
                return display_map[number], ""
            if normalized in qmap:
                return normalized, ""
            return None, f"本轮没有题号「{raw}」"
        if normalized in qmap:
            return normalized, ""
        return None, f"本轮没有题号「{raw}」"

    @staticmethod
    def _question_public(snap: dict[str, Any]) -> dict[str, Any]:
        return snap["public"]

    def _record_answers(
        self,
        question_set: dict[str, Any],
        answers: dict[str, Any],
        items: list[dict[str, Any]],
        now_iso: str,
    ) -> dict[str, Any]:
        voided = {entry["question_id"]: entry for entry in question_set.get("voided", [])}
        qmap = {snap["question_id"]: snap for snap in question_set.get("questions", [])}
        received: list[dict[str, Any]] = []
        needs_confirmation: list[dict[str, Any]] = []
        messages: list[str] = []
        recorded_any = False

        for item in items or []:
            raw_qid = str(item.get("question_id", "") or "")
            qid, error = self._resolve_qid(raw_qid, question_set, answers)
            if qid is None:
                needs_confirmation.append({"question_id": raw_qid, "reason": error})
                messages.append(f"无法确定题号「{raw_qid}」：{error}，请确认题号后再提交。")
                continue
            snap = qmap[qid]
            display_no = snap["public"]["display_no"]
            if qid in voided:
                replacement = voided[qid].get("replacement_question_id") or ""
                note = (
                    f"该题已作废并补位为第 {qmap[replacement]['public']['display_no']} 题（{replacement}），请作答补位题"
                    if replacement
                    else "该题已作废，无补位题，不计分"
                )
                messages.append(f"第 {display_no} 题（{qid}）{note}。")
                continue

            choice_raw = str(item.get("choice", "") or "").strip()
            conclusion_raw = str(item.get("conclusion", "") or "").strip()
            reasoning_raw = str(item.get("reasoning", "") or "").strip()
            is_final = item.get("final", True)
            if is_final is False:
                needs_confirmation.append(
                    {"question_id": qid, "display_no": display_no, "reason": "草拟内容未提交（final=false）"}
                )
                messages.append(
                    f"第 {display_no} 题（{qid}）为草拟内容、尚未提交最终结论，未计入首答；请明确最终结论后再提交。"
                )
                continue

            interpretation = interpret_answer(choice_raw, conclusion_raw, snap["public"]["options"])
            if interpretation["conflict"]:
                needs_confirmation.append(
                    {
                        "question_id": qid,
                        "display_no": display_no,
                        "reason": interpretation["detail"],
                        "choice": choice_raw,
                        "conclusion": conclusion_raw,
                    }
                )
                messages.append(
                    f"第 {display_no} 题（{qid}）{interpretation['detail']}，请明确最终结论后再提交，暂未计入首答。"
                )
                continue
            selected_option = interpretation["selected_option"]
            if not selected_option and not interpretation["conclusion"]:
                needs_confirmation.append(
                    {"question_id": qid, "display_no": display_no, "reason": "缺少最终结论"}
                )
                messages.append(f"第 {display_no} 题（{qid}）缺少最终结论（选项字母或输出结论），暂未计入首答。")
                continue

            record = answers.setdefault(qid, _empty_record(qid))
            answer_body = {
                "choice": choice_raw,
                "conclusion": interpretation["conclusion"],
                "reasoning": reasoning_raw,
                "selected_option": selected_option,
                "submitted_at": now_iso,
            }
            if record.get("first_answer"):
                record.setdefault("followups", []).append(answer_body)
                messages.append(
                    f"第 {display_no} 题（{qid}）已记录首答，本次补充只追加记录，不改变首答与评分。"
                )
                received.append({"question_id": qid, "display_no": display_no, "recorded": False, "note": "followup"})
                continue
            if record.get("revealed"):
                record.setdefault("followups", []).append(answer_body)
                received.append({"question_id": qid, "display_no": display_no, "recorded": False, "note": "revealed"})
                messages.append(
                    f"第 {display_no} 题（{qid}）此前已查看答案，按规则计为跳过；本次作答只追加记录，不改变跳过状态。"
                )
                continue

            record["first_answer"] = answer_body
            record["status"] = "answered"
            record["followups"] = record.get("followups", [])
            recorded_any = True
            received.append({"question_id": qid, "display_no": display_no, "recorded": True})
            messages.append(f"已收到第 {display_no} 题（{qid}）的首答。")

        pending = []
        for snap in question_set.get("questions", []):
            qid = snap["question_id"]
            if qid in voided:
                continue
            record = answers.get(qid) or {}
            if not record.get("first_answer") and record.get("status") != "skipped":
                pending.append({"question_id": qid, "display_no": snap["public"]["display_no"]})
        return {
            "received": received,
            "pending": pending,
            "needs_confirmation": needs_confirmation,
            "messages": messages,
            "recorded_any": recorded_any,
        }

    def answer(
        self,
        conversation_id: str,
        owner_key: str,
        answers: list[dict[str, Any]],
        *,
        round_id: str = "",
    ) -> dict[str, Any]:
        if not answers:
            raise IctError("answers 不能为空：每条包含 question_id、choice/conclusion、reasoning")
        target_round = round_id or None
        selection = self._resolve_round_for_mutation(
            conversation_id, owner_key, target_round, fallback_latest=True
        )
        assert selection is not None
        selected_round_id = selection.round_id

        with _named_lock(_ROUND_LOCKS, selected_round_id):
            session = self.database_manager.get_session()
            try:
                with session.begin():
                    entity = self.round_repository.get_by_round_id(session, selected_round_id, for_update=True)
                    self._check_round_writable(session, entity, owner_key, conversation_id)
                    if entity.state != ROUND_STATE_ANSWERING:
                        view = self._public_view(entity)
                        return {
                            "ok": True,
                            "action": "answer",
                            "recorded": False,
                            "message": "本轮已交卷/已复盘，首答不可再补记；如需继续练习可发起错题复练。",
                            "round": view,
                            "review": view.get("review"),
                        }
                    question_set = _loads(entity.question_set_json, {})
                    stored_answers = _loads(entity.answers_json, {}) or {}
                    now = datetime.now()
                    outcome = self._record_answers(question_set, stored_answers, answers, _now_iso(now))
                    entity.answers_json = _dumps(stored_answers)
                    entity.question_set_json = _dumps(question_set)

                    feedback = None
                    if entity.mode in (ROUND_MODE_SINGLE, ROUND_MODE_RETRY):
                        has_first_answer = any(
                            record.get("first_answer") for record in stored_answers.values()
                        )
                        if outcome["recorded_any"] or (has_first_answer and entity.state == ROUND_STATE_ANSWERING):
                            self._judge_round(session, entity, now, open_evaluator=None)
                            entity.state = ROUND_STATE_COMPLETED
                            entity.completed_at = now
                            entity.active_key = None
                    self.round_repository.save(session, entity, now)
                    view = self._public_view(entity)
                    if entity.mode in (ROUND_MODE_SINGLE, ROUND_MODE_RETRY) and view.get("review"):
                        feedback = self._single_feedback(view)
            finally:
                session.close()

        result: dict[str, Any] = {
            "ok": True,
            "action": "answer",
            "round": view,
            "received": outcome["received"],
            "pending": outcome["pending"],
            "needs_confirmation": outcome["needs_confirmation"],
            "messages": outcome["messages"],
            "recorded": outcome["recorded_any"],
        }
        if feedback is not None:
            result["feedback"] = feedback
            result["review"] = view.get("review")
            result["review_markdown"] = (view.get("review") or {}).get("review_markdown", "")
            result["message"] = "已记录首答并完成判题，以下是即时讲解。"
        else:
            result["message"] = (
                "已记录本次提交；尚未交卷，交卷后统一判题与复盘。"
                if view.get("state") == ROUND_STATE_ANSWERING
                else "本轮已完成。"
            )
        return result

    def _single_feedback(self, view: dict[str, Any]) -> dict[str, Any]:
        review = view.get("review") or {}
        questions = review.get("questions") or []
        if not questions:
            return {}
        item = questions[0]
        status = item.get("status", "")
        if status == "correct":
            headline = "回答正确。"
        elif status == "incorrect":
            headline = "回答错误。"
        else:
            headline = "本题未作答或已查看答案，记为跳过。"
        return {
            "question_id": item.get("question_id", ""),
            "display_no": item.get("display_no", 1),
            "status": status,
            "headline": headline,
            "first_answer": item.get("first_answer"),
            "correct_option": item.get("correct_option", ""),
            "correct_text": item.get("correct_text", ""),
            "explanation": item.get("explanation", ""),
            "key_reason": item.get("explanation", ""),
            "business_meaning": item.get("business_meaning", ""),
            "open_feedback": item.get("open_feedback", ""),
            "review_markdown": review.get("review_markdown", ""),
        }

    def _resolve_round_for_mutation(
        self,
        conversation_id: str,
        owner_key: str,
        round_id: str | None,
        *,
        fallback_latest: bool = False,
    ) -> IctRound | None:
        """读一次拿到目标 round_id（真正加锁/校验在写事务内重做）。

        写操作只接受落库归属与调用者一致（管理员为 `admin`）的轮次；别人的轮次与
        不存在同句，避免管理员 `*` 借默认解析劫持访客轮次。

        ``fallback_latest`` 供 submit 使用：本轮已完成/归档失败后再次交卷时没有
        活跃轮次，回落到当前会话最近一轮，保证重复 submit 幂等。
        """
        session = self.database_manager.get_session()
        try:
            if round_id:
                entity = self.round_repository.get_by_round_id(session, round_id)
                if not self._round_owned_for_write(entity, owner_key):
                    raise IctNotFound(NOT_FOUND_MESSAGE)
                return entity
            active = self.round_repository.get_active_by_conversation(session, conversation_id)
            if active is not None and self._round_owned_for_write(active, owner_key):
                return active
            if fallback_latest:
                rounds = self.round_repository.list_by_conversation(session, conversation_id)
                entity = next(
                    (
                        item
                        for item in reversed(rounds)
                        if self._round_owned_for_write(item, owner_key)
                    ),
                    None,
                )
                if entity is not None:
                    return entity
            if active is not None:
                # 活跃轮次属于别人：与不存在同句
                raise IctNotFound(NOT_FOUND_MESSAGE)
            raise IctNotFound("当前会话没有进行中的 ICT 训练轮次（可带 round_id 查询历史轮次）")
        finally:
            session.close()

    @staticmethod
    def _voided_question_error(
        qid: str, entry: dict[str, Any], qmap: dict[str, Any], *, action_label: str
    ) -> str:
        display_no = qmap[qid]["public"]["display_no"]
        replacement = entry.get("replacement_question_id") or ""
        if replacement and replacement in qmap:
            rep_no = qmap[replacement]["public"]["display_no"]
            return (
                f"第 {display_no} 题（{qid}）已作废，无法{action_label}；"
                f"已补位为第 {rep_no} 题（{replacement}），请作答补位题。"
            )
        return f"第 {display_no} 题（{qid}）已作废且无补位题，无法{action_label}。"

    def hint(
        self, conversation_id: str, owner_key: str, question_id: str = "", *, round_id: str = ""
    ) -> dict[str, Any]:
        selection = self._resolve_round_for_mutation(
            conversation_id, owner_key, round_id or None, fallback_latest=True
        )
        assert selection is not None
        selected_round_id = selection.round_id
        with _named_lock(_ROUND_LOCKS, selected_round_id):
            session = self.database_manager.get_session()
            try:
                with session.begin():
                    entity = self.round_repository.get_by_round_id(session, selected_round_id, for_update=True)
                    self._check_round_writable(session, entity, owner_key, conversation_id)
                    if entity.state != ROUND_STATE_ANSWERING:
                        raise IctConflict("本轮已交卷/已复盘，不能再使用提示；请看复盘或发起错题复练。")
                    question_set = _loads(entity.question_set_json, {})
                    stored_answers = _loads(entity.answers_json, {}) or {}
                    qmap = {snap["question_id"]: snap for snap in question_set.get("questions", [])}
                    voided_map = {entry["question_id"]: entry for entry in question_set.get("voided", [])}
                    active_qids = [item for item in qmap if item not in voided_map]
                    if not (question_id or "").strip() and len(active_qids) == 1:
                        qid = active_qids[0]
                    else:
                        qid, error = self._resolve_qid(question_id, question_set, stored_answers)
                        if qid is None:
                            pending = [
                                item
                                for item in active_qids
                                if not (stored_answers.get(item) or {}).get("first_answer")
                            ]
                            raise IctError(
                                f"{error}；请指明要提示的题号（如 T05 或本轮第 1 题）。待答题：{'、'.join(pending) or '无'}"
                            )
                    if qid in voided_map:
                        raise IctError(
                            self._voided_question_error(qid, voided_map[qid], qmap, action_label="提示")
                        )
                    snap = qmap[qid]
                    display_no = snap["public"]["display_no"]
                    record = stored_answers.setdefault(qid, _empty_record(qid))
                    hint_text = snap["private"]["hint"]
                    note = ""
                    if record.get("revealed"):
                        note = "该题此前已直接查看答案，按跳过计分；提示仅作参考。"
                    elif record.get("first_answer"):
                        note = "该题已记录首答；提示不改变首答与评分。"
                    record["hinted"] = True
                    record["hint_text"] = hint_text
                    entity.answers_json = _dumps(stored_answers)
                    entity.hinted_count = sum(
                        1
                        for qid_key, rec in stored_answers.items()
                        if rec.get("hinted") and qid_key not in {v["question_id"] for v in question_set.get("voided", [])}
                    )
                    now = datetime.now()
                    self.round_repository.save(session, entity, now)
                    view = self._public_view(entity)
            finally:
                session.close()
        return {
            "ok": True,
            "action": "hint",
            "question_id": qid,
            "display_no": display_no,
            "hinted": True,
            "hint": hint_text,
            "note": note,
            "message": f"第 {display_no} 题（{qid}）已记录提示后作答。",
            "round": view,
        }

    def reveal(
        self, conversation_id: str, owner_key: str, question_id: str = "", *, round_id: str = ""
    ) -> dict[str, Any]:
        selection = self._resolve_round_for_mutation(
            conversation_id, owner_key, round_id or None, fallback_latest=True
        )
        assert selection is not None
        selected_round_id = selection.round_id
        feedback = None
        with _named_lock(_ROUND_LOCKS, selected_round_id):
            session = self.database_manager.get_session()
            try:
                with session.begin():
                    entity = self.round_repository.get_by_round_id(session, selected_round_id, for_update=True)
                    self._check_round_writable(session, entity, owner_key, conversation_id)
                    if entity.state != ROUND_STATE_ANSWERING:
                        raise IctConflict("本轮已交卷/已复盘，答案已在复盘中公开。")
                    question_set = _loads(entity.question_set_json, {})
                    stored_answers = _loads(entity.answers_json, {}) or {}
                    qmap = {snap["question_id"]: snap for snap in question_set.get("questions", [])}
                    voided_map = {entry["question_id"]: entry for entry in question_set.get("voided", [])}
                    active_qids = [item for item in qmap if item not in voided_map]
                    if not (question_id or "").strip() and len(active_qids) == 1:
                        qid = active_qids[0]
                    else:
                        qid, error = self._resolve_qid(question_id, question_set, stored_answers)
                        if qid is None:
                            raise IctError(f"{error}；请指明要查看答案的题号。")
                    if qid in voided_map:
                        raise IctError(
                            self._voided_question_error(qid, voided_map[qid], qmap, action_label="查看答案")
                        )
                    snap = qmap[qid]
                    display_no = snap["public"]["display_no"]
                    record = stored_answers.setdefault(qid, _empty_record(qid))
                    now = datetime.now()
                    if record.get("first_answer"):
                        record["revealed"] = True
                        counted_as_skipped = False
                        note = "已保留首答，揭晓不影响首答评分。"
                    elif record.get("revealed") or record.get("status") == "skipped":
                        record["revealed"] = True
                        counted_as_skipped = True
                        note = "该题已查看过答案，按跳过计分。"
                    else:
                        record["revealed"] = True
                        record["status"] = "skipped"
                        counted_as_skipped = True
                        note = "答前查看答案，按规则记为跳过。"
                    entity.answers_json = _dumps(stored_answers)
                    entity.question_set_json = _dumps(question_set)
                    if entity.mode in (ROUND_MODE_SINGLE, ROUND_MODE_RETRY) and entity.state == ROUND_STATE_ANSWERING:
                        self._judge_round(session, entity, now, open_evaluator=None)
                        entity.state = ROUND_STATE_COMPLETED
                        entity.completed_at = now
                        entity.active_key = None
                    self.round_repository.save(session, entity, now)
                    view = self._public_view(entity)
                    if view.get("review") and entity.mode in (ROUND_MODE_SINGLE, ROUND_MODE_RETRY):
                        feedback = self._single_feedback(view)
            finally:
                session.close()
        private = snap["private"]
        return {
            "ok": True,
            "action": "reveal",
            "question_id": qid,
            "display_no": display_no,
            "revealed": True,
            "counted_as_skipped": counted_as_skipped,
            "correct_option": private["answer"],
            "correct_text": private["answer_text"],
            "explanation": private["explanation"],
            "key_reason": private["explanation"],
            "note": note,
            "message": f"第 {display_no} 题（{qid}）已揭晓答案：{private['answer']}（{private['answer_text']}）。{note}",
            "round": view,
            "feedback": feedback,
        }

    # ------------------------------------------------------------------
    # 作废与补位
    # ------------------------------------------------------------------

    def _pick_replacement(
        self, bank: IctQuestionBank | None, voided_snap: dict[str, Any], existing_ids: set[str]
    ) -> IctQuestion | None:
        if bank is None:
            return None
        difficulty = voided_snap["public"].get("difficulty", DEFAULT_DIFFICULTY)
        direction = voided_snap["public"].get("direction", "")
        candidates = [
            q for q in bank.questions if q.question_id not in existing_ids and q.difficulty == difficulty
        ]
        if not candidates:
            return None
        same_direction = [q for q in candidates if q.direction == direction]
        pool = same_direction or candidates
        return sorted(pool, key=lambda q: int(q.question_id[1:]))[0]

    def _void_in_set(
        self,
        question_set: dict[str, Any],
        answers: dict[str, Any],
        qid: str,
        reason: str,
        now_iso: str,
        *,
        bank: IctQuestionBank | None,
        allow_replacement: bool,
    ) -> dict[str, Any]:
        qmap = {snap["question_id"]: snap for snap in question_set.get("questions", [])}
        snap = qmap.get(qid)
        if snap is None:
            raise IctError(f"本轮没有题号 {qid}，无法作废")
        voided_list = question_set.setdefault("voided", [])
        if any(entry["question_id"] == qid for entry in voided_list):
            return next(entry for entry in voided_list if entry["question_id"] == qid)
        existing_ids = set(qmap)
        replacement = (
            self._pick_replacement(bank, snap, existing_ids) if allow_replacement else None
        )
        new_display_no = max((s["public"]["display_no"] for s in question_set["questions"]), default=0) + 1
        replacement_snap = None
        if replacement is not None:
            replacement_snap = replacement.snapshot(
                new_display_no,
                is_replacement=True,
                replacement_for=qid,
            )
            question_set["questions"].append(replacement_snap)
            answers.setdefault(replacement.question_id, _empty_record(replacement.question_id))
        entry = {
            "question_id": qid,
            "display_no": snap["public"]["display_no"],
            "reason": reason,
            "voided_at": now_iso,
            "replacement_question_id": replacement.question_id if replacement is not None else "",
        }
        voided_list.append(entry)
        record = answers.setdefault(qid, _empty_record(qid))
        record["status"] = "voided"
        return entry

    def void(
        self,
        conversation_id: str,
        owner_key: str,
        question_id: str,
        reason: str,
        *,
        round_id: str = "",
    ) -> dict[str, Any]:
        """作废确有问题的已发题目；模拟轮次按上游规则补一道同难度已校验题。"""
        selection = self._resolve_round_for_mutation(
            conversation_id, owner_key, round_id or None, fallback_latest=True
        )
        assert selection is not None
        selected_round_id = selection.round_id
        with _named_lock(_ROUND_LOCKS, selected_round_id):
            session = self.database_manager.get_session()
            try:
                with session.begin():
                    entity = self.round_repository.get_by_round_id(session, selected_round_id, for_update=True)
                    self._check_round_writable(session, entity, owner_key, conversation_id)
                    if entity.state != ROUND_STATE_ANSWERING:
                        raise IctConflict("只能在作答阶段作废题目；已判题轮次请保留原记录。")
                    question_set = _loads(entity.question_set_json, {})
                    stored_answers = _loads(entity.answers_json, {}) or {}
                    qid, error = self._resolve_qid(question_id, question_set, stored_answers)
                    if qid is None:
                        raise IctError(error)
                    try:
                        bank = self._load_bank()
                    except QuestionBankError:
                        bank = None
                    now = datetime.now()
                    entry = self._void_in_set(
                        question_set,
                        stored_answers,
                        qid,
                        (reason or "题目存在歧义或关键条件缺失").strip(),
                        _now_iso(now),
                        bank=bank,
                        allow_replacement=(entity.mode == ROUND_MODE_SIMULATION),
                    )
                    entity.question_set_json = _dumps(question_set)
                    entity.answers_json = _dumps(stored_answers)
                    voided_ids = {item["question_id"] for item in question_set.get("voided", [])}
                    entity.actual_question_count = len(question_set.get("questions", [])) - len(voided_ids)
                    entity.hinted_count = sum(
                        1
                        for key, rec in stored_answers.items()
                        if rec.get("hinted") and key not in voided_ids
                    )
                    self.round_repository.save(session, entity, now)
                    view = self._public_view(entity)
            finally:
                session.close()
        replacement = entry.get("replacement_question_id") or ""
        if replacement:
            message = f"第 {entry['display_no']} 题（{qid}）已作废并说明原因；已补位同难度题 {replacement}（第 {next((q['display_no'] for q in view['questions'] if q['question_id'] == replacement), '?')} 题）。"
        else:
            message = f"第 {entry['display_no']} 题（{qid}）已作废；题库中没有可用的同难度补位题，本题不计入统计。"
        return {
            "ok": True,
            "action": "void",
            "question_id": qid,
            "void": entry,
            "replacement_question_id": replacement,
            "message": message,
            "round": view,
        }

    # ------------------------------------------------------------------
    # 交卷判题与复盘
    # ------------------------------------------------------------------

    def _judge_round(
        self,
        session,
        entity: IctRound,
        now: datetime,
        *,
        open_evaluator: Callable[[dict[str, Any], dict[str, Any]], str] | None = None,
    ) -> dict[str, Any]:
        question_set = _loads(entity.question_set_json, {})
        stored_answers = _loads(entity.answers_json, {}) or {}
        now_iso = _now_iso(now)

        try:
            bank = self._load_bank()
        except (QuestionBankError, OSError):
            bank = None

        # 1) 不可判定的题（判题卡与选项不一致、关键条件缺失）自动作废并补位
        manual_voided = {
            entry["question_id"]: entry for entry in question_set.setdefault("voided", [])
        }
        for snap in list(question_set.get("questions", [])):
            qid = snap["question_id"]
            if qid in manual_voided:
                continue
            private = snap.get("private", {})
            public = snap.get("public", {})
            option_keys = [option.get("key") for option in public.get("options", [])]
            judgeable = (
                bool(private.get("answer"))
                and private.get("answer") in option_keys
                and bool(private.get("explanation"))
                and bool(public.get("prompt"))
                and bool(public.get("code"))
            )
            if not judgeable:
                self._void_in_set(
                    question_set,
                    stored_answers,
                    qid,
                    "题目关键条件缺失或判题卡与选项不一致，自动作废",
                    now_iso,
                    bank=bank,
                    allow_replacement=False,
                )

        voided_ids = {entry["question_id"] for entry in question_set.get("voided", [])}
        questions_review: list[dict[str, Any]] = []
        correct = incorrect = skipped = hinted = 0

        for snap in sorted(question_set.get("questions", []), key=lambda s: s["public"]["display_no"]):
            qid = snap["question_id"]
            if qid in voided_ids:
                continue
            public = snap["public"]
            private = snap["private"]
            record = stored_answers.setdefault(qid, _empty_record(qid))
            first_answer = record.get("first_answer")
            if first_answer:
                selected = first_answer.get("selected_option", "")
                if selected:
                    is_correct = selected == private["answer"]
                else:
                    is_correct = normalize_text_for_compare(
                        first_answer.get("conclusion", "")
                    ) == normalize_text_for_compare(private.get("answer_text", ""))
                record["status"] = "correct" if is_correct else "incorrect"
                record["judged_at"] = now_iso
            elif record.get("status") != "skipped":
                record["status"] = "skipped"
                record["judged_at"] = now_iso

            status = record["status"]
            if status == "correct":
                correct += 1
            elif status == "incorrect":
                incorrect += 1
            else:
                status = "skipped"
                record["status"] = "skipped"
                skipped += 1
            if record.get("hinted"):
                hinted += 1

            open_feedback = ""
            if open_evaluator is not None and first_answer:
                # 开放步骤/业务含义的模型辅助评价：只写 open_feedback，绝不改判分与标准答案
                try:
                    open_feedback = str(
                        open_evaluator(
                            {"public": public, "correct_option": private["answer"]},
                            dict(first_answer),
                        )
                        or ""
                    )[:500]
                except Exception:
                    open_feedback = ""
            record["open_feedback"] = open_feedback

            questions_review.append(
                {
                    "question_id": qid,
                    "display_no": public["display_no"],
                    "title": public.get("title", ""),
                    "direction": public.get("direction", ""),
                    "language": public.get("language", ""),
                    "status": status,
                    "hinted": bool(record.get("hinted")),
                    "revealed": bool(record.get("revealed")),
                    "first_answer": first_answer,
                    "correct_option": private["answer"],
                    "correct_text": private.get("answer_text", ""),
                    "explanation": private.get("explanation", ""),
                    "key_steps": private.get("key_steps", []),
                    "business_meaning": private.get("business_meaning", ""),
                    "open_feedback": open_feedback,
                    "is_replacement": bool(public.get("is_replacement")),
                    "replacement_for": public.get("replacement_for", ""),
                }
            )

        answered = correct + incorrect
        total = correct + incorrect + skipped
        accuracy = round(correct / answered, 4) if answered else None
        accuracy_text = f"{correct / answered:.1%}" if answered else ""
        summary = {
            "total": total,
            "answered": answered,
            "correct": correct,
            "incorrect": incorrect,
            "skipped": skipped,
            "hinted": hinted,
            "accuracy": accuracy,
            "accuracy_text": accuracy_text,
        }

        question_map = {snap["question_id"]: snap for snap in question_set.get("questions", [])}
        retry_candidates = [
            {
                "question_id": item["question_id"],
                "display_no": item["display_no"],
                "direction": item["direction"],
                "variant_available": bool(bank.variants_for(item["question_id"])) if bank else False,
            }
            for item in questions_review
            if item["status"] == "incorrect"
        ]
        voided_public = []
        for entry in question_set.get("voided", []):
            snap = question_map.get(entry["question_id"])
            voided_public.append(
                {
                    **entry,
                    "title": snap["public"].get("title", "") if snap else "",
                    "direction": snap["public"].get("direction", "") if snap else "",
                    "replacement_display_no": (
                        question_map[entry["replacement_question_id"]]["public"]["display_no"]
                        if entry.get("replacement_question_id") in question_map
                        else None
                    ),
                }
            )

        review_markdown = self._build_review_markdown(
            entity,
            question_set,
            questions_review,
            summary,
            voided_public,
            retry_candidates,
        )
        archive_payload = {
            "round_id": entity.round_id,
            "directions": _loads(entity.directions, []) or [],
            "questions": [
                {"status": item["status"], "hinted": bool(item["hinted"])} for item in questions_review
            ],
            "review_markdown": review_markdown,
        }
        review = {
            "schema": 1,
            "round_id": entity.round_id,
            "review_markdown": review_markdown,
            "summary": summary,
            "questions": questions_review,
            "voided": voided_public,
            "retry_candidates": retry_candidates,
            "archive_payload": archive_payload,
        }

        entity.question_set_json = _dumps(question_set)
        entity.answers_json = _dumps(stored_answers)
        entity.answered_count = answered
        entity.correct_count = correct
        entity.incorrect_count = incorrect
        entity.skipped_count = skipped
        entity.hinted_count = hinted
        entity.actual_question_count = total
        entity.review_json = _dumps(review)
        entity.state = ROUND_STATE_REVIEWING
        return review

    def _build_review_markdown(
        self,
        entity: IctRound,
        question_set: dict[str, Any],
        questions_review: list[dict[str, Any]],
        summary: dict[str, Any],
        voided_public: list[dict[str, Any]],
        retry_candidates: list[dict[str, Any]],
    ) -> str:
        lines: list[str] = ["## 逐题复盘", ""]
        mode_label = MODE_LABELS.get(entity.mode, entity.mode)
        accuracy_part = (
            f"有效作答正确率 {summary['accuracy_text']}。" if summary["accuracy_text"] else "本轮有效作答 0 题。"
        )
        lines.append(
            f"本轮为{mode_label}，计入统计 {summary['total']} 题：答对 {summary['correct']} 题，"
            f"答错 {summary['incorrect']} 题，跳过 {summary['skipped']} 题，{summary['hinted']} 题使用提示。{accuracy_part}"
        )
        lines.append("")
        qmap = {snap["question_id"]: snap for snap in question_set.get("questions", [])}

        for item in questions_review:
            snap = qmap[item["question_id"]]
            public = snap["public"]
            lang_label = "SQLite SQL" if public["language"] == "sql" else "Python"
            lines.append(
                f"### 第 {item['display_no']} 题 · {item['question_id']} {item['title']}"
                f"（{public['direction']} · {lang_label}）"
            )
            lines.append("")
            if item["status"] == "correct":
                status_text = "正确"
            elif item["status"] == "incorrect":
                status_text = "错误"
            elif item.get("first_answer") is None and item.get("revealed"):
                status_text = "跳过（答前查看答案）"
            else:
                status_text = "跳过（未作答）"
            lines.append(
                f"- 结果：{status_text}；提示：{'已使用' if item['hinted'] else '未使用'}"
                + ("；补位题" if item.get("is_replacement") else "")
            )
            lines.append("")
            lines.append("**题面**")
            lines.append("")
            lines.append(public["prompt"])
            lines.append("")
            fence = "```"
            lines.append(f"{fence}{public['language']}")
            lines.append(public["code"])
            lines.append(fence)
            lines.append("")
            for option in public["options"]:
                lines.append(f"- {option['key']} `{option['text']}`")
            lines.append("")
            lines.append("**首答**")
            lines.append("")
            first_answer = item.get("first_answer")
            if first_answer:
                if first_answer.get("choice"):
                    lines.append(f"- 选项：{first_answer['choice']}")
                if first_answer.get("conclusion"):
                    lines.append(f"- 结论：{first_answer['conclusion']}")
                lines.append(
                    f"- 理由：{first_answer.get('reasoning') or '（未提供）'}"
                )
                if first_answer.get("selected_option"):
                    lines.append(f"- 归一到选项：{first_answer['selected_option']}")
            else:
                lines.append("- 未提交首答")
            lines.append("")
            lines.append("**正确结果**")
            lines.append("")
            lines.append(f"- 正解：{item['correct_option']} `{item['correct_text']}`")
            lines.append(f"- 关键推理：{item['explanation']}")
            if item.get("open_feedback"):
                lines.append(f"- 步骤/业务含义评语（模型辅助，不影响判分）：{item['open_feedback']}")
            lines.append("")

        if voided_public:
            lines.append("## 作废与补位")
            lines.append("")
            for entry in voided_public:
                snap = qmap.get(entry["question_id"])
                lines.append(
                    f"- 第 {entry['display_no']} 题 · {entry['question_id']} {entry.get('title', '')}"
                    f"（{entry.get('direction', '')}）：{entry['reason']}。"
                )
                if snap:
                    lines.append("")
                    lines.append("  作废题原始题面与代码（不计分）：")
                    lines.append("")
                    lines.append(f"  {snap['public']['prompt']}")
                    lines.append("")
                    lines.append(f"  ```{snap['public']['language']}")
                    for code_line in snap["public"]["code"].splitlines():
                        lines.append(f"  {code_line}")
                    lines.append("  ```")
                    lines.append("")
                if entry.get("replacement_question_id"):
                    lines.append(
                        f"- 补位：第 {entry.get('replacement_display_no', '?')} 题 {entry['replacement_question_id']}"
                        "（同难度已校验题），按实际作答计分。"
                    )
                else:
                    lines.append("- 无同难度可补位题，本题不计入统计。")
                lines.append("")

        if retry_candidates:
            lines.append("## 可立即复练的错因")
            lines.append("")
            for item in retry_candidates:
                detail = next(q for q in questions_review if q["question_id"] == item["question_id"])
                variant_note = (
                    "题库中有同方向已校验变式，可发起错题复练"
                    if item.get("variant_available")
                    else "题库中没有该题的已校验变式（首版不现场生成新题）"
                )
                lines.append(
                    f"- 第 {item['display_no']} 题（{item['question_id']}，{item['direction']}）："
                    f"首答 {detail['first_answer'].get('selected_option') or detail['first_answer'].get('conclusion') or '—'} → "
                    f"正确 {detail['correct_option']}。{detail['explanation']} {variant_note}。"
                )
            lines.append("")
        return "\n".join(lines).strip() + "\n"

    def _run_archive(self, entity: IctRound | _ArchiveSnapshot) -> dict[str, Any]:
        """按上游契约调用 archive_round.py 并校验产物；失败抛 IctArchiveError。

        entity 可以是 ORM 实例，也可以是事务内拍下的 _ArchiveSnapshot；
        本方法不得访问数据库（调用方保证它在 DB 事务之外运行）。
        """
        round_id = entity.round_id
        if not ROUND_ID_PATTERN.fullmatch(round_id):
            raise IctArchiveError("round_id 格式不符合归档脚本契约")
        review = _loads(entity.review_json, {}) or {}
        payload = review.get("archive_payload")
        if not isinstance(payload, dict) or not payload.get("review_markdown"):
            raise IctArchiveError("缺少待归档的判题结果")
        if payload.get("round_id") != round_id:
            raise IctArchiveError("归档入参与轮次不一致")

        configured_root = resolve_ict_data_root()
        expected_owner_root = (configured_root / entity.owner_hash).resolve()
        data_root = Path(entity.data_root).resolve() if entity.data_root else expected_owner_root
        if data_root != expected_owner_root:
            raise IctArchiveError("归档数据根越界或与 ICT 数据根配置不一致，拒绝执行归档脚本")
        owner_root = data_root

        script_path = os.path.realpath(
            ResourceUtils.get_resource_path(ICT_ARCHIVE_SCRIPT_RELATIVE_PATH)
        )
        scripts_dir = os.path.realpath(
            ResourceUtils.get_resource_path("skills/interview-code-tracing/scripts")
        )
        try:
            inside = os.path.commonpath([script_path, scripts_dir]) == scripts_dir
        except ValueError:
            inside = False
        if not inside or not os.path.isfile(script_path):
            raise IctArchiveError("归档脚本路径越界或不存在，拒绝执行")

        round_dir = owner_root / "rounds" / round_id
        round_dir.mkdir(parents=True, exist_ok=True)
        if os.path.realpath(round_dir) != str(round_dir):
            raise IctArchiveError("归档轮次目录越界")
        payload_path = round_dir / f"archive_payload_{uuid4().hex[:8]}.json"
        payload_path.write_text(_dumps(payload), encoding="utf-8")

        executable = self.python_executable or sys.executable
        command = [
            executable,
            "-X",
            "utf8",
            script_path,
            str(payload_path),
            "--root",
            str(owner_root),
        ]
        try:
            completed = subprocess.run(
                command,
                cwd=str(round_dir),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=self.archive_timeout_seconds,
                shell=False,
                check=False,
            )
        except subprocess.TimeoutExpired:
            raise IctArchiveError(f"归档脚本超时（>{self.archive_timeout_seconds}s）") from None
        except OSError as exc:
            raise IctArchiveError(f"无法启动归档脚本：{exc}") from None
        finally:
            try:
                payload_path.unlink(missing_ok=True)
            except OSError:
                pass

        if completed.returncode != 0:
            detail = (completed.stderr or completed.stdout or "").strip().replace("\n", " ")[:300]
            raise IctArchiveError(f"归档脚本执行失败（exit={completed.returncode}）：{detail}")
        try:
            result = json.loads((completed.stdout or "").strip().splitlines()[-1])
        except (ValueError, IndexError):
            raise IctArchiveError("归档脚本输出无法解析") from None

        expected_report = (owner_root / "rounds" / round_id / "score.md").resolve()
        expected_index = (owner_root / "index.csv").resolve()
        try:
            report_path = Path(str(result.get("report_path", ""))).resolve()
            index_path = Path(str(result.get("index_path", ""))).resolve()
        except (OSError, ValueError):
            raise IctArchiveError("归档脚本返回的产物路径非法") from None
        if result.get("round_id") != round_id or report_path != expected_report or index_path != expected_index:
            raise IctArchiveError("归档脚本返回路径越界或与轮次不一致")
        if (
            not report_path.is_file()
            or report_path.stat().st_size == 0
            or not index_path.is_file()
            or index_path.stat().st_size == 0
        ):
            raise IctArchiveError("归档脚本未生成 score.md 或 index.csv")

        sha256 = hashlib.sha256(report_path.read_bytes()).hexdigest()
        return {
            "status": "success",
            "round_id": round_id,
            "report_relative_path": f"rounds/{round_id}/score.md",
            "index_relative_path": "index.csv",
            "score_sha256": sha256,
            "archived_at": _now_iso(),
        }

    @staticmethod
    def _archive_snapshot(entity: IctRound) -> _ArchiveSnapshot:
        """在事务内拍下归档子进程需要的字段，事务外只用这份快照执行。"""
        return _ArchiveSnapshot(
            round_id=entity.round_id,
            owner_hash=entity.owner_hash,
            data_root=entity.data_root,
            review_json=entity.review_json,
        )

    def submit(
        self,
        conversation_id: str,
        owner_key: str,
        *,
        round_id: str = "",
        export: bool = False,
    ) -> dict[str, Any]:
        """交卷判题 + 归档。

        事务边界拆成「短事务 1 → 事务外归档子进程 → 短事务 2」：
        - 短事务 1 持行锁完成确定性判题并把 `reviewing` + 不可变 `review_json`
          权威落盘后立刻提交释放行锁；
        - 归档子进程（最长 30s）不持有任何 DB 连接与行锁，不阻塞其他连接的
          `SELECT ... FOR UPDATE NOWAIT`；
        - 短事务 2 重新持行锁核对状态/版本后写回归档结果；即使这一步提交失败，
          DB 仍停在 `reviewing`（不可再 answer/hint/reveal/void 篡改结果），
          重试 submit() 沿用同一份 archive_payload 幂等完成归档。
        进程内仍用 `_ROUND_LOCKS[round_id]` 串行化同一轮的并发 submit，避免重复归档。
        """
        selection = self._resolve_round_for_mutation(
            conversation_id, owner_key, round_id or None, fallback_latest=True
        )
        assert selection is not None
        selected_round_id = selection.round_id
        archive_error = ""
        archive_snapshot: _ArchiveSnapshot | None = None
        expected_version: int | None = None

        with _named_lock(_ROUND_LOCKS, selected_round_id):
            # ---- 短事务 1：持行锁判题 / 决定是否需要归档，提交后立即释放行锁 ----
            session = self.database_manager.get_session()
            try:
                with session.begin():
                    entity = self.round_repository.get_by_round_id(session, selected_round_id, for_update=True)
                    self._check_round_writable(session, entity, owner_key, conversation_id)
                    now = datetime.now()
                    needs_archive = False
                    if entity.state == ROUND_STATE_ANSWERING:
                        review_data = self._judge_round(session, entity, now, open_evaluator=None)
                        # 没有任何计入统计的题（全部作废且无补位）时不归档：
                        # 上游归档脚本要求 questions 非空，不能伪造一道题的交卷结果。
                        has_countable = bool(review_data.get("questions"))
                        needs_archive = has_countable and (entity.mode == ROUND_MODE_SIMULATION or bool(export))
                        if needs_archive:
                            entity.state = ROUND_STATE_REVIEWING
                        else:
                            entity.state = ROUND_STATE_COMPLETED
                            entity.completed_at = now
                            entity.active_key = None
                        self.round_repository.save(session, entity, now)
                    elif entity.state == ROUND_STATE_REVIEWING:
                        # 上次归档失败或短事务 2 未落盘：沿用同一轮次、同一份 review_json 重试
                        needs_archive = True
                    else:  # completed
                        archive = _loads(entity.archive_json, {}) or {}
                        review_data = _loads(entity.review_json, {}) or {}
                        has_countable = bool(review_data.get("questions"))
                        # 已成功归档、无计入统计题目，或未要求导出：直接幂等返回
                        needs_archive = has_countable and bool(export) and archive.get("status") != "success"
                    if needs_archive:
                        # 归档入参与版本号在事务内拍快照，事务外只用快照执行子进程
                        archive_snapshot = self._archive_snapshot(entity)
                        expected_version = entity.version
                    view = self._public_view(entity)
                    final_state = entity.state
            finally:
                session.close()

            if archive_snapshot is not None and expected_version is not None:
                # ---- 事务外：不持 DB 连接与行锁，运行归档子进程 ----
                try:
                    archive_result: dict[str, Any] | None = self._run_archive(archive_snapshot)
                except IctArchiveError as exc:
                    archive_result = None
                    archive_error = str(exc)

                # ---- 短事务 2：重新持行锁核对状态/版本后写回归档结果 ----
                session = self.database_manager.get_session()
                try:
                    with session.begin():
                        entity = self.round_repository.get_by_round_id(session, selected_round_id, for_update=True)
                        self._check_round_writable(session, entity, owner_key, conversation_id)
                        now = datetime.now()
                        version_ok = entity.version == expected_version
                        if version_ok:
                            if archive_result is not None:
                                entity.archive_json = _dumps(archive_result)
                                entity.score_sha256 = archive_result["score_sha256"]
                                if entity.state == ROUND_STATE_REVIEWING:
                                    entity.state = ROUND_STATE_COMPLETED
                                    entity.completed_at = now
                                    entity.active_key = None
                            else:
                                entity.archive_json = _dumps(
                                    {"status": "failed", "error": archive_error, "failed_at": _now_iso(now)}
                                )
                            self.round_repository.save(session, entity, now)
                        # 版本已被并发推进时不覆盖别人的结果，以库里最新状态为准
                        view = self._public_view(entity)
                        final_state = entity.state
                finally:
                    session.close()

        review = view.get("review") or {}
        archive = view.get("archive")
        if archive_error:
            message = f"判题复盘已生成，但归档失败：{archive_error}。本轮已保留，可稍后重试交卷归档，不要声称已归档。"
        elif final_state == ROUND_STATE_COMPLETED and archive:
            message = "已完成判题与复盘并归档，score.md 与 index.csv 已生成。"
        elif final_state == ROUND_STATE_COMPLETED:
            if not review.get("questions"):
                message = "已完成判题与复盘；本轮没有计入统计的题目，不生成归档。"
            else:
                message = "已完成判题与复盘。"
        else:
            message = "判题复盘已生成。"
        return {
            "ok": True,
            "action": "submit",
            "message": message,
            "round": view,
            "review": review,
            "review_markdown": review.get("review_markdown", ""),
            "archive": archive,
            "archive_error": archive_error or view.get("archive_error", ""),
        }

    # ------------------------------------------------------------------
    # 错题复练
    # ------------------------------------------------------------------

    def retry(
        self,
        conversation_id: str,
        owner_key: str,
        *,
        parent_round_id: str = "",
        question_id: str = "",
    ) -> dict[str, Any]:
        bank = self._load_bank()
        with _named_lock(_CONVERSATION_LOCKS, conversation_id):
            session = self.database_manager.get_session()
            try:
                with session.begin():
                    self._check_conversation(session, conversation_id, owner_key, writable=True)
                    active = self.round_repository.get_active_by_conversation(session, conversation_id)
                    if active is not None:
                        raise IctConflict(
                            f"{ACTIVE_CONFLICT_MESSAGE}（当前活跃轮次 round_id={active.round_id}）"
                        )
                    if RccRoundRepository().get_active_by_conversation(
                        session, conversation_id, lock=True
                    ) is not None:
                        raise IctConflict(
                            "当前会话已有进行中的 RCC 训练，请先完成当前 RCC 训练或新建会话后再开始 ICT 训练"
                        )
                    parent = self._find_retry_parent(session, conversation_id, owner_key, parent_round_id)
                    parent_set = _loads(parent.question_set_json, {}) or {}
                    parent_review = _loads(parent.review_json, {}) or {}
                    parent_questions = {item["question_id"]: item for item in parent_review.get("questions", [])}
                    if question_id and question_id.strip():
                        qid, error = self._resolve_qid(question_id, parent_set, {})
                        if qid is None:
                            raise IctError(f"在复练来源轮次 {parent.round_id} 中{error}")
                        item = parent_questions.get(qid)
                        if item is None:
                            raise IctError(f"题目 {qid} 在该轮已作废或不在统计内，不能作为错题复练")
                        if item.get("status") != "incorrect":
                            raise IctError(f"题目 {qid} 在轮次 {parent.round_id} 中不是错题，无法发起错题复练")
                    else:
                        wrong = [item for item in parent_review.get("questions", []) if item.get("status") == "incorrect"]
                        if not wrong:
                            raise IctError(f"轮次 {parent.round_id} 没有错题，无需复练")
                        qid = wrong[0]["question_id"]
                    original = bank.get(qid)
                    if original is None:
                        raise IctError(f"题库中已找不到原题 {qid}，无法匹配变式")

                    chain_used = self._retry_chain_question_ids(session, parent, parent_set)
                    q_counts, _d_counts = self._practice_counts(session, conversation_id)
                    candidates = [
                        q for q in bank.variants_for(qid) if q.question_id not in chain_used
                    ]
                    if not candidates:
                        return {
                            "ok": False,
                            "action": "retry",
                            "degraded": True,
                            "parent_round_id": parent.round_id,
                            "question_id": qid,
                            "message": (
                                f"题库中没有 {qid}（{original.direction}）的已校验变式："
                                "该方向下其他内置题都已在本链/本轮练过，或该方向只有这一道内置题。"
                                "首版不现场生成并执行新代码，未创建新的复练轮次；"
                                "可从其他错题发起复练，或直接开始新一轮二面模拟。"
                            ),
                        }
                    variant = self._pick_least_used(candidates, q_counts)
                    now = datetime.now()
                    round_id = self._new_round_id()
                    snapshot = variant.snapshot(
                        1, is_retry_variant=True, variant_of=qid
                    )
                    question_set = {
                        "schema": 1,
                        "skill_name": ICT_SKILL_NAME,
                        "bank_version": bank.bank_version(),
                        "bank_source_sha256": bank.source_sha256,
                        "questions": [snapshot],
                        "voided": [],
                    }
                    try:
                        entity = self.round_repository.create(
                            session,
                            round_id=round_id,
                            conversation_id=conversation_id,
                            owner_key=storage_owner_key(owner_key),
                            owner_hash=self._owner_hash(owner_key),
                            skill_name=ICT_SKILL_NAME,
                            mode=ROUND_MODE_RETRY,
                            state=ROUND_STATE_ANSWERING,
                            parent_round_id=parent.round_id,
                            directions=_dumps([variant.direction]),
                            requested_question_count=1,
                            actual_question_count=1,
                            question_set_json=_dumps(question_set),
                            answers_json=_dumps({}),
                            answered_count=0,
                            correct_count=0,
                            incorrect_count=0,
                            skipped_count=0,
                            hinted_count=0,
                            review_json="",
                            archive_json="",
                            data_root=str(self._data_root_for(owner_key)),
                            score_sha256="",
                            active_key=conversation_id,
                            version=1,
                            created_at=now,
                            updated_at=now,
                            completed_at=None,
                        )
                    except IntegrityError:
                        raise IctConflict(ACTIVE_CONFLICT_MESSAGE) from None
                    view = self._public_view(entity)
            finally:
                session.close()
        view["retry_context"] = {"parent_round_id": parent.round_id, "variant_of": qid}
        return {
            "ok": True,
            "action": "retry",
            "message": (
                f"已从轮次 {parent.round_id} 的错题 {qid}（{original.direction}）派生出错题复练轮次 "
                f"{view['round_id']}，使用同方向已校验变式 {variant.question_id}。"
            ),
            "round": view,
            "parent_round_id": parent.round_id,
            "variant_of": qid,
            "questions_markdown": self.questions_sheet(view),
            "answer_instructions": RETRY_INSTRUCTIONS,
        }

    def _find_retry_parent(
        self, session, conversation_id: str, owner_key: str, parent_round_id: str
    ) -> IctRound:
        """定位错题复练的来源轮次：只接受调用者自己落库归属的轮次（管理员不豁免）。"""
        if parent_round_id:
            parent = self.round_repository.get_by_round_id(session, parent_round_id)
            if not self._round_owned_for_write(parent, owner_key):
                raise IctNotFound(NOT_FOUND_MESSAGE)
            if not parent.review_json:
                raise IctError("来源轮次尚未交卷判题，不能从中选择错题复练")
            return parent
        rounds = self.round_repository.list_by_conversation(session, conversation_id)
        for entity in reversed(rounds):
            if not self._round_owned_for_write(entity, owner_key):
                continue
            if entity.state not in (ROUND_STATE_COMPLETED, ROUND_STATE_REVIEWING):
                continue
            review = _loads(entity.review_json, {}) or {}
            if any(item.get("status") == "incorrect" for item in review.get("questions", [])):
                return entity
        raise IctError("当前会话没有可复练的错题（需要先完成一轮有错题的 ICT 训练）")

    def _retry_chain_question_ids(self, session, parent: IctRound, parent_set: dict[str, Any]) -> set[str]:
        used: set[str] = {snap["question_id"] for snap in parent_set.get("questions", [])}
        cursor = parent
        depth = 0
        while cursor.parent_round_id and depth < 20:
            depth += 1
            ancestor = self.round_repository.get_by_round_id(session, cursor.parent_round_id)
            if ancestor is None:
                break
            ancestor_set = _loads(ancestor.question_set_json, {}) or {}
            used.update(snap["question_id"] for snap in ancestor_set.get("questions", []))
            cursor = ancestor
        return used

    # ------------------------------------------------------------------
    # 查询 / 恢复
    # ------------------------------------------------------------------

    def _round_accessible(self, entity: IctRound | None, owner_key: str) -> bool:
        return entity is not None and can_access(entity.owner_key, owner_key)

    def status(self, conversation_id: str, owner_key: str, round_id: str = "") -> dict[str, Any]:
        session = self.database_manager.get_session()
        try:
            if round_id:
                entity = self.round_repository.get_by_round_id(session, round_id)
                if not self._round_accessible(entity, owner_key):
                    raise IctNotFound(NOT_FOUND_MESSAGE)
            else:
                entity = self.round_repository.get_active_by_conversation(session, conversation_id)
                if not self._round_accessible(entity, owner_key):
                    raise IctNotFound("当前会话没有进行中的 ICT 训练轮次（可带 round_id 查询历史轮次）")
            view = self._public_view(entity)
        finally:
            session.close()
        return {"ok": True, "action": "status", "message": "已返回训练轮次状态。", "round": view}

    def resume(self, conversation_id: str, owner_key: str, round_id: str = "") -> dict[str, Any]:
        """恢复训练轮次。属于写/恢复操作：只允许本人落库归属的轮次（管理员仅限 `admin`）。"""
        if not round_id:
            session = self.database_manager.get_session()
            try:
                entity = self.round_repository.get_active_by_conversation(session, conversation_id)
                if entity is None:
                    raise IctNotFound("当前会话没有进行中的 ICT 训练轮次（可带 round_id 查询历史轮次）")
                if not self._round_owned_for_write(entity, owner_key):
                    raise IctNotFound(NOT_FOUND_MESSAGE)
                view = self._public_view(entity)
            finally:
                session.close()
            return {
                "ok": True,
                "action": "resume",
                "message": "已恢复当前会话进行中的 ICT 训练轮次。",
                "round": view,
            }

        # 先校验归属（不存在与越权同句；管理员不能恢复/重绑非 admin 归属轮次）
        session = self.database_manager.get_session()
        try:
            entity = self.round_repository.get_by_round_id(session, round_id)
            if not self._round_owned_for_write(entity, owner_key):
                raise IctNotFound(NOT_FOUND_MESSAGE)
            needs_rebind = entity.state in ACTIVE_ROUND_STATES and entity.conversation_id != conversation_id
        finally:
            session.close()

        if needs_rebind:
            # 锁序固定：先会话锁、后轮次锁（其他路径只单独持有其中一把，不会反向嵌套）
            with _named_lock(_CONVERSATION_LOCKS, conversation_id), _named_lock(_ROUND_LOCKS, round_id):
                session = self.database_manager.get_session()
                try:
                    with session.begin():
                        self._check_conversation(session, conversation_id, owner_key, writable=True)
                        entity = self.round_repository.get_by_round_id(session, round_id, for_update=True)
                        if not self._round_owned_for_write(entity, owner_key):
                            raise IctNotFound(NOT_FOUND_MESSAGE)
                        if entity.state in ACTIVE_ROUND_STATES and entity.conversation_id != conversation_id:
                            other = self.round_repository.get_active_by_conversation(session, conversation_id)
                            if other is not None and other.round_id != round_id:
                                raise IctConflict(
                                    f"{ACTIVE_CONFLICT_MESSAGE}（目标会话活跃轮次 round_id={other.round_id}）"
                                )
                            if RccRoundRepository().get_active_by_conversation(
                                session, conversation_id, lock=True
                            ) is not None:
                                raise IctConflict(
                                    "当前会话已有进行中的 RCC 训练，请先完成当前 RCC 训练或新建会话后再开始 ICT 训练"
                                )
                            try:
                                entity.conversation_id = conversation_id
                                entity.active_key = conversation_id
                                self.round_repository.save(session, entity, datetime.now())
                            except IntegrityError:
                                raise IctConflict(ACTIVE_CONFLICT_MESSAGE) from None
                finally:
                    session.close()

        session = self.database_manager.get_session()
        try:
            entity = self.round_repository.get_by_round_id(session, round_id)
            if not self._round_owned_for_write(entity, owner_key):
                raise IctNotFound(NOT_FOUND_MESSAGE)
            view = self._public_view(entity)
        finally:
            session.close()
        message = (
            "已恢复 ICT 训练轮次（绑定到当前会话）。"
            if needs_rebind
            else "已返回该 ICT 训练轮次的状态。"
        )
        return {"ok": True, "action": "resume", "message": message, "round": view}

    def get_public_round(self, round_id: str, owner_key: str) -> dict[str, Any]:
        session = self.database_manager.get_session()
        try:
            entity = self.round_repository.get_by_round_id(session, round_id)
            if not self._round_accessible(entity, owner_key):
                raise IctNotFound(NOT_FOUND_MESSAGE)
            return self._public_view(entity)
        finally:
            session.close()

    def _resolve_artifact_target(
        self, session, round_id: str, artifact_name: str, owner_key: str
    ) -> Path:
        if artifact_name not in ARTIFACT_NAMES or not ROUND_ID_PATTERN.fullmatch(round_id or ""):
            raise IctNotFound(ARTIFACT_NOT_FOUND_MESSAGE)
        entity = self.round_repository.get_by_round_id(session, round_id)
        if not self._round_accessible(entity, owner_key):
            raise IctNotFound(ARTIFACT_NOT_FOUND_MESSAGE)
        if artifact_name == "score.md":
            # score.md 含「正解」：必须处于 reviewing/completed 且归档已成功写回 DB
            # 才允许下载。防止归档脚本已写盘但 DB 提交失败时，answering 阶段即可取到答案。
            archive = _loads(entity.archive_json, {}) or {}
            if (
                entity.state not in (ROUND_STATE_REVIEWING, ROUND_STATE_COMPLETED)
                or archive.get("status") != "success"
                or not (entity.score_sha256 or "").strip()
            ):
                raise IctNotFound(ARTIFACT_NOT_FOUND_MESSAGE)
        configured_root = resolve_ict_data_root()
        expected_root = (configured_root / entity.owner_hash).resolve()
        owner_root = Path(entity.data_root).resolve() if entity.data_root else expected_root
        if owner_root != expected_root:
            raise IctNotFound(ARTIFACT_NOT_FOUND_MESSAGE)
        if artifact_name == "score.md":
            target = (owner_root / "rounds" / round_id / "score.md").resolve()
        else:
            target = (owner_root / "index.csv").resolve()
        try:
            inside = os.path.commonpath([str(target), str(owner_root)]) == str(owner_root)
        except ValueError:
            inside = False
        if not inside or not target.is_file():
            raise IctNotFound(ARTIFACT_NOT_FOUND_MESSAGE)
        return target

    def get_artifact(self, round_id: str, artifact_name: str, owner_key: str) -> tuple[str, str]:
        """返回 (绝对文件路径, 下载文件名)。只允许 score.md / index.csv 且必须落在 owner 数据根内。"""
        session = self.database_manager.get_session()
        try:
            target = self._resolve_artifact_target(session, round_id, artifact_name, owner_key)
            return str(target), artifact_name
        finally:
            session.close()

    def get_artifact_download(
        self, round_id: str, artifact_name: str, owner_key: str
    ) -> tuple[str, str, bytes | None]:
        """返回 (绝对文件路径, 下载文件名, 过滤后的字节或 None)。

        `index.csv` 在访客迁给账号后再以同浏览器访客继续练习时，同一 owner_hash 目录下会
        混有多个归属的轮次行；非管理员下载时仅保留当前调用者 DB 中拥有的 round_id 行
        （保留原 BOM / 表头 / 换行符）。全部行均属当前用户或管理员视角返回 None，走零拷贝 FileResponse。
        """
        session = self.database_manager.get_session()
        try:
            target = self._resolve_artifact_target(session, round_id, artifact_name, owner_key)
            if artifact_name != "index.csv" or owner_key == ADMIN_OWNER:
                return str(target), artifact_name, None
            raw_bytes = target.read_bytes()
            has_bom = raw_bytes.startswith(b"\xef\xbb\xbf")
            try:
                text = raw_bytes.decode("utf-8-sig")
                reader = csv.reader(io.StringIO(text, newline=""))
                header = next(reader, None)
                if not header or header[0].strip() != "round_id":
                    raise IctNotFound(ARTIFACT_NOT_FOUND_MESSAGE)
                data_rows = [row for row in reader if row]
            except (UnicodeDecodeError, csv.Error):
                raise IctNotFound(ARTIFACT_NOT_FOUND_MESSAGE) from None
            if not data_rows:
                return str(target), artifact_name, None
            row_round_ids = {row[0].strip() for row in data_rows}
            owned_ids = self.round_repository.list_owned_round_ids(
                session, row_round_ids, storage_owner_key(owner_key)
            )
            if all(row[0].strip() in owned_ids for row in data_rows):
                return str(target), artifact_name, None
            newline = "\r\n" if "\r\n" in text else "\n"
            buf = io.StringIO(newline="")
            writer = csv.writer(buf, lineterminator=newline)
            writer.writerow(header)
            writer.writerows(row for row in data_rows if row[0].strip() in owned_ids)
            encoding = "utf-8-sig" if has_bom else "utf-8"
            return str(target), artifact_name, buf.getvalue().encode(encoding)
        finally:
            session.close()

    def active_round_hint(self, conversation_id: str, owner_key: str) -> str:
        """给聊天服务用：当前会话存在活跃 ICT 轮次时返回系统提示文本，否则空串。"""
        if not conversation_id:
            return ""
        session = self.database_manager.get_session()
        try:
            entity = self.round_repository.get_active_by_conversation(session, conversation_id)
            if entity is None or not can_access(entity.owner_key, owner_key):
                return ""
            view = self._public_view(entity)
            progress = view["progress"]
            state_text = (
                "作答中" if entity.state == ROUND_STATE_ANSWERING else "已判题、等待重试归档"
            )
            return (
                "【进行中的 ICT 训练】当前会话存在活跃的业务代码推演（ICT）训练轮次 "
                f"round_id={view['round_id']}（{view['mode']}，{state_text}；已答 {progress['answered']}，"
                f"待答 {progress['pending']}，跳过 {progress['skipped']}）。"
                "用户的下一条消息继续该轮次：作答→ict_training_tool(action='answer', answers=[{question_id, choice, conclusion, reasoning}])；"
                "要提示→action='hint'；直接看答案→action='reveal'；交卷→action='submit'；"
                "查看状态→action='status'。不要重新开始新轮次，不要自行判分或透露复盘前的标准答案。"
            )
        finally:
            session.close()

    # ------------------------------------------------------------------
    # 公开视图（不含私有判题卡 / 答案 / 路径）
    # ------------------------------------------------------------------

    def _public_view(self, entity: IctRound) -> dict[str, Any]:
        question_set = _loads(entity.question_set_json, {}) or {}
        stored_answers = _loads(entity.answers_json, {}) or {}
        review = _loads(entity.review_json, {}) or {}
        archive = _loads(entity.archive_json, {}) or {}
        reviewed = bool(entity.review_json) and entity.state in (ROUND_STATE_REVIEWING, ROUND_STATE_COMPLETED)
        voided_ids = {entry["question_id"] for entry in question_set.get("voided", [])}

        questions_view: list[dict[str, Any]] = []
        pending = 0
        answered_pre = 0
        skipped_pre = 0
        for snap in question_set.get("questions", []):
            qid = snap["question_id"]
            public = dict(snap["public"])
            record = stored_answers.get(qid) or {}
            if qid in voided_ids:
                answer_state = "voided"
            elif reviewed:
                answer_state = record.get("status", "skipped")
            elif record.get("first_answer"):
                answer_state = "answered"
            elif record.get("revealed"):
                answer_state = "skipped"
            else:
                answer_state = "pending"
            if qid not in voided_ids:
                if answer_state == "pending":
                    pending += 1
                elif answer_state in ("answered", "correct", "incorrect"):
                    answered_pre += 1
                elif answer_state == "skipped":
                    skipped_pre += 1
            public["answer_state"] = answer_state
            public["hinted"] = bool(record.get("hinted"))
            public["voided"] = qid in voided_ids
            questions_view.append(public)

        if reviewed:
            progress = {
                "answered": entity.answered_count,
                "pending": 0,
                "skipped": entity.skipped_count,
                "hinted": entity.hinted_count,
            }
        else:
            progress = {
                "answered": answered_pre,
                "pending": pending,
                "skipped": skipped_pre,
                "hinted": entity.hinted_count,
            }

        view: dict[str, Any] = {
            "round_id": entity.round_id,
            "skill_name": entity.skill_name,
            "mode": entity.mode,
            "state": entity.state,
            "parent_round_id": entity.parent_round_id or None,
            "directions": _loads(entity.directions, []) or [],
            "requested_count": entity.requested_question_count,
            "actual_count": entity.actual_question_count,
            "created_at": _now_iso(entity.created_at),
            "updated_at": _now_iso(entity.updated_at),
            "completed_at": _now_iso(entity.completed_at) if entity.completed_at else None,
            "questions": questions_view,
            "progress": progress,
            "reviewed": reviewed,
            "review": self._public_review(review) if reviewed else None,
            "archive": self._public_archive(entity, archive) if archive.get("status") == "success" else None,
            "archive_error": archive.get("error", "") if archive.get("status") == "failed" else "",
        }
        return view

    @staticmethod
    def _public_review(review: dict[str, Any]) -> dict[str, Any]:
        return {
            "round_id": review.get("round_id", ""),
            "review_markdown": review.get("review_markdown", ""),
            "summary": review.get("summary", {}),
            "questions": review.get("questions", []),
            "voided": review.get("voided", []),
            "retry_candidates": review.get("retry_candidates", []),
        }

    @staticmethod
    def artifact_url(round_id: str, name: str) -> str:
        return f"{ARTIFACT_URL_PREFIX}/{round_id}/artifacts/{name}"

    def _public_archive(self, entity: IctRound, archive: dict[str, Any]) -> dict[str, Any]:
        return {
            "status": "success",
            "round_id": archive.get("round_id", entity.round_id),
            "archived_at": archive.get("archived_at", ""),
            "score_sha256": archive.get("score_sha256", ""),
            "artifacts": [
                {
                    "name": "score.md",
                    "url": self.artifact_url(entity.round_id, "score.md"),
                    "sha256": archive.get("score_sha256", ""),
                },
                {
                    "name": "index.csv",
                    "url": self.artifact_url(entity.round_id, "index.csv"),
                },
            ],
        }

    def questions_sheet(self, view: dict[str, Any]) -> str:
        """把公开视图里的本轮题目渲染成可直接展示的题面（只含公开字段）。"""
        mode_label = MODE_LABELS.get(view.get("mode", ""), view.get("mode", ""))
        lines: list[str] = []
        for question in view.get("questions", []):
            if question.get("voided"):
                continue
            display_no = question["display_no"]
            lang_label = "SQLite SQL" if question.get("language") == "sql" else "Python"
            lines.append(
                f"### 第 {display_no} 题 · {question['question_id']} {question.get('title', '')}"
                f"（{question.get('direction', '')} · {lang_label}）"
            )
            lines.append("")
            lines.append(question.get("prompt", ""))
            lines.append("")
            lines.append(f"```{question.get('language', 'python')}")
            lines.append(question.get("code", ""))
            lines.append("```")
            lines.append("")
            for option in question.get("options", []):
                lines.append(f"- {option['key']} `{option['text']}`")
            lines.append("")
        header = (
            f"本轮为{mode_label}，共 {view.get('actual_count', 0)} 题（均为四选一；"
            "题面里的输入是固定的，不需要运行环境，手推即可）。"
        )
        return header + "\n\n" + "\n".join(lines).strip()

    def cleanup_deleted_rounds(self, items: list[dict[str, Any]]) -> None:
        """会话删除提交后的安全磁盘清理：持 .code-tracing.lock 删除轮次目录并原子更新 index.csv。"""
        configured_root = resolve_ict_data_root()
        grouped: dict[Path, list[str]] = {}
        for item in items or []:
            round_id = str(item.get("round_id") or "")
            owner_hash = str(item.get("owner_hash") or "")
            raw_root = str(item.get("data_root") or "")
            if not (ROUND_ID_PATTERN.fullmatch(round_id) and re.fullmatch(r"[0-9a-f]{16,64}", owner_hash)):
                logger.warning("跳过非法 ICT 轮次清理元数据 round_id=%s", round_id)
                continue
            expected_owner_root = (configured_root / owner_hash).resolve()
            owner_root = Path(raw_root).resolve() if raw_root else expected_owner_root
            try:
                inside = os.path.commonpath([str(configured_root), str(owner_root)]) == str(configured_root)
            except ValueError:
                inside = False
            if not inside or owner_root != expected_owner_root:
                logger.warning("跳过越界 ICT 轮次清理路径 round_id=%s", round_id)
                continue
            if not owner_root.is_dir():
                continue
            grouped.setdefault(owner_root, []).append(round_id)

        for owner_root, round_ids in grouped.items():
            deleted_set = set(round_ids)
            try:
                with _ict_archive_lock(owner_root):
                    rounds_root = (owner_root / "rounds").resolve()
                    for round_id in round_ids:
                        round_dir = (rounds_root / round_id).resolve()
                        try:
                            inside_rounds = (
                                os.path.commonpath([str(rounds_root), str(round_dir)]) == str(rounds_root)
                                and round_dir.parent == rounds_root
                            )
                        except ValueError:
                            inside_rounds = False
                        if not inside_rounds:
                            logger.warning("跳过越界 ICT 轮次目录 round_id=%s", round_id)
                            continue
                        shutil.rmtree(round_dir, ignore_errors=True)

                    index_path = owner_root / "index.csv"
                    if index_path.is_file():
                        raw_bytes = index_path.read_bytes()
                        has_bom = raw_bytes.startswith(b"\xef\xbb\xbf")
                        text = raw_bytes.decode("utf-8-sig")
                        reader = csv.reader(io.StringIO(text, newline=""))
                        header = next(reader, None)
                        if header and header[0].strip() == "round_id":
                            data_rows = [row for row in reader if row]
                            kept_rows = [row for row in data_rows if row[0].strip() not in deleted_set]
                            if len(kept_rows) != len(data_rows):
                                newline = "\r\n" if "\r\n" in text else "\n"
                                buf = io.StringIO(newline="")
                                writer = csv.writer(buf, lineterminator=newline)
                                writer.writerow(header)
                                writer.writerows(kept_rows)
                                encoding = "utf-8-sig" if has_bom else "utf-8"
                                temp_path: Path | None = None
                                try:
                                    with NamedTemporaryFile(
                                        mode="w",
                                        encoding=encoding,
                                        newline="",
                                        dir=index_path.parent,
                                        delete=False,
                                    ) as stream:
                                        temp_path = Path(stream.name)
                                        stream.write(buf.getvalue())
                                        stream.flush()
                                        os.fsync(stream.fileno())
                                    temp_path.replace(index_path)
                                finally:
                                    if temp_path is not None:
                                        temp_path.unlink(missing_ok=True)
            except Exception as exc:  # noqa: BLE001 单个磁盘清理失败只记告警
                logger.warning("清理 ICT 轮次磁盘产物失败 rounds=%s: %s", round_ids, exc)