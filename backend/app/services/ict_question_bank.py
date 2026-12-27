"""业务代码推演（ICT）结构化题库：解析、校验与公开/私有分离。

上游冻结来源（见 ``backend/resources/skills/README.md``）：
https://github.com/EthanKaiYH/agent-interview-toolkit
提交 ``68900b4c7fa579d20db2a31ca890acec8f1a119a`` 的
``skills/interview-code-tracing/references/question-bank.md``。

设计要点：
- 直接解析上游 Markdown，不另造题目；每道题记录在源文件里的起止行号，
  可回溯到上游位置。
- ``public_dict()`` 只含题面 / 代码 / 选项 / 元信息，**不含**正解、判题卡、
  关键步骤、业务含义和提示；这些只在 ``private_dict()``，由 Service 按阶段
  决定是否返回，避免整张判题卡随公开状态泄漏。
- ``snapshot()`` 在开局时生成不可变题目快照，后续 vendor 更新题库也不影响
  已开局轮次的判题依据。
- 加载时校验：题号唯一、必填字段完整、选择题只有一个正确选项（正确字母必须
  落在选项集合里）、SQL 多行结果必须带 ORDER BY 判题依据、方向索引与题目
  双向一致。
"""

from __future__ import annotations

import hashlib
import os
import re
from dataclasses import dataclass, field
from typing import Any

from app.utils import ResourceUtils

ICT_SKILL_NAME = "interview-code-tracing"
ICT_SKILL_RELATIVE_DIR = "skills/interview-code-tracing"
ICT_BANK_RELATIVE_PATH = "skills/interview-code-tracing/references/question-bank.md"
ICT_ARCHIVE_SCRIPT_RELATIVE_PATH = "skills/interview-code-tracing/scripts/archive_round.py"
UPSTREAM_REPO = "https://github.com/EthanKaiYH/agent-interview-toolkit"
UPSTREAM_COMMIT = "68900b4c7fa579d20db2a31ca890acec8f1a119a"
SKILL_VERSION = "1.0.0"

QUESTION_TYPE_SINGLE_CHOICE = "single_choice"
# 上游题库未标注难度；统一记为标准难度，保证"同难度补位"有确定依据。
DEFAULT_DIFFICULTY = "standard"
DIFFICULTY_LABELS = {"standard": "标准（上游题库未分级）"}

OPTION_KEYS = ("A", "B", "C", "D")

# 明确要提示时的一步思路（不泄露答案）。题库判题卡只有"正解 + 一句原因"，
# 没有单独提示文本，这里按语言给通用第一步，避免编造题目相关内容。
HINT_TEXT = {
    "python": "第 1 步：只推第一轮——按输入顺序取出第一个元素，写下每条语句执行后变量的当前值，再继续下一轮。",
    "sql": "第 1 步：按 SQL 逻辑执行顺序（FROM → WHERE → GROUP BY → HAVING → SELECT → ORDER BY）逐行核对第一条输入在每一步的去留。",
}


class QuestionBankError(ValueError):
    """题库格式或内容校验失败。"""


