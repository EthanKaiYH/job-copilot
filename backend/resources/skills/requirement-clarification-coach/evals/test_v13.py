"""Executable V1.3 regression checks for contract and stage isolation."""
import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'scripts'))
from validate_handoff import validate
from validate_round import validate_round


class Contract(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.obj = dict(round_id='20261123-example', domain='示例业务', mode='独立模拟',
                        time_tier=None, clarify_seconds=None, score=None,
                        roles=[dict(id='user', confirmed=True, note='使用者')],
                        must_have=[dict(id='mh-1', text='提交请求', acceptance='提交后可以查看结果', source='interviewer_explicit')],
                        non_goals=[], open_questions=[], assumptions=[],
                        demo_flows=[dict(id='demo1', steps=['开始','提交','确认'], confirmed=True)],
                        handoff_ready=True)
        self.body = '# 需求澄清交接稿\n\n## 已确认事实\n\n## 面试官明确要求的必做事项\n\n## 本轮可开发范围与限制\n\n- 交接状态：ready\n'

    def write(self):
        (self.root/'handoff.md').write_text('---\n'+yaml.safe_dump(self.obj, allow_unicode=True, sort_keys=False)+'---\n\n'+self.body, encoding='utf-8')
        (self.root/'handoff.json').write_text(json.dumps(self.obj, ensure_ascii=False), encoding='utf-8')
        (self.root/'delivery-review.md').write_text('## 开发前确认决策（冻结）\n- 用户确认预算：待确认', encoding='utf-8')

    def test_valid_frozen_handoff(self):
        self.write()
        self.assertTrue(validate(self.root/'handoff.md', self.root/'handoff.json'))
        self.assertTrue(validate_round(self.root))

    def test_score_must_not_leak(self):
        self.obj['score'] = 64
        self.write()
        with self.assertRaisesRegex(ValueError, 'score'):
            validate(self.root/'handoff.md', self.root/'handoff.json')

    def test_mvp_heading_leak(self):
        self.body += '\n## 参考方案：本需求的最小可行实现\n答案'
        self.write()
        with self.assertRaisesRegex(ValueError, 'leaked'):
            validate(self.root/'handoff.md', self.root/'handoff.json')

    def test_mvp_outside_handoff_only_after_review(self):
        self.write()
        (self.root/'mvp-reference.md').write_text('参考方案', encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'before mvp'):
            validate_round(self.root, 'handoff')
        (self.root/'score.md').write_text('64', encoding='utf-8')
        self.assertTrue(validate_round(self.root, 'mvp'))

    def test_conditional_can_preserve_false_readiness(self):
        self.obj['open_questions'] = [dict(id='oq-1',text='可隔离的规则',blocking=True)]
        self.obj['handoff_ready'] = False
        self.body = '⚠️ 完整需求尚未就绪\n' + self.body.replace('交接状态：ready','交接状态：conditional')
        self.write()
        self.assertTrue(validate(self.root/'handoff.md', self.root/'handoff.json'))

    def test_false_readiness_warning_required(self):
        self.obj['open_questions'] = [dict(id='oq-1',text='未确认',blocking=True)]
        self.obj['handoff_ready'] = False
        self.write()
        with self.assertRaisesRegex(ValueError, 'warning'):
            validate(self.root/'handoff.md', self.root/'handoff.json')

    def test_time_tier_null_and_confirmed(self):
        self.write()
        self.assertTrue(validate(self.root/'handoff.md', self.root/'handoff.json'))
        self.obj['time_tier']='30min'
        self.write()
        self.assertTrue(validate(self.root/'handoff.md', self.root/'handoff.json'))

    def test_json_parity(self):
        self.write()
        (self.root/'handoff.json').write_text('{}', encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'differ'):
            validate(self.root/'handoff.md', self.root/'handoff.json')

    def test_candidate_assumption_must_not_be_requirement(self):
        self.obj['must_have'][0]['source'] = 'candidate_assumption'
        self.write()
        with self.assertRaisesRegex(ValueError, 'source'):
            validate(self.root/'handoff.md', self.root/'handoff.json')

if __name__ == '__main__':
    unittest.main()
