"""TCA 扫描服务（计划 §7 / §11）。

编排：安全解压 → 确定性清点 → 证据登记（幂等）→ LLM 知识点候选 →
知识点入库（新 KP 一律 L0 + draft）→ 与上一快照比较 → 落库 → 清理临时目录。

扫描不评级（§7.1 R1）：产出只有"项目里有什么"与知识点候选。
LLM 失败不拖垮扫描：清单照常入库，知识点留空，错误记录在快照 errors 里。
"""

from __future__ import annotations

import hashlib
import json
import logging
import shutil
import tempfile
import uuid
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

from app.core.config import settings
from app.prompts import tca_scan as tca_scan_prompt
from app.repositories import (
    TcaEvidence,
    TcaEvidenceRepository,
    TcaKnowledgePoint,
    TcaKnowledgePointRepository,
    TcaProject,
    TcaProjectRepository,
    TcaScanSnapshot,
    TcaScanSnapshotRepository,
)
from app.utils import tca_inventory, tca_zip

logger = logging.getLogger(__name__)

SCAN_COMPLETED = "completed"
SCAN_INVENTORY_ONLY = "inventory_only"  # LLM 知识点提取失败/关闭时的降级态


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def run_project_scan(
    session: Session,
    project: TcaProject,
    zip_bytes: bytes,
    owner_key: str,
) -> TcaScanSnapshot:
    """对项目执行一次扫描（上传 ZIP 入口）。调用方负责 commit。"""
    scan = TcaScanSnapshotRepository.create(
        session,
        scan_id=_new_id("scan"),
        project_id=project.project_id,
        owner_key=owner_key,
        status="running",
        started_at=_now(),
    )

    tmp_dir = Path(tempfile.mkdtemp(prefix="tca_scan_"))
    try:
        try:
            result = tca_zip.extract_zip_safely(
                zip_bytes,
                tmp_dir,
                max_zip_bytes=settings.tca_zip_max_bytes,
                max_entries=settings.tca_zip_max_entries,
                max_single_file_bytes=settings.tca_zip_max_single_file_bytes,
                max_total_uncompressed_bytes=settings.tca_zip_max_total_uncompressed_bytes,
                max_ratio=settings.tca_zip_max_ratio,
                max_files=settings.tca_scan_max_files,
            )
        except tca_zip.ZipSafetyError as exc:
            scan.errors = json.dumps([str(exc)], ensure_ascii=False)
            TcaScanSnapshotRepository.update_fields(scan, status="rejected", completed_at=_now())
            return scan

        inventory = tca_inventory.build_inventory(
            tmp_dir,
            max_file_bytes=settings.tca_scan_max_file_bytes,
            max_files=settings.tca_scan_max_files,
        )
        evidence_count = _register_evidence(session, project, scan, inventory)
        kp_candidates, llm_error, kp_warning = _extract_knowledge_points(
            project, inventory
        )
        kp_count = _register_knowledge_points(session, project, scan, kp_candidates)
        # kp_count 记项目知识点总数（而非本次新增数）：复扫同一 ZIP 时新增为 0，
        # 但扫描详情应如实反映项目当前知识点规模（验收报告 P1-6）。
        kp_count = len(
            TcaKnowledgePointRepository.list_by_project(
                session, project.project_id, project.owner_key, limit=10000
            )
        )

        diff = _diff_with_previous(session, project, owner_key, inventory, scan)
        summary = {
            "files": inventory.stats.get("files", 0),
            "symbols": inventory.stats.get("symbols", 0),
            "test_files": inventory.stats.get("test_files", 0),
            "python_parse_errors": inventory.stats.get("python_parse_errors", 0),
            "skipped_sensitive": len(result.skipped_sensitive),
            "skipped_excluded": len(result.skipped_excluded),
        }
        status = SCAN_COMPLETED
        errors: list[str] = list(result.errors)
        if llm_error:
            status = SCAN_INVENTORY_ONLY
            errors.append(llm_error)
        if kp_warning:
            # 候选全部被 ID 校验过滤：扫描本身成功，但知识点提取实际失败，必须可见（P0-1）
            errors.append(kp_warning)

        TcaScanSnapshotRepository.update_fields(
            scan,
            status=status,
            completed_at=_now(),
            skipped_files=len(result.skipped_sensitive) + len(result.skipped_excluded),
            file_count=summary["files"],
            symbol_count=summary["symbols"],
            evidence_count=evidence_count,
            kp_count=kp_count,
            file_index=json.dumps(
                [f.path for f in inventory.files], ensure_ascii=False
            ),
            diff_summary=json.dumps(
                {
                    "summary": summary,
                    "diff": diff,
                    "skipped_sample": {
                        "sensitive": result.skipped_sensitive[:50],
                        "excluded": result.skipped_excluded[:50],
                    },
                },
                ensure_ascii=False,
            ),
            errors=json.dumps(errors, ensure_ascii=False),
        )
        TcaProjectRepository.update(
            session, project, scan_status=status, snapshot_hash=_sha256(zip_bytes)
        )
        return scan
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _now():
    from datetime import datetime, timezone

    return datetime.now(timezone.utc)