@dataclass(frozen=True)
class IctQuestion:
    question_id: str
    title: str
    direction: str
    language: str  # python | sql
    prompt: str
    code: str
    options: tuple[tuple[str, str], ...]  # ((key, text), ...) 顺序即展示顺序
    answer: str  # 正确选项字母（私有）
    explanation: str  # 判题卡的一句解释（私有）
    source_file: str
    source_start_line: int
    source_end_line: int
    question_type: str = QUESTION_TYPE_SINGLE_CHOICE
    difficulty: str = DEFAULT_DIFFICULTY
    upstream_commit: str = UPSTREAM_COMMIT
    skill_version: str = SKILL_VERSION

    # —— 公开字段 ——
    def option_dicts(self) -> list[dict[str, str]]:
        return [{"key": key, "text": text} for key, text in self.options]

    def answer_text(self) -> str:
        for key, text in self.options:
            if key == self.answer:
                return text
        return ""

    def hint(self) -> str:
        return HINT_TEXT.get(self.language, HINT_TEXT["python"])

    def public_dict(self) -> dict[str, Any]:
        """可展示给用户的公开字段：只有题面、代码、选项与元信息。"""
        return {
            "question_id": self.question_id,
            "title": self.title,
            "direction": self.direction,
            "type": self.question_type,
            "difficulty": self.difficulty,
            "language": self.language,
            "prompt": self.prompt,
            "code": self.code,
            "options": self.option_dicts(),
            "allow_hint": True,
        }

    def private_dict(self) -> dict[str, Any]:
        """仅服务端判题 / 复盘阶段可用的私有字段。"""
        return {
            "answer": self.answer,
            "answer_text": self.answer_text(),
            "explanation": self.explanation,
            "judge_card": f"正解 {self.answer}\n{self.explanation}",
            "judge_rule": {
                "type": self.question_type,
                "correct_option": self.answer,
                "order_matters": self.language == "sql" and "order by" in self.code.lower(),
            },
            "key_steps": [self.explanation],
            "business_meaning": self.explanation,
            "hint": self.hint(),
        }

    def source_dict(self) -> dict[str, Any]:
        return {
            "file": self.source_file,
            "start_line": self.source_start_line,
            "end_line": self.source_end_line,
            "upstream_commit": self.upstream_commit,
            "skill_version": self.skill_version,
        }

    def snapshot(
        self,
        display_no: int,
        *,
        is_replacement: bool = False,
        replacement_for: str = "",
        is_retry_variant: bool = False,
        variant_of: str = "",
    ) -> dict[str, Any]:
        """生成开局快照里的一道题：公开面与私密面在结构上分开存放。"""
        public = self.public_dict()
        public.update(
            {
                "display_no": display_no,
                "is_replacement": is_replacement,
                "replacement_for": replacement_for,
                "is_retry_variant": is_retry_variant,
                "variant_of": variant_of,
            }
        )
        return {
            "question_id": self.question_id,
            "source": self.source_dict(),
            "public": public,
            "private": self.private_dict(),
        }


@dataclass
class IctQuestionBank:
    questions: tuple[IctQuestion, ...]
    directions: dict[str, tuple[str, ...]] = field(default_factory=dict)
    source_file: str = "references/question-bank.md"
    source_sha256: str = ""
    source_path: str = ""

    def __post_init__(self) -> None:
        self._by_id = {question.question_id: question for question in self.questions}

    def get(self, question_id: str) -> IctQuestion | None:
        return self._by_id.get(normalize_question_id(question_id))

    def direction_names(self) -> list[str]:
        return list(self.directions)

    def by_direction(self, direction: str) -> list[IctQuestion]:
        return [self._by_id[qid] for qid in self.directions.get(direction, ()) if qid in self._by_id]

    def variants_for(self, question_id: str) -> list[IctQuestion]:
        """该题的"已校验变式"候选：同一业务方向下的其他内置题。

        上游冻结题库没有单列变式条目；首版只选择题库里已有、可回溯到上游
        判题卡的内置题作为变式来源，不现场生成并执行新代码。
        """
        question = self.get(question_id)
        if question is None:
            return []
        return [item for item in self.by_direction(question.direction) if item.question_id != question.question_id]

    def bank_version(self) -> str:
        return f"{ICT_SKILL_NAME}@{UPSTREAM_COMMIT[:12]} ({SKILL_VERSION})"


def normalize_question_id(raw: str) -> str:
    """把 't1' / 'T01' / '1' 归一成 'T01' 形式；非法输入原样返回。"""
    text = (raw or "").strip()
    match = re.fullmatch(r"([Tt])\s*0*(\d{1,3})", text)
    if match:
        return f"T{int(match.group(2)):02d}"
    if re.fullmatch(r"\d{1,3}", text):
        number = int(text)
        if 1 <= number <= 99:
            return f"T{number:02d}"
    return text.upper()


