"""检索效果评测台（离线，不进生产链路）。

三个文件构成一条完整链路：

- `metrics.py`  指标定义（Recall@k / Precision@k / MRR / nDCG@k / Hit@k）
- `dataset.py`  评测集装载与 span-based 标注
- `corpus/`     语料；`queries.jsonl` 查询与标注

跑评测看 `scripts/eval_retrieval.py`。本包不被 `app/` 下任何模块导入——
它是实验代码，不进线上运行路径。
"""

from .dataset import EvalDataset, EvalQuery
from .metrics import aggregate, evaluate_query

__all__ = ["EvalDataset", "EvalQuery", "aggregate", "evaluate_query"]
