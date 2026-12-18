# Knowledge Ledger Schema

## 项目知识条目
```yaml
knowledge_id: backend.fastapi.dependency-injection
name: FastAPI 依赖注入
category: backend
project_refs:
  - project: example-project
    branch: main
    commit: "<sha>"
    usage: "API 与 Service 装配"
    source_evidence:
      - path: "app/api/routes.py"
        symbol: "get_service"
        lines: "10-25"
        status: VERIFIED
        origin: current_source
        checked_in_this_run: yes
        checked_scope: "仅确认 get_service 的依赖声明"
importance: P1
interview_relevance: high
project_status: PARTIALLY_VERIFIED
implementation_status: VERIFIED
implementation_claim: "已确认依赖声明；端到端链路未确认"
verification_status: UNVERIFIED
verification_claim: "未运行相关测试"
personal_level: L0
personal_status: 未测试
```

## 个人评估记录
```yaml
assessment_id: "2026-11-12-fastapi-di"
knowledge_id: backend.fastapi.dependency-injection
date: "YYYY-MM-DD"
mode: ASSESS
conditions: "closed-book"
help_level: pending
scores:
  principle: pending
  implementation: pending
  reasoning: pending
  verification: pending
  transfer: pending
total: pending
question_attempts: []
level_before: L0
level_after: L0
confidence: low
evidence:
  answer_summary: ""
  code_trace: ""
  variant_result: ""
weaknesses: []
next_actions: []
```

字段允许缺省；不得为填满模板而编造数据。

## 逐题作答记录

以下是未作答记录结构，不代表有真实问答：

```yaml
question_id: "example-project.fastapi-di.trace-01"
knowledge_id: backend.fastapi.dependency-injection
attempt: 1
conditions: pending
materials_consulted: []
answer_exposure: unknown
exposure_source: pending
help_level: pending
answer_summary: pending
rubric_status: pending
rubric_evidence_refs: []
dimension_evidence: {}
```

作答后按实际证据填 H0-H4；一轮的 help_level 只作摘要，不能替代 question_attempts。提示前后回答追加 attempt，不覆盖历史。参考要点核验规则见 [questioning-method.md](questioning-method.md)。

跨对话留题和接收用户上传原文时，按 [待答题与作答归档](question-archive.md) 维护题目索引和档案。归档批次记录资料的来源和到达顺序。正式评估中的 attempt 仍表示一次真实作答，两者用 question_id 和归档定位关联。

历史证据须另存 origin、原报告定位、原基线与本次核验范围；不要把示例中的 VERIFIED、L0 或日期复制成实际结论。已有知识 ID 保持稳定，跨项目别名建立关联，不擅自重编号或重置旧个人等级。

## 缺口、讲解与面试待办

- 技术缺口分开记录项目问题、材料偏差、待评估知识点。每项记录来源、证据状态、影响和下一步。未实现的可选方案仅作设计备选。
- 讲解相关变更条目保留暴露摘要并链接到[讲解归档](teaching-archive.md)的已核对轮次。如果对应真实 attempt，在该次记录追加讲解链接和**讲解后的**暴露范围，保留作答当时的 `answer_exposure`、H 级别和评分。没有已知 attempt 时按 KP 或主题关联，保留当时来源。
- D 模式讲解计划获用户保存授权时，按会话和日期追加到已有待办区。没有待办区时新增「待补齐优先级」，新增项使用 `KP / 缺口 / 讲解重点 / 练习或复测变式`，保留计划顺序。压力面报告提供面试表现证据，个人等级、历史分数、作答索引和先前计划保持原记录。