# ---------------------------------------------------------------------------
# Markdown 解析
# ---------------------------------------------------------------------------

_DIRECTION_ROW = re.compile(r"^\|\s*([^|]+?)\s*\|\s*([^|]+?)\s*\|\s*$")
_DIRECTION_QIDS = re.compile(r"T\d+(?:\s*[、,，/]\s*T\d+)*")
_QUESTION_HEADING = re.compile(r"^##\s+(T\d+)\s+(.+?)\s*$")
_OPTION_LINE = re.compile(r"^-\s+([A-D])\s+`(.*)`\s*$")
_ANSWER_LINE = re.compile(r"^-\s*正解\s*[:：]?\s*([A-D])\s*$")
_CODE_FENCE = re.compile(r"^```([a-zA-Z0-9_+-]*)\s*$")


def _strip_cell(text: str) -> str:
    return text.strip().strip("`").strip()


def _parse_direction_table(lines: list[str]) -> dict[str, tuple[str, ...]]:
    directions: dict[str, tuple[str, ...]] = {}
    in_table = False
    for line in lines:
        stripped = line.strip()
        if stripped == "## 业务方向":
            in_table = True
            continue
        if in_table and stripped.startswith("## "):
            break
        if not in_table or not stripped.startswith("|"):
            continue
        match = _DIRECTION_ROW.match(stripped)
        if not match:
            raise QuestionBankError(f"方向索引行格式无法解析：{stripped!r}")
        name, qid_cell = _strip_cell(match.group(1)), match.group(2).strip()
        if name == "方向" or set(name) <= {"-", ":", " "}:
            continue
        if not _DIRECTION_QIDS.fullmatch(qid_cell):
            raise QuestionBankError(f"方向 {name!r} 的题号列非法：{qid_cell!r}")
        qids = tuple(normalize_question_id(part) for part in re.split(r"[、,，/]", qid_cell) if part.strip())
        if name in directions:
            raise QuestionBankError(f"方向重复：{name!r}")
        directions[name] = qids
    if not directions:
        raise QuestionBankError("题库缺少「业务方向」索引表")
    return directions


def _parse_option_line(line: str) -> tuple[str, str]:
    match = _OPTION_LINE.match(line.strip())
    if not match:
        raise QuestionBankError(f"选项行格式无法解析（应为 - A `内容`）：{line.strip()!r}")
    return match.group(1), match.group(2).strip()


