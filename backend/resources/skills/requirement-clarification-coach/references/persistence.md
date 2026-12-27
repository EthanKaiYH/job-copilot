# RCC V1.4 · 持久化、阶段恢复与历史保护

## 目录

数据根优先使用用户指定目录，其次读取 `RCC_DATA_DIR`，最后采用当前工作区的 `.interview-data/rcc`。开局解析并记录实际绝对路径，续接时复用原数据根。

```
<RCC 数据根>/
  index.csv
  rounds/<round_id>/
    card.md                 # 训练前 sealed, 正式复盘 revealed
    transcript.md           # 真实原话，IVC 默认不可读
    handoff.md              # 训练完成后、IVC 前冻结的纯需求快照
    handoff.json            # 与 handoff.md frontmatter 一致
    delivery-review.md      # 预算/范围建议、用户决策、开发后反馈
    score.md                # 正式复盘后生成
    mechanism-review.md     # 仅机制特训正式复盘后生成
    mvp-reference.md        # 正式复盘后用户明确请求才生成
```

## 安全分阶段写入
1. **开题**：读取历史 domain，创建不冲突 round_id；先将 `card.md` 首行 `status: sealed` 成功写盘，再展示题面；训练中不披露文件名/路径/卡内容；只从会话内卡回答，不能再次读取磁盘卡。工具若无法隐蔽封存则说明无法安全启动。
2. **澄清→机制讲述（按模式）→冻结**：完整记录当时候选人可见的事实，写 handoff Markdown/JSON，score:null；不读隐藏卡，不披露卡路径、不评分。预算及实施范围经过用户确认后写入并冻结；如果确认预算发生在生成 handoff 之后，**必须在快照最终冻结之前**同步更新 MD 和 JSON。不存在后台执行；给用户白名单路径交 IVC 训练。
3. **等待 IVC**：不同 Agent 会话之间以 round_id 恢复。用户提供 IVC 成果或明确选择跳过；无结果时不能自称已开发。不得回写冻结的 handoff 文件、前置决策；可保留当前轮状态（用户明确输入的恢复信息），若会话终止，应让用户用 round_id 恢复，不猜状态。
4. **正式复盘**：先更改本轮 card 首行 `status: revealed` 并公布**真实绝对路径**，再生成 score.md 和必要的机制复盘报告。若没有 IVC 成果但用户明确跳过，记录 skipped；无 IVC 成果不得评定代码结果。六维评分只取开发前训练证据。此时才可在 delivery-review.md 末尾新增独立 `开发后反馈` 区块；不能改其开发前确认区。
5. **给 MVP**：只有正式复盘后明确请求才创建独立 `mvp-reference.md`；**永不**附加到 handoff MD，也不进入 JSON。再次校验冻结快照未变化。

## CSV 兼容
表头严格为 `round_id,started_at,domain,mode,time_tier,questions,hints,score,time_source`。旧模式标签和所有历史值原样保留，新模式仍只有独立模拟、追问特训、机制特训，复盘不是新轮。hints 新轮恒 0；预算未确认：CSV `time_tier` 空、handoff YAML/JSON `null`；无用户自报时间 `time_source=unverified`。

当前新轮可安全更新自己的 `score` / `time_tier` 列；其他历史行字节级内容尽量不动并严格验证；避免并发写损坏，使用锁、临时文件+原子替换，失败报告，不伪称持久化成功。已经冻结的 handoff 不随评分回填 `score`。旧轮次**完全只读**，不迁移、不拆分含 MVP 的旧 handoff，不覆盖训练数据根。

## IVC 输入白名单
允许：`handoff.md`、`handoff.json`、`delivery-review.md` **仅其开发前确认决策**；禁止：card、transcript、score、mechanism-review、mvp-reference，以及目录递归读取。RCC 不自动执行 IVC，实际 IVC 的执行权限需由 IVC 自身配合遵守；Skill 文字规则不是文件系统沙箱。真实面试 IVC 不读取任何 RCC 训练历史。
