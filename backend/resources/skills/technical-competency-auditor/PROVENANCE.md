# TCA Skill 来源说明（PROVENANCE）

## 上游来源

- 仓库：https://github.com/EthanKaiYH/agent-interview-toolkit
- Skill：`skills/technical-competency-auditor/`（Technical Competency Auditor，TCA）
- 版本：**1.0.2-flow.4**（讲解笔记 v2、扫描驱动的压力面、Obsidian 联动）
- 许可证：MIT（Copyright 2026 EthanKai），见同目录 LICENSE
- 引入方式：随 `agent-interview-toolkit-main.zip` 上传解压，原样复制，未改动原文

## 本目录内容

| 路径 | 内容 |
|---|---|
| `SKILL.md` | Skill 主定义（工作模式、等级、评分、账本管理） |
| `references/` | 11 份规则文档（评分、证据、提问、归档、Obsidian 等） |
| `templates/` | 7 份模板（评估报告、账本、讲解笔记等） |
| `tests/` | 4 份上游回归测试场景（R1–R40 的来源） |
| `LICENSE` | MIT 许可证原文 |

## 本项目适配层范围

Job Copilot 将 TCA 以**产品专用技能**形式加载（`skill_loader.load_skill("technical-competency-auditor")`），
并在其之上建立独立的 Web 评估系统（`/api/v1/tca`）：

- 本目录原文**只读使用**，不修改；适配逻辑全部在 `backend/app/` 的 TCA 模块中；
- 上游 Skill 的 references/templates 由受限加载器按需读取（见 `app/utils/tca_resource_loader.py`）；
- 评估状态机、五维评分门槛、账本与归档等确定性逻辑由服务端代码执行，
  LLM 只负责语义建议（遵循上游"LLM 给建议、确定性代码执行门槛"原则）；
- 上游以本地 Markdown 账本为权威存储；Job Copilot 多用户场景下**权威数据按 owner 存入数据库**，
  Markdown 按需导出（上游文件布局仅作模板参考）。

## 修改与再分发

如需修改 Skill 原文（而非适配层），请先取得上游许可并在本文件登记版本变化。
本项目的适配层代码按 Job Copilot 自身许可证维护。