def _parse_question_block(
    qid: str,
    title: str,
    block: list[str],
    start_line: int,
    end_line: int,
    source_file: str,
) -> IctQuestion:
    section = ""
    prompt_lines: list[str] = []
    code_lang = ""
    code_lines: list[str] = []
    option_lines: list[str] = []
    judge_lines: list[str] = []
    inside_code = False
    code_started = False

    for raw in block:
        stripped = raw.strip()
        if not inside_code and stripped.startswith("### "):
            section = stripped[4:].strip()
            continue
        if section == "题面":
            if stripped.startswith("```"):
                if inside_code:
                    inside_code = False
                else:
                    match = _CODE_FENCE.match(stripped)
                    if not match:
                        raise QuestionBankError(f"{qid} 代码围栏格式非法：{stripped!r}")
                    code_lang = match.group(1).lower()
                    inside_code = True
                    code_started = True
                continue
            if inside_code:
                code_lines.append(raw.rstrip("\n"))
                continue
            if not stripped:
                continue
            if stripped.startswith("- "):
                option_lines.append(stripped)
            elif not code_started and not option_lines:
                prompt_lines.append(stripped)
            else:
                raise QuestionBankError(f"{qid} 题面中出现无法归类的内容：{stripped!r}")
        elif section == "判题卡":
            if stripped:
                judge_lines.append(stripped)

    prompt = "\n".join(prompt_lines).strip()
    code = "\n".join(code_lines).rstrip()
    if not prompt:
        raise QuestionBankError(f"{qid} 缺少题面")
    if not code:
        raise QuestionBankError(f"{qid} 缺少代码块")
    language = "python" if code_lang in {"python", "py"} else "sql" if code_lang in {"sql", "sqlite"} else ""
    if not language:
        raise QuestionBankError(f"{qid} 代码块语言不支持：{code_lang!r}")

    options = tuple(_parse_option_line(line) for line in option_lines)
    if len(options) != 4:
        raise QuestionBankError(f"{qid} 选择题必须有 4 个选项，实际 {len(options)} 个")
    keys = tuple(key for key, _ in options)
    if keys != OPTION_KEYS:
        raise QuestionBankError(f"{qid} 选项字母必须依次为 A/B/C/D，实际 {keys}")
    if any(not text for _, text in options):
        raise QuestionBankError(f"{qid} 存在空选项")

    answer = ""
    explanation_lines: list[str] = []
    for line in judge_lines:
        answer_match = _ANSWER_LINE.match(line)
        if answer_match:
            if answer:
                raise QuestionBankError(f"{qid} 出现多个「正解」")
            answer = answer_match.group(1)
        elif line.startswith("- "):
            explanation_lines.append(line[2:].strip())
        else:
            explanation_lines.append(line)
    if not answer:
        raise QuestionBankError(f"{qid} 判题卡缺少「正解」")
    if answer not in keys:
        raise QuestionBankError(f"{qid} 正解 {answer} 不在选项集合 {keys} 中（选择题只能有一个正确选项）")
    explanation = "".join(explanation_lines).strip()
    if not explanation:
        raise QuestionBankError(f"{qid} 判题卡缺少解释")

    if language == "sql":
        # SQL 输出讲究顺序时必须有明确判题依据（ORDER BY）：选项里出现多行结果
        # （形如 [(...), (...)]）却没有任何 ORDER BY 的题不能保证答案唯一。
        multi_row_option = any("), (" in text or "),(" in text for _, text in options)
        if multi_row_option and "order by" not in code.lower():
            raise QuestionBankError(f"{qid} SQL 多行结果缺少 ORDER BY 判题依据")

    return IctQuestion(
        question_id=qid,
        title=title.strip(),
        direction="",
        language=language,
        prompt=prompt,
        code=code,
        options=options,
        answer=answer,
        explanation=explanation,
        source_file=source_file,
        source_start_line=start_line,
        source_end_line=end_line,
    )


def parse_question_bank(text: str, source_file: str = "references/question-bank.md") -> IctQuestionBank:
    lines = text.splitlines()
    direction_index = _parse_direction_table(lines)

    headings: list[tuple[int, str, str]] = []
    for index, line in enumerate(lines):
        match = _QUESTION_HEADING.match(line.strip())
        if match:
            headings.append((index, match.group(1), match.group(2)))

    questions: list[IctQuestion] = []
    seen_ids: set[str] = set()
    for position, (line_index, qid, title) in enumerate(headings):
        end_index = headings[position + 1][0] if position + 1 < len(headings) else len(lines)
        block = lines[line_index + 1 : end_index]
        # 去掉末尾属于下一个 "## " 二级标题（非题号）之前的内容已由 headings 边界覆盖
        if qid in seen_ids:
            raise QuestionBankError(f"题号重复：{qid}")
        seen_ids.add(qid)
        question = _parse_question_block(
            qid,
            title,
            block,
            start_line=line_index + 1,
            end_line=end_index,
            source_file=source_file,
        )
        questions.append(question)

    if not questions:
        raise QuestionBankError("题库没有解析出任何题目（缺少 '## Txx 标题' 结构）")

    # 方向索引 <-> 题目双向校验
    qid_to_direction: dict[str, str] = {}
    for direction, qids in direction_index.items():
        for qid in qids:
            if qid in qid_to_direction:
                raise QuestionBankError(f"{qid} 同时出现在多个方向：{qid_to_direction[qid]} / {direction}")
            if qid not in seen_ids:
                raise QuestionBankError(f"方向索引引用了不存在的题号：{qid}")
            qid_to_direction[qid] = direction
    for qid in seen_ids:
        if qid not in qid_to_direction:
            raise QuestionBankError(f"{qid} 未登记在「业务方向」索引表中")

    # 方向只属于该题，写回不可变 dataclass（replace）
    from dataclasses import replace

    questions = [replace(q, direction=qid_to_direction[q.question_id]) for q in questions]
    # 按 direction 索引顺序排题号，方便最少练过优先的选题
    ordered_directions = {
        direction: tuple(qid for qid in qids if qid in seen_ids) for direction, qids in direction_index.items()
    }
    return IctQuestionBank(
        questions=tuple(questions),
        directions=ordered_directions,
        source_file=source_file,
        source_sha256=hashlib.sha256(text.encode("utf-8")).hexdigest(),
    )


