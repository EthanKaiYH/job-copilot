#!/usr/bin/env python3
"""Validate RCC V1.3 pure-requirement handoff, YAML/JSON parity, and legacy readiness."""
import json
import re
import sys
from pathlib import Path

try:
    import yaml
except ImportError:
    sys.exit('Missing PyYAML: pip install pyyaml')

REQUIRED = ('round_id', 'domain', 'mode', 'time_tier', 'clarify_seconds', 'score',
            'roles', 'must_have', 'non_goals', 'open_questions', 'assumptions',
            'demo_flows', 'handoff_ready')
LIST_FIELDS = ('roles', 'must_have', 'non_goals', 'open_questions', 'assumptions', 'demo_flows')
WARNING = '⚠️ 完整需求尚未就绪'
FORBIDDEN_HEADINGS = (
    '参考方案：本需求的最小可行实现', '训练表现', '与候选人版本的差距表',
    '时间档压缩版', '必做项落点', '范围裁决',
)


def read_frontmatter(md_path):
    content = Path(md_path).read_text(encoding='utf-8')
    m = re.match(r'\A---\s*\n(.*?)\n---\s*\n(.*)\Z', content, flags=re.S)
    if not m:
        raise ValueError('Missing YAML frontmatter')
    metadata = yaml.safe_load(m.group(1))
    if not isinstance(metadata, dict):
        raise ValueError('YAML frontmatter must be mapping')
    return metadata, m.group(2)


def validate(md_path, json_path):
    obj, body = read_frontmatter(md_path)
    other = json.loads(Path(json_path).read_text(encoding='utf-8'))
    if obj != other or set(obj) != set(other):
        raise ValueError('YAML and JSON differ')
    missing = set(REQUIRED) - set(obj)
    if missing:
        raise ValueError('Missing required fields: ' + ', '.join(sorted(missing)))
    if obj['time_tier'] not in ('30min', '60min', '90min', '120min', None):
        raise ValueError('Invalid time tier')
    if not isinstance(obj['round_id'], str) or not obj['round_id']:
        raise ValueError('Invalid round ID')
    if obj['mode'] not in ('独立模拟', '追问特训', '机制特训'):
        raise ValueError('Invalid new-round mode')
    if obj['clarify_seconds'] is not None and (type(obj['clarify_seconds']) is not int or obj['clarify_seconds'] < 0):
        raise ValueError('Invalid duration')
    # Development input must be frozen before scoring; scores belong in score.md only.
    if obj['score'] is not None:
        raise ValueError('Frozen V1.3 handoff score must be null')
    for field in LIST_FIELDS:
        if not isinstance(obj[field], list):
            raise ValueError(field + ' must be an array')
    for role in obj['roles']:
        if not isinstance(role, dict) or not isinstance(role.get('confirmed'), bool):
            raise ValueError('Invalid role')
    for item in obj['must_have']:
        if not isinstance(item, dict) or item.get('source') != 'interviewer_explicit':
            raise ValueError('Invalid must_have source')
        if not all(isinstance(item.get(key), str) and item[key].strip() for key in ('id', 'text', 'acceptance')):
            raise ValueError('Invalid must_have item')
    for item in obj['open_questions']:
        if not isinstance(item, dict) or not isinstance(item.get('blocking'), bool):
            raise ValueError('Invalid blocking flag')
    for item in obj['assumptions']:
        if not isinstance(item, dict) or item.get('risk') not in ('high', 'medium', 'low'):
            raise ValueError('Invalid assumption')
    for item in obj['demo_flows']:
        if not isinstance(item, dict) or not isinstance(item.get('confirmed'), bool) or not isinstance(item.get('steps'), list):
            raise ValueError('Invalid demo flow')
    demo = any(d['confirmed'] is True and len(d['steps']) >= 3 for d in obj['demo_flows'])
    ready = (not any(q['blocking'] for q in obj['open_questions'])
             and bool(obj['must_have']) and demo)
    if type(obj['handoff_ready']) is not bool or obj['handoff_ready'] != ready:
        raise ValueError('Incorrect handoff_ready')
    if not ready and WARNING not in body:
        raise ValueError('Missing not-ready warning')
    headings = re.findall(r'^#{1,6}\s+(.+?)\s*$', body, flags=re.M)
    if any(any(banned in h for banned in FORBIDDEN_HEADINGS) for h in headings):
        raise ValueError('Reference MVP or scoring section leaked into handoff')
    if '本轮可开发范围与限制' not in body:
        raise ValueError('Missing conditional handoff section')
    if '## 已确认事实' not in body or '## 面试官明确要求的必做事项' not in body:
        raise ValueError('Missing core requirement sections')
    return True


if __name__ == '__main__':
    if len(sys.argv) != 3:
        sys.exit('Usage: validate_handoff.py handoff.md handoff.json')
    try:
        validate(sys.argv[1], sys.argv[2])
        print('PASS: RCC V1.3 pure handoff validated')
    except Exception as exc:
        sys.exit('FAIL: ' + str(exc))
