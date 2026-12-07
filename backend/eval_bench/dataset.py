"""评测集：语料、查询、以及 span-based 相关性标注的构造。

## 标注口径

每条查询带一组**答案片段**（`answers`）。一个分片是相关的，当且仅当它的
正文里出现了其中任意一个片段：

    relevant(chunk) ⟺ ∃ a ∈ answers, a ⊆ chunk.text

这样标注有三个好处，也是选它而不选"人工给每个分片打 0~3 分"的原因：

1. **客观**：标注由语料内容决定，不依赖标注者的主观判断，换个时间跑
   结果一样；
2. **重切分不失效**：改 `CHUNK_SIZE` 重做消融实验时，标注跟着文本走，
   不需要重新标一遍——这是能跑 chunk_size 消融的前提；
3. **与生成阶段的诉求一致**：RAG 里真正重要的是"答案所在的那一片有没有
   进上下文"，而不是"分片的相关性分数排得漂不漂亮"。

代价是只有二元相关（有/无），没有强弱分档。所以 nDCG 用二元增益，
并且我们不声称能区分"强相关"与"弱相关"。这是本评测集明确的局限。

## 构造纪律

答案片段必须是**足够长的、唯一的**字符串。像 "2024 年" 这种片段会命中
一堆无关分片，把标注稀释成噪声。`self_check()` 把这个纪律变成可执行的
检查：片段命中 0 个分片 = 标注写错了（答案根本不在语料里），
命中过多分片 = 片段不够独特。每次跑评测前先过这一关。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

from app.services.document_index_service import DocumentIndexService

# 命中超过这个数量的分片就认为片段不够独特，需要改写。
# 取 3 而不是 1：切分有 120 字重叠，一个跨边界的句子本来就该落在两个分片里。
MAX_CHUNKS_PER_ANSWER = 3


@dataclass
class EvalDocument:
    stem: str
    name: str  # 展示名，进索引前缀
    text: str


@dataclass
class EvalQuery:
    qid: str
    query: str
    answers: list[str]
    category: str = "未分类"
    # 查询的措辞风格，这是本评测集最重要的一个自变量：
    #   lexical  —— 查询词与文档措辞高度重合（"候选人用过哪些消息队列"→ 文档里就有"消息队列"）
    #   semantic —— 换了说法、几乎没有共同词（"他做过高峰期的流量治理吗"→ 文档写的是"大促限流"）
    # 只看总体均值会把两者的差异平均掉，那正是"BM25 和向量差不多"这种
    # 误导性结论的来源。分风格报告才能看出两路召回各自的适用面。
    style: str = "unspecified"
    focus: str = ""  # 该问题主要指向哪份文档，仅用于错误分析
    note: str = ""


@dataclass
class EvalChunk:
    chunk_id: str
    doc_stem: str
    index: int
    text: str

    @property
    def indexed_text(self) -> str:
        """进索引的正文：与 DocumentIndexService._build_index_text 保持一致。"""
        return f"文件名：{self.name}\n{self.text}" if self.name else self.text

    name: str = ""


@dataclass
class EvalDataset:
    documents: list[EvalDocument]
    queries: list[EvalQuery]
    chunks: list[EvalChunk] = field(default_factory=list)
    # chunk_id → 命中的答案片段，便于报告里展示"命中理由"
    hit_spans: dict[str, list[str]] = field(default_factory=dict)

    # ------------------------------------------------------------------
    @classmethod
    def load(cls, root: Path) -> EvalDataset:
        documents = _load_documents(root / "corpus")
        queries = _load_queries(root / "queries.jsonl")
        dataset = cls(documents=documents, queries=queries)
        dataset.build_chunks()
        return dataset

    def build_chunks(self) -> None:
        """用**生产同款**切分器切分，保证评测对象就是线上跑的东西。"""
        service = DocumentIndexService()
        chunks: list[EvalChunk] = []
        for document in self.documents:
            for index, piece in enumerate(service._chunk_text(document.text)):
                chunk = EvalChunk(
                    chunk_id=f"{document.stem}#{index}",
                    doc_stem=document.stem,
                    index=index,
                    text=piece,
                )
                chunk.name = document.name
                chunks.append(chunk)
        self.chunks = chunks
        self.hit_spans = self._resolve_spans()

    def _resolve_spans(self) -> dict[str, list[str]]:
        """每个分片命中的答案片段，反过来也用于自检。"""
        mapping: dict[str, list[str]] = {}
        for chunk in self.chunks:
            hits = [span for query in self.queries for span in query.answers if span in chunk.text]
            if hits:
                # 去重但保持出现顺序，同一个片段可能被多条 query 共用
                seen: list[str] = []
                for span in hits:
                    if span not in seen:
                        seen.append(span)
                mapping[chunk.chunk_id] = seen
        return mapping

    # ------------------------------------------------------------------
    def relevant_for(self, query: EvalQuery) -> list[str]:
        """该查询的全部相关分片 id（唯一真相来源，别处不要再实现一遍）。"""
        return [
            chunk.chunk_id
            for chunk in self.chunks
            if any(span in chunk.text for span in query.answers)
        ]

    def doc_of(self, chunk_id: str) -> str:
        return chunk_id.split("#", 1)[0]

    # ------------------------------------------------------------------
    def self_check(self) -> dict:
        """标注自检：片段必须命中分片，且不该命中太多。

        返回结构直接供命令行打印，不抛异常——自检发现的问题需要人看一眼
        再决定改标注还是改语料，中途崩掉反而丢掉了整份诊断信息。
        """
        span_counts: dict[str, int] = {}
        for chunk in self.chunks:
            for query in self.queries:
                for span in query.answers:
                    if span in chunk.text:
                        span_counts[span] = span_counts.get(span, 0) + 1

        missing: list[dict] = []
        ambiguous: list[dict] = []
        no_relevant: list[dict] = []
        for query in self.queries:
            counts = [span_counts.get(span, 0) for span in query.answers]
            if any(count == 0 for count in counts):
                missing.append({
                    "qid": query.qid,
                    "query": query.query,
                    "spans": [span for span, count in zip(query.answers, counts) if count == 0],
                })
            if any(count > MAX_CHUNKS_PER_ANSWER for count in counts):
                ambiguous.append({
                    "qid": query.qid,
                    "query": query.query,
                    "spans": [
                        f"{span}（命中 {count} 片）"
                        for span, count in zip(query.answers, counts)
                        if count > MAX_CHUNKS_PER_ANSWER
                    ],
                })
            if not any(count > 0 for count in counts):
                no_relevant.append({"qid": query.qid, "query": query.query})

        covered = {self.doc_of(cid) for cid in self.hit_spans}
        return {
            "documents": len(self.documents),
            "chunks": len(self.chunks),
            "queries": len(self.queries),
            "chunks_with_label": len(self.hit_spans),
            "documents_with_label": len(covered),
            "span_missing": missing,
            "span_ambiguous": ambiguous,
            "query_without_relevant": no_relevant,
            "ok": not missing and not ambiguous and not no_relevant,
        }


# ----------------------------------------------------------------------
def _load_documents(corpus_dir: Path) -> list[EvalDocument]:
    if not corpus_dir.is_dir():
        raise FileNotFoundError(f"语料目录不存在：{corpus_dir}")
    documents: list[EvalDocument] = []
    for path in sorted(corpus_dir.glob("*.txt")):
        text = path.read_text(encoding="utf-8").strip()
        if not text:
            continue
        # 首行若形如 `# 展示名`，取它当文件名注入索引；否则用文件名
        name = path.stem
        lines = text.splitlines()
        if lines and lines[0].startswith("# "):
            name = lines[0][2:].strip()
            text = "\n".join(lines[1:]).strip()
        documents.append(EvalDocument(stem=path.stem, name=name, text=text))
    if not documents:
        raise ValueError(f"语料目录里没有 .txt 文档：{corpus_dir}")
    return documents


def _load_queries(path: Path) -> list[EvalQuery]:
    if not path.is_file():
        raise FileNotFoundError(f"标注文件不存在：{path}")
    queries: list[EvalQuery] = []
    seen: set[str] = set()
    for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        line = line.strip()
        if not line or line.startswith("//"):
            continue
        try:
            raw = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ValueError(f"{path.name} 第 {lineno} 行不是合法 JSON：{exc}") from exc
        qid = str(raw.get("id") or "").strip()
        if not qid:
            raise ValueError(f"{path.name} 第 {lineno} 行缺少 id")
        if qid in seen:
            raise ValueError(f"{path.name} 第 {lineno} 行 id 重复：{qid}")
        seen.add(qid)
        answers = [str(item).strip() for item in (raw.get("answers") or []) if str(item).strip()]
        if not answers:
            raise ValueError(f"{path.name} 第 {lineno} 行（{qid}）没有 answers，无法标注相关性")
        queries.append(EvalQuery(
            qid=qid,
            query=str(raw.get("query") or "").strip(),
            answers=answers,
            category=str(raw.get("category") or "未分类").strip(),
            style=str(raw.get("style") or "unspecified").strip(),
            focus=str(raw.get("focus") or "").strip(),
            note=str(raw.get("note") or "").strip(),
        ))
    if not queries:
        raise ValueError(f"标注文件里没有查询：{path}")
    return queries