def load_question_bank(path: str | None = None) -> IctQuestionBank:
    """读取并解析题库（默认取 vendored 的 references/question-bank.md）。"""
    resolved = path or ResourceUtils.get_resource_path(ICT_BANK_RELATIVE_PATH)
    if not os.path.isfile(resolved):
        raise QuestionBankError(f"ICT 题库文件不存在：{resolved}")
    with open(resolved, "r", encoding="utf-8") as stream:
        text = stream.read()
    bank = parse_question_bank(text)
    bank.source_path = os.path.realpath(resolved)
    return bank


# ---------------------------------------------------------------------------
# 选项与结论的确定性归一（主 Agent 不能凭印象改写标准答案）
# ---------------------------------------------------------------------------

_EXPLICIT_LETTER = re.compile(
    r"(?:最终答案|答案|选择|选项|选)\s*[:：]?\s*[（(]?\s*([A-Da-dＡ-Ｄａ-ｄ])\s*[）)]?(?=$|[\s,，。.;；、:：])"
)
# 裸字母只认大写/全角，且后面必须是结尾、标点或空白：避免把 "a list ..." 这类
# 英文自写输出误当成选项 A。
_BARE_LETTER = re.compile(
    r"^\s*[（(]?\s*([A-DＡ-Ｄ])\s*[）)]?\s*(?:$|[\.、．\)）:：,，;；。]|\s)"
)
_SINGLE_LETTER = re.compile(r"^\s*[（(]?\s*([A-Da-dＡ-Ｄａ-ｄ])\s*[）)]?\s*[\.。]?\s*$")


def _canonical_letter(char: str) -> str:
    code = ord(char)
    # 全角 Ａ-Ｄ / ａ-ｄ 映射回 ASCII
    if 0xFF21 <= code <= 0xFF24:
        return chr(code - 0xFF21 + ord("A"))
    if 0xFF41 <= code <= 0xFF44:
        return chr(code - 0xFF41 + ord("a")).upper()
    return char.upper()


def normalize_option_letter(text: str) -> str:
    """从 'C' / 'C.' / '答案：C' / '选C' 这类文本里取选项字母；取不到返回空串。"""
    raw = (text or "").strip()
    if not raw:
        return ""
    match = _EXPLICIT_LETTER.search(raw)
    if match:
        return _canonical_letter(match.group(1))
    match = _SINGLE_LETTER.match(raw)
    if match:
        return _canonical_letter(match.group(1))
    match = _BARE_LETTER.match(raw)
    if match:
        return _canonical_letter(match.group(1))
    return ""


def normalize_text_for_compare(text: str) -> str:
    """选项文本对比用归一：去空白、去反引号、统一中英文引号与大小写。"""
    value = (text or "").strip().strip("`")
    value = value.replace("‘", "'").replace("’", "'").replace("“", '"').replace("”", '"')
    value = re.sub(r"\s+", "", value)
    value = value.rstrip("。.;；")
    return value.lower()


