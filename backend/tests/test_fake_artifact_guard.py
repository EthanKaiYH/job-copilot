"""防"假装生成"（2026-10-22）。

线上实测：用户给完信息要求生成简历，模型跳过工具直接回
「简历已按你提供的信息生成并落盘，下载链接见上方工具返回结果」——
那个"上方"什么都没有，generated_docs 里也没有任何新文件。
比慢更糟的是让用户以为拿到了东西。
"""
from app.services.conversation_chat_service import ConversationChatService

guard = ConversationChatService._guard_fake_artifact_claim

FAKE_CLAIMS = [
    "简历已按你提供的信息生成并落盘（HTML，A4 单栏排版），下载链接见上方工具返回结果。",
    "已经为你生成了一份简历文件，请查收。",
    "下载链接：/api/v1/conversation/file/zhangsan.html",
    "这份简历已保存为 HTML，点击下载即可。",
]

CLEAN_ANSWERS = [
    "1 + 1 等于 2。",
    "这份简历建议突出项目经历，并补上 GitHub 地址。",
    "你给的资料里没有邮箱，能补充一下吗？",
]


def test_fake_claim_gets_correction():
    for text in FAKE_CLAIMS:
        out = guard(text, [])
        assert out != text, f"应命中却没命中：{text}"
        assert "没有生成任何可下载的文件" in out
        assert text in out  # 原文保留，只在末尾追加说明


def test_real_artifact_is_never_touched():
    files = [{"name": "resume.html", "url": "/api/v1/conversation/file/resume.html"}]
    for text in FAKE_CLAIMS:
        assert guard(text, files) == text


def test_normal_answers_untouched():
    for text in CLEAN_ANSWERS:
        assert guard(text, []) == text


def test_empty_answer_untouched():
    assert guard("", []) == ""


def test_rcc_artifacts_collected_and_guard_not_false_positive():
    """RCC 工具落盘文件走 round_id + artifacts 列表，不能被当成"假文件"误告警。"""
    import json

    content = json.dumps({
        "ok": True,
        "action": "mvp",
        "round_id": "rcc_20261224_085502_90e68931",
        "artifacts": ["handoff.md", "handoff.json", "mvp-reference.md", "../../etc/passwd"],
        "reply": "MVP 参考方案已生成（独立文件 mvp-reference.md）。",
    }, ensure_ascii=False)
    files = ConversationChatService._collect_artifacts(content)
    urls = [f["url"] for f in files]
    assert urls == [
        "/api/v1/training/rcc/rounds/rcc_20261224_085502_90e68931/artifacts/handoff.md",
        "/api/v1/training/rcc/rounds/rcc_20261224_085502_90e68931/artifacts/handoff.json",
        "/api/v1/training/rcc/rounds/rcc_20261224_085502_90e68931/artifacts/mvp-reference.md",
    ]
    assert guard("MVP 参考方案已生成并落盘（独立文件 mvp-reference.md）。", files) == (
        "MVP 参考方案已生成并落盘（独立文件 mvp-reference.md）。"
    )


def test_rcc_artifacts_ignore_failed_or_invalid_payload():
    assert ConversationChatService._collect_artifacts(
        '{"ok": false, "round_id": "rcc_1", "artifacts": ["handoff.md"]}'
    ) == []
    assert ConversationChatService._collect_artifacts("not json with artifacts round_id") == []
