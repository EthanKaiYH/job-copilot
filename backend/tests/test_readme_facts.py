"""ISSUE-01/06：README 事实校验脚本的护栏测试。

- `--check` 必须在当前工作区通过（CI 里的同一命令）；
- 陈旧字符串黑名单：构造一段含全部陈旧字符串的临时文本，断言每条规则都命中；
  再给一组"形似但合法"的文本（"第 7 个章节"、"P50/P95"），断言不误伤。
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

_REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT_PATH = _REPO_ROOT / "scripts" / "check_readme_facts.py"


def _load_script_module():
    spec = importlib.util.spec_from_file_location("check_readme_facts", SCRIPT_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _isolated_env() -> dict:
    env = os.environ.copy()
    env.update(
        {
            "PYTHONDONTWRITEBYTECODE": "1",
            "APP_ENV": "test",
            "MYSQL_HOST": "127.0.0.1",
            "MYSQL_PORT": "1",
            "DASHSCOPE_API_KEY": "sk-test-disabled",
            "DEEPSEEK_API_KEY": "",
            "NO_PROXY": "*",
            "HTTP_PROXY": "",
            "HTTPS_PROXY": "",
            "http_proxy": "",
            "https_proxy": "",
        }
    )
    return env


class CheckReadmeFactsTest(unittest.TestCase):
    def test_counts_flat_and_lazy_included_router_paths(self):
        module = _load_script_module()
        included = SimpleNamespace(
            original_router=SimpleNamespace(routes=[SimpleNamespace(path="/chat")]),
            include_context=SimpleNamespace(prefix="/v1"),
        )
        self.assertEqual(
            module._route_paths([SimpleNamespace(path="/docs"), included]),
            ["/docs", "/v1/chat"],
        )

    def test_check_passes_on_current_readme(self):
        proc = subprocess.run(
            [sys.executable, str(SCRIPT_PATH), "--check"],
            capture_output=True,
            text=True,
            env=_isolated_env(),
            cwd=_REPO_ROOT / "backend",
            timeout=300,
        )
        self.assertEqual(
            proc.returncode, 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
        )

    def test_blacklist_flags_all_stale_strings(self):
        module = _load_script_module()
        stale = "\n".join(
            [
                "- 后端：主模型 qwen3.8-max / 小模型 qwen3.8-flash",
                "Agent 工具（7 个）",
                "前端（开发中）",
                "当前进度：P5 已完成",
                "resources/ 含 FAISS 公共索引",
            ]
        )
        violations = module.check_blacklist(stale)
        self.assertEqual(len(violations), 5, f"实际命中：{violations}")
        joined = "\n".join(violations)
        for rule in (
            "agent-tool-count-7",
            "small-model-38flash",
            "frontend-dev-in-progress",
            "phase-p5-done",
            "public-index-claim",
        ):
            self.assertIn(rule, joined)

    def test_blacklist_does_not_flag_lookalike_legit_text(self):
        module = _load_script_module()
        legit = "\n".join(
            [
                "第 7 个章节介绍部署",  # "7 个"没有与"工具"同句
                "P50/P95 耗时统计",  # P5 的词边界不应命中 P50/P95
                "工具总数见事实表",  # 只说"工具"不提个数
            ]
        )
        self.assertEqual(module.check_blacklist(legit), [])


if __name__ == "__main__":
    unittest.main()
