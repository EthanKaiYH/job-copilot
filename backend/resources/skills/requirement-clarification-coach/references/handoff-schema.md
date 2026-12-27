# RCC V1.3 · 开发前纯需求交接 Schema

`handoff.md` = YAML frontmatter + 纯需求 Markdown；`handoff.json` 是其**完全一致的字段和值**。不得包含参考 MVP、训练评分报告或隐藏答案。前端/IVC 仅允许读取开发前冻结版本，不得在复盘后重写需求以提升完成率。

原字段**保持不变**：
- `round_id`, `domain`, `mode` 字符串；`time_tier`：`30min | 60min | 90min | 120min | null`，用户**确认**的 IVC 规划开始至最终交付结束的总预算；未确认 `null`。
- `clarify_seconds`: 用户自报非负整数或 null；`score`: 0–100 或 null，**开发前冻结版必须是 null，复盘后也不可回填**。
- `roles`: `{id,confirmed,note}` 数组。
- `must_have`: `{id,text,acceptance,source}` 数组；`source=interviewer_explicit` 且 `acceptance` 非空，仅面试官明确要求。
- `non_goals`: 面试官明确确认的不做事项数组。
- `open_questions`: `{id,text,blocking}` 数组；候选人自创非必要规则不应自动阻断已确认闭环。
- `assumptions`: `{text,risk}` risk=high|medium|low。
- `demo_flows`: `{id,steps,confirmed}`，confirmed 且至少 3 步时可算可演示闭环。
- `handoff_ready`: bool，**沿用 V1.2**：没有 blocking、must_have 非空且各项有验收、至少一条 confirmed 3 步闭环时 true，否则 false。

`handoff_ready=false` 时正文必须含 `⚠️ 完整需求尚未就绪`；再根据独立交接判断 (`ready/conditional/blocked/insufficient`) 在正文 `本轮可开发范围与限制` 解释，绝不自动把 false 改 true。条件交接不是 `handoff_ready` 的新枚举。`conditional` 需要至少一项已确认带验收的要求、未确认问题与本轮实施闭环可隔离、用户明确确认范围；没有确认则不能将建议视为最终范围。存在核心阻断且不可隔离则 `blocked`。没有可执行已确认要求则 `insufficient`。

纯需求正文顺序：已确认事实 → 面试官明确要求的必做事项 → 已确认的非目标 → 候选人建议（非面试官要求） → 待确认问题与阻断原因 → 合理假设与风险 → 可演示的端到端流程 → 本轮可开发范围与限制。禁止 `## 参考方案：`、`## 训练表现` 和完整参考实现表/接口/成本内容；后者分置 `mvp-reference.md`。开发前估算只能依据候选人实际得到的确认，不准用隐藏卡作依据。

读写兼容：历史 V1.1/V1.2 不受此 Schema 强制迁移；本 Schema 专用于 V1.3 新轮次。
