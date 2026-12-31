"""重排的候选池截断与 top_k 解耦（评测发现 → 修复 → 用例钉住）。

**发现来源**：跑检索深度消融时，`hybrid_listwise` 在 `limit=10` 这一档的
延迟从 718ms 骤降到 1.6ms，MRR 反而回落。查代码确认不是评测问题：

```python
candidates = self._limit_candidates(docs)   # docs[:llm_rerank_max_docs]，默认 docs[:10]
if len(candidates) <= top_k:                 # top_k=10 时 10 <= 10 成立
    return candidates[:top_k]                # 直接返回，一次 LLM 调用都不发
```

也就是说 **`top_k >= llm_rerank_max_docs` 时 listwise 重排完全失效**，
调用方拿回的是"合并后的前 N 条"（向量优先序），而不会有任何报错、
日志或降级标记——它是静默的。两份独立评测数据（qwen3.7-flash 与
glm-5.3-flash）里 `limit=10` 档的 MRR 同为 0.744，正是这道短路的指纹。

**修复（2026-11-12）**：候选池上限与 `top_k` 解耦——只要有 ≥2 篇候选就
真的重排（返回集合可能不变，但顺序本身有价值），`top_k` 只决定返回几条；
`_rerank_docs` / `_rerank_docs_untimed` 的早退同步收紧为"≤1 篇没有顺序
可言"。唯一跳过重排的情形只剩 ≤1 篇。

第二处"失效不报错"也在此一并钉住：模型返回空数组 `[]` 能被 json.loads
成功解析，旧代码走"按原召回顺序补齐"分支却仍把 `score_source` 写成
`llm_listwise`，等于完全没重排但从外部看不出来。现在补齐的位置如实标记
`rerank_fallback_order`，与模型真正排出的 `llm_listwise` 区分开。

注意：修复只应改变顺序类指标（MRR / nDCG），Recall@k 不变——
返回的还是同一个候选集合。
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from langchain_core.documents import Document

from app.core.config import settings
from app.services.document_index_service import DocumentIndexService


def _docs(count: int) -> list[Document]:
    return [Document(page_content=f"候选文档 {i}") for i in range(count)]


@pytest.fixture()
def spy_llm(monkeypatch):
    """把 build_chat_llm 换成会被记录调用的替身，返回内容可按用例改写。

    `_rerank_with_listwise` 在函数体内 `from app.core.llm_factory import build_chat_llm`，
    所以补丁要打在模块属性上，函数内那次导入才会拿到替身。

    默认返回 `[3, 1, 0, 2]`——故意与候选原序不同，才能区分"重排生效"与"原序透传"。
    """

    class _Spy:
        def __init__(self):
            self.calls: list[str] = []
            self.content = "[3, 1, 0, 2]"

        def invoke(self, prompt: str):
            self.calls.append(prompt)
            return SimpleNamespace(content=self.content)

    spy = _Spy()
    monkeypatch.setattr("app.core.llm_factory.build_chat_llm", lambda **_: spy)
    return spy


def test_listwise_reranks_even_when_top_k_reaches_candidate_cap(spy_llm):
    """top_k == llm_rerank_max_docs 时必须重排——修复前这里是静默短路。"""
    service = DocumentIndexService()
    cap = settings.llm_rerank_max_docs
    assert cap == 10, "本用例的前提是候选池上限为 10"

    docs = _docs(15)
    spy_llm.content = "[9, 3, 1, 0, 2, 4, 5, 6, 7, 8]"
    ranked = service._rerank_with_listwise("任意问题", docs, top_k=cap)

    assert len(spy_llm.calls) == 1, "top_k 达到候选池上限也必须真的重排"
    assert len(ranked) == cap
    # 集合不变（同一批候选），但顺序由模型决定，不再是合并优先序
    assert {d.page_content for d in ranked} == {d.page_content for d in docs[:cap]}
    assert ranked[0].page_content == "候选文档 9"
    assert all(d.metadata.get("score_source") == "llm_listwise" for d in ranked)


def test_full_path_reranks_at_limit_10(spy_llm, monkeypatch):
    """从 `_rerank_docs` 入口走完整链路：评测出事的 limit=10 档必须发 LLM。

    旧代码在入口（len(docs) <= top_k）与 listwise 层（len(candidates) <= top_k）
    有两道等效闸门，只修一层仍会漏，这里两道一起钉住。
    """
    monkeypatch.setattr(settings, "rerank_strategy", "listwise")
    service = DocumentIndexService()
    ranked = service._rerank_docs("任意问题", _docs(15), top_k=10)

    assert len(spy_llm.calls) == 1
    assert len(ranked) == 10
    assert ranked[0].page_content == "候选文档 3"


def test_listwise_runs_when_top_k_below_candidate_cap(spy_llm):
    """top_k < 上限时照常重排——与短路场景构成对照。"""
    service = DocumentIndexService()
    docs = _docs(15)
    ranked = service._rerank_with_listwise("任意问题", docs, top_k=4)

    assert len(spy_llm.calls) == 1
    assert all(d.metadata.get("score_source") == "llm_listwise" for d in ranked)


def test_candidate_pool_is_truncated_before_rerank(spy_llm):
    """进 LLM 的候选数被 llm_rerank_max_docs 截断，而不是全部 15 篇。"""
    service = DocumentIndexService()
    docs = _docs(15)
    service._rerank_with_listwise("任意问题", docs, top_k=4)

    prompt = spy_llm.calls[0]
    assert f"[{settings.llm_rerank_max_docs - 1}]" in prompt
    assert f"[{settings.llm_rerank_max_docs}]" not in prompt


def test_rerank_docs_reranks_even_when_docs_fit_top_k(spy_llm, monkeypatch):
    """外层早退已从"候选数不超过 top_k"收紧到"≤1 篇"。"""
    monkeypatch.setattr(settings, "rerank_strategy", "listwise")
    service = DocumentIndexService()
    ranked = service._rerank_docs("任意问题", _docs(4), top_k=4)

    assert len(spy_llm.calls) == 1
    assert len(ranked) == 4


def test_rerank_docs_skips_llm_only_for_single_doc(spy_llm):
    """唯一允许跳过重排的情形：≤1 篇没有"顺序"可言。"""
    service = DocumentIndexService()
    ranked = service._rerank_docs("任意问题", _docs(1), top_k=4)

    assert spy_llm.calls == []
    assert len(ranked) == 1


def test_empty_llm_output_is_marked_as_fallback_order(spy_llm):
    """模型返回空数组：能解析成功但语义是"一篇都不相关"，等于没重排。

    修复前这里统一打 `llm_listwise`，静默不重排从外部完全看不出来。
    """
    service = DocumentIndexService()
    spy_llm.content = "[]"
    docs = _docs(15)
    ranked = service._rerank_with_listwise("任意问题", docs, top_k=4)

    assert [d.page_content for d in ranked] == [d.page_content for d in docs[:4]]
    assert all(d.metadata.get("score_source") == "rerank_fallback_order" for d in ranked)


def test_fill_positions_are_marked_separately_from_llm_ranking(spy_llm):
    """模型只排出一部分编号时，补齐的位置单独标记，不冒充模型排序。"""
    service = DocumentIndexService()
    spy_llm.content = "[2, 0]"
    docs = _docs(15)
    ranked = service._rerank_with_listwise("任意问题", docs, top_k=4)

    assert [d.page_content for d in ranked] == [
        "候选文档 2", "候选文档 0", "候选文档 1", "候选文档 3",
    ]
    assert [d.metadata["score_source"] for d in ranked] == [
        "llm_listwise", "llm_listwise", "rerank_fallback_order", "rerank_fallback_order",
    ]


def test_dashscope_rerank_sends_full_chunk_text_and_marks_source(monkeypatch):
    """默认策略 dashscope（qwen3.7-text-rerank）必须发送完整分片（不截断 300 字）并标明来源。"""
    import sys

    captured = []

    def fake_call(**kwargs):
        captured.append(kwargs)
        return SimpleNamespace(
            status_code=200,
            output={
                "results": [
                    {"index": 2, "relevance_score": 0.92},
                    {"index": 0, "relevance_score": 0.71},
                ]
            },
        )

    fake_dashscope = SimpleNamespace(TextReRank=SimpleNamespace(call=fake_call))
    monkeypatch.setitem(sys.modules, "dashscope", fake_dashscope)
    monkeypatch.setattr(settings, "rerank_strategy", "dashscope")

    long_docs = [
        Document(page_content=f"前300字{'a' * 320}后半段答案-{i}")
        for i in range(4)
    ]
    service = DocumentIndexService()
    service._rerank_with_bge = lambda q, d: None
    ranked = service._rerank_docs("找答案", long_docs, top_k=3)

    assert len(captured) == 1
    assert captured[0]["model"] == settings.rerank_model
    # 严禁截断到 300 字
    assert all("后半段答案-" in text for text in captured[0]["documents"])
    assert [d.page_content[-1] for d in ranked] == ["2", "0", "1"]
    assert [d.metadata["score_source"] for d in ranked] == [
        "dashscope_rerank",
        "dashscope_rerank",
        "rerank_fallback_order",
    ]
    assert ranked[0].metadata["score"] == pytest.approx(0.92)


def test_dashscope_rerank_error_falls_back_to_rrf(monkeypatch):
    """DashScope TextReRank 返回非 200 时自动降级 RRF，不抛异常。"""
    import sys

    def fake_call(**kwargs):
        return SimpleNamespace(status_code=503, code="ServiceUnavailable", message="busy", output=None)

    fake_dashscope = SimpleNamespace(TextReRank=SimpleNamespace(call=fake_call))
    monkeypatch.setitem(sys.modules, "dashscope", fake_dashscope)
    monkeypatch.setattr(settings, "rerank_strategy", "dashscope")

    docs = _docs(5)
    service = DocumentIndexService()
    service._rerank_with_bge = lambda q, d: None
    ranked = service._rerank_docs("问题", docs, top_k=3, lists=[docs])

    assert len(ranked) == 3
    assert all(d.metadata.get("score_source") == "rrf" for d in ranked)