def _register_evidence(
    session: Session,
    project: TcaProject,
    scan: TcaScanSnapshot,
    inventory: tca_inventory.Inventory,
) -> int:
    """证据登记（§10.2）：代码/测试/文档/依赖四类；同键幂等。"""
    count = 0
    for inv_file in inventory.files:
        if inv_file.language not in {"python", "js", "ts", "vue"} or inv_file.is_readme:
            continue
        evidence_type = "test" if inv_file.is_test else "code"
        for symbol in inv_file.symbols:
            if symbol.kind in {"import", "js_symbol"}:
                evidence_type_for = "dependency" if symbol.kind == "import" else "code"
            else:
                evidence_type_for = evidence_type
            dup = TcaEvidenceRepository.find_duplicate(
                session,
                project.project_id,
                scan.scan_id,
                inv_file.path,
                symbol.name,
                symbol.line_start,
                symbol.line_end,
            )
            if dup is not None:
                continue
            TcaEvidenceRepository.create(
                session,
                evidence_id=_new_id("ev"),
                project_id=project.project_id,
                owner_key=project.owner_key,
                scan_id=scan.scan_id,
                file_path=inv_file.path,
                symbol=symbol.name,
                line_start=symbol.line_start,
                line_end=symbol.line_end,
                evidence_type=evidence_type_for,
                category="implementation",
                fact_status="VERIFIED",
                content_hash="",
            )
            count += 1
    return count


def _extract_knowledge_points(
    project: TcaProject, inventory: tca_inventory.Inventory
) -> tuple[list[dict[str, Any]], str, str]:
    """LLM 知识点候选（§7.4）；失败返回 ([], 错误说明, "")，不抛。

    返回三元组：(候选, llm 错误, 告警)。告警用于「LLM 有输出但候选全部被
    knowledge_id 格式校验过滤」——不静默成功（验收报告 P0-1）。
    """
    if not settings.tca_llm_kp_enabled:
        return [], "LLM 知识点提取已关闭（TCA_LLM_KP_ENABLED=false）", ""
    if not inventory.files:
        return [], "清点结果为空，无知识点可提取", ""

    try:
        from app.core.llm_factory import build_chat_llm

        llm = build_chat_llm(
            settings.llm_small_model,
            temperature=tca_scan_prompt.SCAN_TEMPERATURE,
            enable_thinking=False,
            max_tokens=tca_scan_prompt.SCAN_MAX_TOKENS,
            timeout=settings.llm_request_timeout,
        )
        user_prompt = tca_scan_prompt.build_scan_prompt(
            project.slug, inventory.to_dict(), inventory.readme_contexts
        )
        raw = llm.invoke([{"role": "system", "content": tca_scan_prompt.SYSTEM_PROMPT},
                          {"role": "user", "content": user_prompt}])
        text = getattr(raw, "content", raw)
        if isinstance(text, list):  # 少数客户端返回 message 列表
            text = " ".join(
                str(getattr(m, "content", m) if not isinstance(m, str) else m)
                for m in text
            )
        candidates, filtered = tca_scan_prompt.parse_kp_candidates_with_stats(str(text))
        if not candidates and filtered > 0:
            return [], "", (
                f"LLM 输出了 {filtered} 条知识点候选，但 knowledge_id 全部未通过格式校验"
                "（应形如 <项目slug>.<领域>.<主题>，段内允许字母数字、连字符与下划线），"
                "已丢弃；请检查项目 slug 与出题提示词"
            )
        return candidates, "", ""
    except Exception as exc:  # noqa: BLE001 LLM 失败不得拖垮扫描
        logger.warning("TCA 知识点提取失败（%s）：%s", type(exc).__name__, exc)
        return [], f"LLM 知识点提取失败：{type(exc).__name__}: {exc}", ""


