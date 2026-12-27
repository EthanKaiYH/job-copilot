"""RCC 测试公共工具：临时 SQLite、真实资源夹具、fake 内部模型。"""

from __future__ import annotations

import json
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from sqlalchemy import create_engine
from sqlalchemy.orm import scoped_session, sessionmaker

import app.repositories  # noqa: F401 确保 RccRound 注册进 Base.metadata
from app.repositories.conversation_repository import Conversation, ConversationRepository  # noqa: F401
from app.repositories.mysql_base import Base, DatabaseManager
from app.utils import ResourceUtils

REAL_RESOURCES = str(Path(__file__).resolve().parents[1] / "resources")


class FakeRccLLM:
    """按 kind 返回固定 JSON 的假内部模型；不访问网络、不读 .env。"""

    def __init__(self) -> None:
        self.calls: list[dict[str, str]] = []
        self.fail_kinds: dict[str, int] = {}
        self.clarify_reply = "面试官回答：按已确认的规则处理。"
        self.clarify_calls = 0
        self.mech_calls = 0
        self.pressure_questions: list[str | None] = ["如果同一模块被重复提交，状态应该怎样变化？"]
        self.card = default_card()
        self.handoff = default_handoff()
        self.score = default_score()
        self.mechanism_review = default_mechanism_review()
        self.mvp = default_mvp()

    def fail_next(self, kind: str, times: int = 1) -> None:
        self.fail_kinds[kind] = self.fail_kinds.get(kind, 0) + times

    def __call__(self, kind: str, system_prompt: str, user_prompt: str) -> str:
        self.calls.append({"kind": kind, "system": system_prompt, "user": user_prompt})
        remaining = self.fail_kinds.get(kind, 0)
        if remaining > 0:
            self.fail_kinds[kind] = remaining - 1
            raise RuntimeError("fake llm failure")
        if kind == "card":
            return json.dumps(self.card, ensure_ascii=False)
        if kind == "clarify_reply":
            self.clarify_calls += 1
            return json.dumps({"reply": self.clarify_reply}, ensure_ascii=False)
        if kind == "mechanism_followup":
            self.mech_calls += 1
            idx = min(self.mech_calls - 1, len(self.pressure_questions) - 1)
            question = self.pressure_questions[idx] if self.pressure_questions else None
            return json.dumps(
                {"module": f"模块{self.mech_calls}", "pressure_question": question},
                ensure_ascii=False,
            )
        if kind == "handoff_draft":
            return json.dumps(self.handoff, ensure_ascii=False)
        if kind == "score":
            return json.dumps(self.score, ensure_ascii=False)
        if kind == "mechanism_review":
            return json.dumps(self.mechanism_review, ensure_ascii=False)
        if kind == "mvp":
            return json.dumps(self.mvp, ensure_ascii=False)
        raise AssertionError(f"unexpected llm kind: {kind}")

    def kinds(self) -> list[str]:
        return [call["kind"] for call in self.calls]

    def calls_of(self, kind: str) -> list[dict[str, str]]:
        return [call for call in self.calls if call["kind"] == kind]


def default_card() -> dict[str, Any]:
    return {
        "domain": "校园闲置教材流转",
        "opening": (
            "我们想做一个校园二手书流转的小工具，让学生可以发布闲置教材。"
            "买家可以先表达购买意向，卖家再确认交易时间和地点。"
            "目前还没有想好取消、超时和评价该怎么处理，你先帮我梳理一下需求。"
        ),
        "roles": ["卖家", "买家"],
        "core_flow": "卖家发布教材 → 买家表达购买意向 → 卖家确认交易",
        "ambiguities": [
            {
                "topic": "购买意向是否唯一",
                "answer": "同一本教材在同一时间只允许一个已确认买家，其余意向显示为排队。",
                "priority": 1,
            },
            {
                "topic": "取消与超时",
                "answer": "买家可在卖家确认前随时取消；卖家确认后 30 分钟未完成交接自动释放。",
                "priority": 2,
            },
            {
                "topic": "评价规则",
                "answer": "首版不做评价，只记录交易完成状态。",
                "priority": 3,
            },
        ],
        "exceptions": "卖家确认后买家取消需要回到排队队列；教材被下架时关闭所有未完成意向。",
        "acceptable_simplifications": "首版不做在线支付与站内聊天。",
        "acceptance": "发布教材后列表可见；买家意向可提交；卖家确认后完成状态可追溯；超时自动释放。",
        "answer_boundaries": "只回答候选人问到的事实；未定义的规则回答尚未确定，不临时补充。",
    }


def default_handoff() -> dict[str, Any]:
    return {
        "facts": ["学生可以发布闲置教材", "买家表达购买意向，卖家确认交易"],
        "roles": [
            {"id": "role-seller", "confirmed": True, "note": "卖家：" + "发布闲置教材"},
            {"id": "role-buyer", "confirmed": True, "note": "买家：表达购买意向"},
        ],
        "must_have": [
            {
                "id": "mh-1",
                "text": "卖家发布闲置教材",
                "acceptance": "发布成功后教材出现在列表",
                "source": "interviewer_explicit",
            },
            {
                "id": "mh-2",
                "text": "卖家确认交易",
                "acceptance": "确认后交易状态可追溯",
                "source": "interviewer_explicit",
            },
        ],
        "non_goals": ["在线支付"],
        "candidate_suggestions": ["增加评价（候选人建议，未经面试官确认）"],
        "open_questions": [],
        "assumptions": [{"text": "单校区内面对面交易", "risk": "medium"}],
        "demo_flows": [
            {
                "id": "demo-1",
                "steps": ["卖家发布教材", "买家提交购买意向", "卖家确认交易"],
                "confirmed": True,
            }
        ],
        "conditional_note": "按已确认范围执行；候选人建议不构成执行要求。",
        "budget": {
            "recommended_tier": "60min",
            "estimate_low_min": 45,
            "estimate_high_min": 90,
            "estimate_basis": "3 个页面与 2 条状态流转估算",
            "risk": "评价与支付未纳入首版",
            "suggested_keep_ids": ["mh-1", "mh-2"],
            "suggested_defer_ids": [],
            "handoff_status": "ready",
        },
    }


