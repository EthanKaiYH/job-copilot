#!/usr/bin/env python3
"""Archive the result of one completed code-tracing simulation."""

import argparse
from collections import Counter
from contextlib import contextmanager
import csv
from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import re
import sys
from tempfile import NamedTemporaryFile
from uuid import uuid4


LOCAL_TIME = timezone(timedelta(hours=8))
ROUND_ID = re.compile(r"[0-9]{8}-[0-9]{6}-[0-9a-f]{8}")
FIELDS = (
    "round_id", "finished_at", "directions", "questions", "answered",
    "correct", "incorrect", "skipped", "hinted", "accuracy", "report_path",
)
STATUSES = ("correct", "incorrect", "skipped")


@contextmanager
def archive_lock(root):
    with (root / ".code-tracing.lock").open("a+b") as lock:
        lock.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def write_atomic(path, content, encoding="utf-8"):
    temporary = None
    try:
        with NamedTemporaryFile(
            mode="w", encoding=encoding, newline="", dir=path.parent, delete=False,
        ) as stream:
            temporary = Path(stream.name)
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def read_index_ids(path):
    if not path.exists():
        return set()
    with path.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream)
        if tuple(reader.fieldnames or ()) != FIELDS:
            raise ValueError(f"Unrelated or incompatible index.csv: {path}")
        ids = [row["round_id"] for row in reader]
    if len(ids) != len(set(ids)) or any(
        not isinstance(value, str) or not ROUND_ID.fullmatch(value) for value in ids
    ):
        raise ValueError(f"Invalid round IDs in {path}")
    return set(ids)


def read_summary(path):
    with path.open(encoding="utf-8") as stream:
        if stream.readline().strip() != "---":
            raise ValueError(f"Missing round metadata in {path}")
        row = json.loads(stream.readline())
        footer = stream.readline().strip()
    if (
        footer != "---"
        or not isinstance(row, dict)
        or set(row) != set(FIELDS)
        or row["round_id"] != path.parent.name
        or not isinstance(row["finished_at"], str)
    ):
        raise ValueError(f"Invalid round metadata in {path}")
    return row


def validate_payload(payload):
    if not isinstance(payload, dict):
        raise ValueError("Expected a JSON object")
    round_id = payload.get("round_id")
    if not isinstance(round_id, str) or not ROUND_ID.fullmatch(round_id):
        raise ValueError("Expected a round ID from --new-id")
    directions = payload.get("directions", [])
    if not isinstance(directions, list) or any(not isinstance(d, str) for d in directions):
        raise ValueError("directions must contain business direction names")
    markdown = payload.get("review_markdown")
    if not isinstance(markdown, str) or not markdown.strip():
        raise ValueError("review_markdown must contain the completed review")

    questions = payload.get("questions")
    if not isinstance(questions, list) or not questions:
        raise ValueError("questions must contain every question's final status")
    counts = Counter()
    hinted = 0
    for question in questions:
        if not isinstance(question, dict) or question.get("status") not in STATUSES:
            raise ValueError("Each question needs a correct, incorrect or skipped status")
        used_hint = question.get("hinted", False)
        if not isinstance(used_hint, bool):
            raise ValueError("hinted must be a boolean")
        counts[question["status"]] += 1
        hinted += used_hint
    markdown = markdown.replace("\r\n", "\n").replace("\r", "\n").strip()
    return round_id, directions, markdown, counts, hinted


def archive(root, payload):
    round_id, directions, markdown, counts, hinted = validate_payload(payload)
    root = root.resolve()
    rounds = root / "rounds"
    report_path = rounds / round_id / "score.md"
    index_path = root / "index.csv"
    root.mkdir(parents=True, exist_ok=True)

    with archive_lock(root):
        index_ids = read_index_ids(index_path)
        rows = {}
        for path in rounds.glob("*/score.md"):
            if ROUND_ID.fullmatch(path.parent.name):
                rows[path.parent.name] = read_summary(path)
        if index_ids - rows.keys():
            raise ValueError(f"Missing round files referenced by {index_path}")

        existing = rows.get(round_id)
        finished_at = (
            existing["finished_at"] if existing
            else datetime.now(LOCAL_TIME).isoformat(timespec="seconds")
        )
        correct = counts["correct"]
        answered = correct + counts["incorrect"]
        row = {
            "round_id": round_id,
            "finished_at": finished_at,
            "directions": "、".join(dict.fromkeys(directions)),
            "questions": counts.total(),
            "answered": answered,
            "correct": correct,
            "incorrect": counts["incorrect"],
            "skipped": counts["skipped"],
            "hinted": hinted,
            "accuracy": f"{correct / answered:.1%}" if answered else "",
            "report_path": report_path.relative_to(root).as_posix(),
        }
        score_text = f"有效作答正确率 {correct}/{answered}。" if answered else "本轮有效作答 0 题。"
        report = (
            f"---\n{json.dumps(row, ensure_ascii=False)}\n---\n\n"
            f"# 二面模拟复盘\n\n完成时间 {finished_at}。\n\n"
            f"答对 {correct} 题，答错 {row['incorrect']} 题，跳过 {row['skipped']} 题，"
            f"{hinted} 题使用提示。{score_text}\n\n{markdown}\n"
        )

        if report_path.exists():
            if report_path.read_text(encoding="utf-8") != report:
                raise ValueError(f"Round {round_id} already has a different result")
        else:
            report_path.parent.mkdir(parents=True, exist_ok=True)
            write_atomic(report_path, report)

        rows[round_id] = row
        buffer = io.StringIO(newline="")
        writer = csv.DictWriter(buffer, fieldnames=FIELDS, lineterminator="\n")
        writer.writeheader()
        ordered = sorted(rows.values(), key=lambda item: (item["finished_at"], item["round_id"]))
        writer.writerows(ordered)
        index_content = buffer.getvalue()
        if not index_path.exists() or index_path.read_text(encoding="utf-8-sig") != index_content:
            write_atomic(index_path, index_content, encoding="utf-8-sig")

    return {"round_id": round_id, "report_path": str(report_path), "index_path": str(index_path)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("payload", nargs="?", default="-", help="UTF-8 JSON file or - for stdin")
    parser.add_argument("--root", type=Path, default=Path.cwd(), help="Archive root, defaults to cwd")
    parser.add_argument("--new-id", action="store_true", help="Print a new round ID")
    args = parser.parse_args()
    if args.new_id:
        print(datetime.now(LOCAL_TIME).strftime("%Y%m%d-%H%M%S-") + uuid4().hex[:8])
        return 0

    try:
        if args.payload == "-":
            payload = json.load(sys.stdin)
        else:
            payload = json.loads(Path(args.payload).read_text(encoding="utf-8-sig"))
        print(json.dumps(archive(args.root, payload), ensure_ascii=False))
    except (OSError, ValueError) as error:
        print(f"Archive failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