def _match_option_text(text: str, options: list[dict[str, str]] | tuple[tuple[str, str], ...]) -> tuple[str, list[str]]:
    pairs = [(item["key"], item["text"]) for item in options] if options and isinstance(options[0], dict) else list(options)
    normalized = normalize_text_for_compare(text)
    if not normalized:
        return "", []
    exact = [key for key, option_text in pairs if normalize_text_for_compare(option_text) == normalized]
    if len(exact) == 1:
        return exact[0], exact
    if len(exact) > 1:
        return "", exact
    # 结构化输出（列表/元组）才允许包含匹配；数字等短文本必须完全相等，避免
    # "第 3 步" 之类误命中数字选项 3。
    contained = []
    for key, option_text in pairs:
        option_norm = normalize_text_for_compare(option_text)
        if any(ch in option_norm for ch in "[({") and option_norm in normalized:
            contained.append(key)
    if len(contained) == 1:
        return contained[0], contained
    if len(contained) > 1:
        return "", contained
    # 兜底：非结构化输出（如 `0 4 13`、数字）必须整体等于选项，或只是加了
    # "输出/结果/答案/是" 之类前缀——避免"第 3 步"里的 3 误命中数字选项。
    raw = (text or "").strip()
    tokens = []
    for key, option_text in pairs:
        candidate = option_text.strip()
        if not candidate:
            continue
        pattern = re.compile(
            r"^(?:最终)?(?:我的)?(?:输出|结果|答案|返回|打印|是|为|应该是|选)*\s*[:：]?\s*"
            + re.escape(candidate)
            + r"\s*[。.]?$"
        )
        if pattern.match(raw):
            tokens.append(key)
    if len(tokens) == 1:
        return tokens[0], tokens
    return "", tokens


def interpret_answer(
    choice: str,
    conclusion: str,
    options: list[dict[str, str]] | tuple[tuple[str, str], ...],
) -> dict[str, Any]:
    """把用户的首答文本归一成确定结论。

    返回 ``{"selected_option": "C"|"", "conflict": bool, "detail": str, "conclusion": str}``：
    - ``selected_option`` 非空：能确定对应哪个选项；
    - ``conflict`` 为真：选项与自写输出互相矛盾（或文本同时命中多个选项），
      调用方必须先请用户明确最终结论，不能直接判题；
    - 两者皆无但 conclusion 非空：自写输出不属于任何选项，按结论原文判分。
    """
    choice_raw = (choice or "").strip()
    conclusion_raw = (conclusion or "").strip()

    choice_key = normalize_option_letter(choice_raw) if choice_raw else ""
    if choice_raw and not choice_key:
        # choice 字段传了无法识别的非空内容：当作自写结论的一部分处理
        if conclusion_raw:
            return {
                "selected_option": "",
                "conflict": True,
                "detail": f"选项字段无法识别（{choice_raw!r}），且与自写结论同时存在，请确认最终结论",
                "conclusion": conclusion_raw,
            }
        conclusion_raw = choice_raw

    conclusion_key = ""
    if conclusion_raw:
        explicit = normalize_option_letter(conclusion_raw)
        text_key, matched = _match_option_text(conclusion_raw, options)
        if len(matched) > 1 and not explicit:
            return {
                "selected_option": "",
                "conflict": True,
                "detail": "自写结论同时命中多个选项，请确认最终结论",
                "conclusion": conclusion_raw,
            }
        if explicit and text_key and explicit != text_key:
            return {
                "selected_option": "",
                "conflict": True,
                "detail": "选项与自写输出冲突",
                "conclusion": conclusion_raw,
            }
        conclusion_key = explicit or text_key

    if choice_key and conclusion_key and choice_key != conclusion_key:
        return {
            "selected_option": "",
            "conflict": True,
            "detail": "选项与自写输出冲突",
            "conclusion": conclusion_raw,
        }

    selected = choice_key or conclusion_key
    detail = ""
    if not selected and not conclusion_raw:
        detail = "缺少最终结论"
    return {
        "selected_option": selected,
        "conflict": False,
        "detail": detail,
        "conclusion": conclusion_raw,
    }