def default_score(total: int = 88) -> dict[str, Any]:
    # 六维分数之和默认 88（满分 100）
    return {
        "dimensions": {
            "角色与场景": {"score": 13, "evidence": "用户询问了卖家与买家的角色边界"},
            "核心流程": {"score": 22, "evidence": "用户复述了发布→意向→确认主流程"},
            "规则与异常": {"score": 22, "evidence": "用户追问了取消与超时规则"},
            "优先级与边界": {"score": 13, "evidence": "用户确认首版不做评价与支付"},
            "需求复述": {"score": 13, "evidence": "复述覆盖了已确认规则"},
            "提问效率": {"score": 5, "evidence": "提问集中且重复少"},
        },
        "summary": "澄清覆盖主要歧义，复述结构清晰。",
    }


def default_mechanism_review() -> dict[str, Any]:
    return {
        "evaluations": [
            {
                "index": 0,
                "complete": True,
                "first_answer_reasonable": True,
                "selection_reason": "主流程核心模块",
                "gap": "未说明重复确认的幂等保护",
            }
        ],
        "identified_core_modules": 1,
        "confirmed_core_modules": 1,
        "summary": "机制讲述完整，压力追问首答合理。",
    }


def default_mvp() -> dict[str, Any]:
    return {
        "scope_decision": "仅覆盖已确认的 mh-1 与 mh-2，不包含候选人建议。",
        "must_have_mapping": [
            {
                "id": "mh-1",
                "minimal_implementation": "发布表单写入教材表",
                "effort": "人工约 0.5 人日；AI 端到端约 10 分钟（假设，互不换算）",
            },
            {
                "id": "mh-2",
                "minimal_implementation": "卖家确认更新交易状态",
                "effort": "人工约 0.5 人日；AI 端到端约 10 分钟（假设，互不换算）",
            },
        ],
        "explicit_non_goals": ["在线支付", "站内聊天"],
        "time_tier_compression": "60min 档：只保留发布与确认主流程。",
        "gaps": [
            {
                "dimension": "异常释放",
                "candidate": "提到需要超时释放",
                "reference": "用最小定时任务演示释放",
            }
        ],
        "assumptions_note": "以上为参考方案假设，非面试官确认，不能作为正式交接依据。",
    }


class RccTestEnv:
    """每个测试独立的临时 DB + 资源 + 数据根。"""

    def __init__(self, tmp_path: Path) -> None:
        self.tmp_path = tmp_path
        self.data_root = tmp_path / "rcc-data"
        self.engine = create_engine(
            f"sqlite:///{tmp_path / 'rcc_test.db'}",
            future=True,
            connect_args={"check_same_thread": False, "timeout": 30},
        )
        Base.metadata.create_all(bind=self.engine)
        self.factory = scoped_session(
            sessionmaker(bind=self.engine, autoflush=False, autocommit=False, expire_on_commit=False)
        )
        self._saved_dm: dict[str, Any] = {}
        self._saved_resources = ResourceUtils._RESOURCE_PATH

    def install(self) -> None:
        ResourceUtils.init(REAL_RESOURCES)
        for name in ("get_session", "ensure_tables", "remove_session"):
            self._saved_dm[name] = DatabaseManager.__dict__[name]
        DatabaseManager.get_session = classmethod(lambda cls: self.factory())
        DatabaseManager.ensure_tables = classmethod(lambda cls: None)
        DatabaseManager.remove_session = classmethod(lambda cls: self.factory.remove())

    def close(self) -> None:
        self.factory.remove()
        for name, value in self._saved_dm.items():
            setattr(DatabaseManager, name, value)
        ResourceUtils._RESOURCE_PATH = self._saved_resources
        self.engine.dispose()

    def create_conversation(self, owner_key: str = "v_alice", cid: str | None = None) -> str:
        cid = cid or f"conv_{uuid.uuid4().hex[:12]}"
        now = datetime.now()
        session = self.factory()
        try:
            session.add(
                Conversation(
                    conversation_id=cid,
                    title="RCC 测试会话",
                    mode="agent",
                    message_count=0,
                    last_message_preview="",
                    context_summary="",
                    summarized_until_id=0,
                    created_at=now,
                    updated_at=now,
                    owner_key=owner_key,
                )
            )
            session.commit()
        finally:
            session.close()
        return cid

    def round_row(self, round_id: str):
        session = self.factory()
        try:
            from app.repositories.rcc_round_repository import RccRoundRepository

            return RccRoundRepository().get_by_round_id(session, round_id, lock=False)
        finally:
            session.close()


def make_service(env: RccTestEnv, llm: FakeRccLLM | None = None, validator_runner=None):
    from app.services.rcc_training_service import RccTrainingService

    llm = llm or FakeRccLLM()
    return (
        RccTrainingService(
            data_root=str(env.data_root),
            llm_caller=llm,
            validator_runner=validator_runner,
        ),
        llm,
    )


def get_round_dir(env: RccTestEnv, round_id: str) -> Path:
    row = env.round_row(round_id)
    return Path(row.data_root) / row.round_relpath