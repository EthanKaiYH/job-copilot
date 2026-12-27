# RCC V1.4 · 需求澄清教练

从一段模糊需求开始，候选人独立提问并复述。RCC 按已明确的事实整理开发快照，候选人确认范围和预算后，可以把快照交给 IVC 做限时训练。

## 新开一轮

启动示例为「开始独立模拟」或「机制特训，来一道 Agent 应用题」。数据目录依次采用用户指定目录、`RCC_DATA_DIR`、当前工作区的 `.interview-data/rcc`。续接使用原轮次和数据目录。

澄清和复述完成后，RCC 交付冻结的 `handoff.md` 与 `handoff.json`。可把这两份文件，以及 `delivery-review.md` 中已确认的开发前决策交给 IVC。开发预算从 IVC 规划开始计算。完成开发或明确跳过后回到 RCC，揭示业务卡并复盘。需要参考实现时，在复盘之后请求「给 MVP」。

## 本地检查

在本 Skill 目录执行。校验脚本和回归测试需要 Python 与 PyYAML。

```sh
python -B scripts/validate_handoff.py path/to/handoff.md path/to/handoff.json
python -B scripts/validate_round.py path/to/round --stage handoff
python -B -m unittest discover -s evals -p 'test_*.py' -v
```

校验覆盖交接字段、Markdown 与 JSON 一致性及阶段文件约束。多轮行为用例见 [用例清单](evals/test-cases.json)，可在目标宿主上练习。
