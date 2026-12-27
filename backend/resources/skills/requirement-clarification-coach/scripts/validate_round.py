#!/usr/bin/env python3
"""Check RCC V1.3 stage isolation without modifying any files."""
import argparse
import json
import sys
from pathlib import Path
from validate_handoff import validate


def validate_round(root, stage='handoff'):
    root = Path(root)
    validate(root/'handoff.md', root/'handoff.json')
    if (root/'mvp-reference.md').exists() and stage != 'mvp':
        raise ValueError('MVP file exists before mvp stage')
    if stage == 'handoff':
        if (root/'score.md').exists() or (root/'mechanism-review.md').exists():
            raise ValueError('Review files exist before IVC handoff')
    elif stage in ('review', 'mvp'):
        if not (root/'score.md').is_file():
            raise ValueError('Missing score.md after formal review')
    if stage == 'mvp' and not (root/'mvp-reference.md').is_file():
        raise ValueError('Missing requested mvp-reference.md')
    delivery = root/'delivery-review.md'
    if not delivery.is_file():
        raise ValueError('Missing delivery-review.md')
    content = delivery.read_text(encoding='utf-8')
    if '开发前确认决策' not in content:
        raise ValueError('Missing pre-development decisions')
    return True


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('round_dir')
    parser.add_argument('--stage', choices=('handoff','review','mvp'), default='handoff')
    args = parser.parse_args()
    try:
        validate_round(args.round_dir, args.stage)
        print('PASS: RCC V1.3 stage isolation validated')
    except Exception as exc:
        sys.exit('FAIL: ' + str(exc))
