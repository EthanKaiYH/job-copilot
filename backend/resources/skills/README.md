# 内置求职技能（ASu-skills）

来源：https://github.com/Hisn00w/ASu-skills （MIT License）
内置方式：每个技能一个目录，SKILL.md（YAML frontmatter：name/description + 操作指南）+ references/。

加载模式为"渐进式加载"：技能目录清单（名称+一句话描述）进入 Agent 系统提示；
模型判断用户任务匹配某技能时，通过 `load_skill` 工具按需加载完整指南再执行。

## 内置面试训练技能

- `requirement-clarification-coach`（RCC 需求澄清教练）
  - 来源：https://github.com/EthanKaiYH/agent-interview-toolkit
  - License：MIT（上游 LICENSE 原样保存在 `requirement-clarification-coach/LICENSE`）
  - 冻结 commit：`68900b4c7fa579d20db2a31ca890acec8f1a119a`
  - 资源原样 vendor，不改写上游规则（含 `references/`、`templates/`、`scripts/`、`evals/`）。
  - 产品内无 IVC：`awaiting_ivc` 与开发阶段由 `rcc_training_service.py` 的状态适配层处理，不修改上游文件。

## 业务代码推演（ICT）

- 来源：https://github.com/EthanKaiYH/agent-interview-toolkit （MIT License）
- 冻结提交：`68900b4c7fa579d20db2a31ca890acec8f1a119a`
- 目录：`interview-code-tracing/`（原样 vendor：`SKILL.md`、`references/`、`scripts/`、`agents/`、`LICENSE`）
- 运行说明：训练轮次、题库判题卡与归档数据由服务端 `ict_training_tool` 托管，运行时写入 `backend/data/ict/`，不进入本资源目录，也不提交 Git。