def _register_knowledge_points(
    session: Session,
    project: TcaProject,
    scan: TcaScanSnapshot,
    candidates: list[dict[str, Any]],
) -> int:
    """知识点入库：新 KP 一律 personal_level=L0、review_status=draft（§7.4）。"""
    count = 0
    for candidate in candidates:
        dup = TcaKnowledgePointRepository.get_by_knowledge_id(
            session, candidate["knowledge_id"]
        )
        if dup is not None:
            continue
        TcaKnowledgePointRepository.create(
            session,
            knowledge_id=candidate["knowledge_id"],
            project_id=project.project_id,
            owner_key=project.owner_key,
            scan_id=scan.scan_id,
            domain=candidate["domain"],
            topic_slug=candidate["topic_slug"],
            title=candidate["title"],
            importance=candidate["importance"],
            interview_relevance=candidate["interview_relevance"],
            project_usage=candidate["project_usage"],
            concepts_to_assess=json.dumps(candidate["concepts_to_assess"], ensure_ascii=False),
            source_evidence_ids=json.dumps(candidate["source_evidence_ids"], ensure_ascii=False),
            implementation_status="present",
            verification_status="unverified",
            personal_level="L0",
            review_status="draft",
        )
        count += 1
    return count


def _diff_with_previous(
    session: Session,
    project: TcaProject,
    owner_key: str,
    inventory: tca_inventory.Inventory,
    current: TcaScanSnapshot,
) -> dict:
    """与项目上一快照比较（§7.4）：按文件索引做真实集合 diff。

    当前扫描刚 flush 进 session，latest 会命中自己，所以取两条后跳过当前。
    """
    rows = TcaScanSnapshotRepository.list_by_project(
        session, project.project_id, owner_key, limit=2
    )
    previous = next((r for r in rows if r.scan_id != current.scan_id), None)
    if previous is None:
        return {
            "added_file_count": 0,
            "removed_file_count": 0,
            "changed_file_count": 0,
            "added_files": [],
            "removed_files": [],
            "changed_files": [],
            "note": "首次扫描，无上一快照",
        }
    try:
        old_paths = set(json.loads(previous.file_index or "[]"))
    except json.JSONDecodeError:
        old_paths = set()
    new_paths = {f.path for f in inventory.files}
    added = sorted(new_paths - old_paths)
    removed = sorted(old_paths - new_paths)
    return {
        "added_file_count": len(added),
        "removed_file_count": len(removed),
        "changed_file_count": 0,
        "added_files": added[:100],
        "removed_files": removed[:100],
        "changed_files": [],
        "note": "文件集合 diff；符号级变化见各快照清单",
    }


def get_scan_detail(session: Session, scan: TcaScanSnapshot) -> dict:
    """扫描详情：状态 + 统计 + diff + 跳过样本。"""
    try:
        payload = json.loads(scan.diff_summary or "{}")
    except json.JSONDecodeError:
        payload = {}
    return {
        "scan_id": scan.scan_id,
        "status": scan.status,
        "started_at": scan.started_at,
        "completed_at": scan.completed_at,
        "skipped_files": scan.skipped_files,
        "errors": json.loads(scan.errors or "[]"),
        "file_count": scan.file_count,
        "symbol_count": scan.symbol_count,
        "evidence_count": scan.evidence_count,
        "kp_count": scan.kp_count,
        "summary": payload.get("summary", {}),
        "diff": payload.get("diff", {}),
        "skipped_sample": payload.get("skipped_sample", {}),
        "evidences": [
            {
                "evidence_id": e.evidence_id,
                "file_path": e.file_path,
                "symbol": e.symbol,
                "line_start": e.line_start,
                "line_end": e.line_end,
                "evidence_type": e.evidence_type,
            }
            for e in TcaEvidenceRepository.list_by_scan(session, scan.scan_id)
        ],
    }


def list_knowledge_points(
    session: Session, project: TcaProject, owner_key: str, *, review_status: str | None = None
) -> list[TcaKnowledgePoint]:
    return TcaKnowledgePointRepository.list_by_project(
        session, project.project_id, owner_key, review_status=review_status
    )


def update_knowledge_point(
    session: Session, entity: TcaKnowledgePoint, updates: dict[str, Any]
) -> TcaKnowledgePoint:
    """人工审核：review_status / personal_level / title（§7.4）。"""
    allowed = {"review_status", "personal_level", "title", "importance", "project_usage"}
    kwargs = {k: v for k, v in updates.items() if k in allowed}
    if "review_status" in kwargs and kwargs["review_status"] not in {
        "draft", "confirmed", "ignored", "stale"
    }:
        raise ValueError(f"非法 review_status：{kwargs['review_status']}")
    if "personal_level" in kwargs and kwargs["personal_level"] not in {
        "L0", "L1", "L2", "L3", "L4"
    }:
        raise ValueError(f"非法 personal_level：{kwargs['personal_level']}")
    return TcaKnowledgePointRepository.update_review(session, entity, **kwargs)


def get_evidence(session: Session, evidence_id: str, owner_key: str) -> TcaEvidence | None:
    entity = TcaEvidenceRepository.get_by_evidence_id(session, evidence_id)
    if entity is None or (owner_key != "*" and entity.owner_key != owner_key):
        return None
    return entity
