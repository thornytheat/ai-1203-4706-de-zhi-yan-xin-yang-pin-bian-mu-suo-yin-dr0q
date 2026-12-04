"""M8 来件核准与实物放行服务：盒粒度裁决、首次裁决幂等回放与可取样范围检索。"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Iterable, Mapping

from core_sample_index.core_repository import CoreCatalogStore, now_utc_stamp
from core_sample_index.depth_interval_search import compute_half_open_overlap
from core_sample_index.submission_approval.contracts import (
    AdjudicationDecision,
    ApprovalForm,
    ApprovalRecordInput,
    DepthRange,
    HeldRecordDetail,
    SamplableRange,
    SamplableReport,
    WithheldRange,
)

EPSILON_M = 1e-9

DECISION_RELEASED = "RELEASED"
DECISION_HELD = "HELD"

HOLD_BOX_UNLOCATABLE = "BOX_UNLOCATABLE"
HOLD_OVERLAP_APPROVED = "OVERLAP_APPROVED"

STATUS_RELEASED = "RELEASED"
STATUS_PARTIAL_RELEASE = "PARTIAL_RELEASE"
STATUS_HELD = "HELD"


def merge_half_open_ranges(intervals: Iterable[tuple[float, float]]) -> tuple[DepthRange, ...]:
    """合并相互重叠或端点相接的半开区间，保证相邻分段不重不漏、总米数守恒。"""
    cleaned = sorted(
        (float(top), float(bottom))
        for top, bottom in intervals
        if float(bottom) - float(top) > EPSILON_M
    )
    merged: list[list[float]] = []
    for top, bottom in cleaned:
        if merged and top <= merged[-1][1] + EPSILON_M:
            merged[-1][1] = max(merged[-1][1], bottom)
        else:
            merged.append([top, bottom])
    return tuple(DepthRange(top_m=top, bottom_m=bottom) for top, bottom in merged)


def _coerce_float(value: Any, field: str) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        raise ValueError(f"INVALID_NUMERIC_FIELD:{field}={value!r}") from None


def _coerce_optional_float(value: Any, field: str) -> float | None:
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    return _coerce_float(value, field)


def parse_approval_form(payload: Mapping[str, Any]) -> ApprovalForm:
    """解析并校验来件核准单载荷，非法输入抛出带诊断码的 ValueError。"""
    if not isinstance(payload, Mapping):
        raise ValueError("APPROVAL_FORM_MUST_BE_OBJECT")
    form_id = str(payload.get("form_id") or "").strip()
    if not form_id:
        raise ValueError("FORM_ID_REQUIRED")
    borehole_id = str(payload.get("borehole_id") or "").strip().upper()
    if not borehole_id:
        raise ValueError("BOREHOLE_ID_REQUIRED")
    raw_records = payload.get("records")
    if not isinstance(raw_records, (list, tuple)) or not raw_records:
        raise ValueError("FORM_RECORDS_REQUIRED")

    records: list[ApprovalRecordInput] = []
    seen_ids: set[str] = set()
    for idx, raw in enumerate(raw_records, 1):
        if not isinstance(raw, Mapping):
            raise ValueError(f"FORM_RECORD_MUST_BE_OBJECT:index={idx}")
        sample_id = str(raw.get("sample_id") or "").strip()
        if not sample_id:
            raise ValueError(f"SAMPLE_ID_REQUIRED:index={idx}")
        if sample_id in seen_ids:
            raise ValueError(f"DUPLICATE_SAMPLE_ID_IN_FORM:{sample_id}")
        seen_ids.add(sample_id)

        top_m = _coerce_float(raw.get("top_m"), f"records[{idx}].top_m")
        bottom_m = _coerce_float(raw.get("bottom_m"), f"records[{idx}].bottom_m")
        if top_m < 0.0:
            raise ValueError(f"NEGATIVE_TOP_DEPTH:{sample_id}")
        if bottom_m - top_m <= EPSILON_M:
            raise ValueError(f"INVALID_DEPTH_INTERVAL:{sample_id}[{top_m},{bottom_m})")

        box_id = str(raw.get("box_id") or "").strip()
        box_top = _coerce_optional_float(raw.get("box_top_m"), f"records[{idx}].box_top_m")
        box_bottom = _coerce_optional_float(raw.get("box_bottom_m"), f"records[{idx}].box_bottom_m")
        if box_id and (box_top is None) != (box_bottom is None):
            raise ValueError(f"BOX_RANGE_INCOMPLETE:{sample_id}")
        if box_id and box_top is not None and box_bottom is not None:
            if box_bottom - box_top <= EPSILON_M:
                raise ValueError(f"INVALID_BOX_RANGE:{sample_id}[{box_top},{box_bottom})")

        records.append(
            ApprovalRecordInput(
                sample_id=sample_id,
                top_m=top_m,
                bottom_m=bottom_m,
                box_id=box_id,
                box_top_m=box_top if box_id else None,
                box_bottom_m=box_bottom if box_id else None,
                lithology=str(raw.get("lithology") or "").strip(),
            )
        )

    return ApprovalForm(
        form_id=form_id,
        borehole_id=borehole_id,
        submitted_by=str(payload.get("submitted_by") or "").strip() or "unknown_submitter",
        note=str(payload.get("note") or "").strip(),
        records=tuple(records),
    )


def compute_form_sha256(form: ApprovalForm) -> str:
    """对核准单规范化载荷生成确定性 SHA-256，用于识别重试载荷是否与首次一致。"""
    canonical = json.dumps(form.as_dict(), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class SubmissionApprovalService:
    """来件核准服务：按原盒粒度裁决放行/扣留，持久化首次裁决并支持幂等回放。"""

    def __init__(self, store: CoreCatalogStore) -> None:
        self.store = store

    # ------------------------------------------------------------------
    # 裁决结果序列化
    # ------------------------------------------------------------------

    @staticmethod
    def _decision_to_document(decision: AdjudicationDecision) -> dict[str, Any]:
        return {
            "form_id": decision.form_id,
            "borehole_id": decision.borehole_id,
            "status": decision.status,
            "released_sample_ids": list(decision.released_sample_ids),
            "held_records": [item.as_dict() for item in decision.held_records],
            "release_ranges": [item.as_dict() for item in decision.release_ranges],
            "adjudicated_at": decision.adjudicated_at,
        }

    @staticmethod
    def _decision_from_document(doc: Mapping[str, Any]) -> AdjudicationDecision:
        return AdjudicationDecision(
            form_id=str(doc["form_id"]),
            borehole_id=str(doc["borehole_id"]),
            status=str(doc["status"]),
            released_sample_ids=tuple(str(sid) for sid in doc.get("released_sample_ids", ())),
            held_records=tuple(
                HeldRecordDetail(
                    sample_id=str(item["sample_id"]),
                    box_id=str(item["box_id"]),
                    top_m=float(item["top_m"]),
                    bottom_m=float(item["bottom_m"]),
                    hold_reason=str(item["hold_reason"]),
                    conflict_with=tuple(str(sid) for sid in item.get("conflict_with", ())),
                )
                for item in doc.get("held_records", ())
            ),
            release_ranges=tuple(
                DepthRange(top_m=float(item["top_m"]), bottom_m=float(item["bottom_m"]))
                for item in doc.get("release_ranges", ())
            ),
            adjudicated_at=str(doc["adjudicated_at"]),
            idempotent_replay=False,
            payload_mismatch=False,
        )

    # ------------------------------------------------------------------
    # 核准单提交与幂等回放
    # ------------------------------------------------------------------

    def submit_form(self, form: ApprovalForm) -> AdjudicationDecision:
        """提交来件核准单；同一 form_id 超时重试时返回首次裁决，不新增核准记录。"""
        payload_hash = compute_form_sha256(form)
        with self.store.write_session() as conn:
            existing = conn.execute(
                "SELECT payload_sha256, decision_json FROM approval_adjudications WHERE form_id = ?",
                (form.form_id,),
            ).fetchone()
            if existing is not None:
                # 幂等回放：直接返回首次裁决，绝不重复落库
                decision = self._decision_from_document(json.loads(str(existing["decision_json"])))
                return decision._replace(
                    idempotent_replay=True,
                    payload_mismatch=str(existing["payload_sha256"]) != payload_hash,
                )

            approved_rows = conn.execute(
                """
                SELECT sample_id, box_id, top_m, bottom_m
                FROM approval_records
                WHERE borehole_id = ? AND decision = ?
                ORDER BY top_m ASC, sample_id ASC
                """,
                (form.borehole_id, DECISION_RELEASED),
            ).fetchall()

            record_rows, decision = self._build_adjudication(form, approved_rows)
            for row in record_rows:
                conn.execute(
                    """
                    INSERT INTO approval_records
                    (form_id, sample_id, borehole_id, top_m, bottom_m, box_id,
                     box_top_m, box_bottom_m, lithology, decision, hold_reason,
                     conflict_with_json, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    row,
                )
            conn.execute(
                """
                INSERT INTO approval_adjudications
                (form_id, borehole_id, submitted_by, note, status,
                 released_count, held_count, payload_sha256, decision_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    form.form_id,
                    form.borehole_id,
                    form.submitted_by,
                    form.note,
                    decision.status,
                    len(decision.released_sample_ids),
                    len(decision.held_records),
                    payload_hash,
                    json.dumps(self._decision_to_document(decision), ensure_ascii=False),
                    decision.adjudicated_at,
                ),
            )
            return decision

    def _build_adjudication(
        self,
        form: ApprovalForm,
        approved_rows: Iterable[Mapping[str, Any]],
    ) -> tuple[list[tuple[Any, ...]], AdjudicationDecision]:
        """按原盒粒度裁决：盒区间与已核准归属有任一米数重合即整盒扣留，不做深度劈盒。"""
        stamp = now_utc_stamp()
        approved = [
            (str(row["sample_id"]), float(row["top_m"]), float(row["bottom_m"]))
            for row in approved_rows
        ]

        rulings: dict[str, tuple[str, str, tuple[str, ...]]] = {}
        box_groups: dict[str, list[ApprovalRecordInput]] = {}
        for rec in form.records:
            if rec.box_id:
                box_groups.setdefault(rec.box_id, []).append(rec)
            else:
                # 无原盒号 → 实物不可定位，直接扣留
                rulings[rec.sample_id] = (DECISION_HELD, HOLD_BOX_UNLOCATABLE, ())

        for box_id in sorted(box_groups):
            members = box_groups[box_id]
            # 原盒范围以原始编录为准：声明盒界与盒内各段编录区间的并集
            box_top = min(
                [m.top_m for m in members]
                + [m.box_top_m for m in members if m.box_top_m is not None]
            )
            box_bottom = max(
                [m.bottom_m for m in members]
                + [m.box_bottom_m for m in members if m.box_bottom_m is not None]
            )
            conflicts = sorted(
                {
                    sample_id
                    for sample_id, app_top, app_bottom in approved
                    if compute_half_open_overlap(box_top, box_bottom, app_top, app_bottom) > 0.0
                }
            )
            for member in members:
                if conflicts:
                    # 盒内任一段与已核准归属重合 → 整盒扣留，待核记录不改已核准归属
                    rulings[member.sample_id] = (
                        DECISION_HELD,
                        HOLD_OVERLAP_APPROVED,
                        tuple(conflicts),
                    )
                else:
                    rulings[member.sample_id] = (DECISION_RELEASED, "", ())

        record_rows: list[tuple[Any, ...]] = []
        released_ids: list[str] = []
        held_details: list[HeldRecordDetail] = []
        released_intervals: list[tuple[float, float]] = []

        for rec in form.records:
            decision, reason, conflicts = rulings[rec.sample_id]
            record_rows.append(
                (
                    form.form_id,
                    rec.sample_id,
                    form.borehole_id,
                    rec.top_m,
                    rec.bottom_m,
                    rec.box_id,
                    rec.box_top_m,
                    rec.box_bottom_m,
                    rec.lithology,
                    decision,
                    reason,
                    json.dumps(list(conflicts), ensure_ascii=False),
                    stamp,
                )
            )
            if decision == DECISION_RELEASED:
                released_ids.append(rec.sample_id)
                released_intervals.append((rec.top_m, rec.bottom_m))
            else:
                held_details.append(
                    HeldRecordDetail(
                        sample_id=rec.sample_id,
                        box_id=rec.box_id,
                        top_m=rec.top_m,
                        bottom_m=rec.bottom_m,
                        hold_reason=reason,
                        conflict_with=conflicts,
                    )
                )

        if not held_details:
            status = STATUS_RELEASED
        elif not released_ids:
            status = STATUS_HELD
        else:
            status = STATUS_PARTIAL_RELEASE

        decision_obj = AdjudicationDecision(
            form_id=form.form_id,
            borehole_id=form.borehole_id,
            status=status,
            released_sample_ids=tuple(released_ids),
            held_records=tuple(held_details),
            release_ranges=merge_half_open_ranges(released_intervals),
            adjudicated_at=stamp,
            idempotent_replay=False,
            payload_mismatch=False,
        )
        return record_rows, decision_obj

    # ------------------------------------------------------------------
    # 裁决查询
    # ------------------------------------------------------------------

    def fetch_decision(self, form_id: str) -> AdjudicationDecision | None:
        """按核准单号读取已持久化的首次裁决，不存在时返回 None。"""
        row = self.store.query_single(
            "SELECT decision_json FROM approval_adjudications WHERE form_id = ?",
            (form_id.strip(),),
        )
        if row is None:
            return None
        return self._decision_from_document(json.loads(str(row["decision_json"])))

    def list_adjudications(self, limit: int = 50) -> list[dict[str, Any]]:
        """按提交时间倒序列出核准单裁决摘要。"""
        rows = self.store.query_rows(
            """
            SELECT form_id, borehole_id, submitted_by, status,
                   released_count, held_count, created_at
            FROM approval_adjudications
            ORDER BY rowid DESC LIMIT ?
            """,
            (max(1, int(limit)),),
        )
        return [
            {
                "form_id": str(row["form_id"]),
                "borehole_id": str(row["borehole_id"]),
                "submitted_by": str(row["submitted_by"]),
                "status": str(row["status"]),
                "released_count": int(row["released_count"]),
                "held_count": int(row["held_count"]),
                "created_at": str(row["created_at"]),
            }
            for row in rows
        ]

    def count_records(self) -> tuple[int, int]:
        """返回（核准记录条数, 核准单数），用于校验幂等重试不产生新增记录。"""
        rec = self.store.query_single("SELECT COUNT(*) AS cnt FROM approval_records")
        adj = self.store.query_single("SELECT COUNT(*) AS cnt FROM approval_adjudications")
        return (
            int(rec["cnt"]) if rec is not None else 0,
            int(adj["cnt"]) if adj is not None else 0,
        )

    # ------------------------------------------------------------------
    # 可取样范围检索
    # ------------------------------------------------------------------

    def query_samplable(self, borehole_id: str, top_m: float, bottom_m: float) -> SamplableReport:
        """输出孔深窗内可取样范围；扣留或实物不可定位的孔段一律不作为可取样范围返回。"""
        target = borehole_id.strip().upper()
        if not target:
            raise ValueError("BOREHOLE_ID_REQUIRED")
        q_top = float(top_m)
        q_bottom = float(bottom_m)
        if q_top < 0.0:
            raise ValueError("NEGATIVE_TOP_DEPTH")
        if q_bottom - q_top <= EPSILON_M:
            raise ValueError("INVALID_HALF_OPEN_WINDOW")

        rows = self.store.query_rows(
            """
            SELECT sample_id, box_id, top_m, bottom_m, decision, hold_reason
            FROM approval_records
            WHERE borehole_id = ? AND top_m < ? AND bottom_m > ?
            ORDER BY top_m ASC, sample_id ASC
            """,
            (target, q_bottom, q_top),
        )
        released = [
            row for row in rows
            if str(row["decision"]) == DECISION_RELEASED and str(row["box_id"])
        ]
        held = [row for row in rows if str(row["decision"]) == DECISION_HELD]

        return SamplableReport(
            borehole_id=target,
            query_top_m=q_top,
            query_bottom_m=q_bottom,
            samplable_ranges=self._build_samplable_ranges(released, q_top, q_bottom),
            withheld_ranges=self._build_withheld_ranges(held, q_top, q_bottom),
        )

    @staticmethod
    def _clip(row: Mapping[str, Any], q_top: float, q_bottom: float) -> tuple[float, float]:
        return (
            max(float(row["top_m"]), q_top),
            min(float(row["bottom_m"]), q_bottom),
        )

    def _build_samplable_ranges(
        self,
        released_rows: list[Mapping[str, Any]],
        q_top: float,
        q_bottom: float,
    ) -> tuple[SamplableRange, ...]:
        """合并已放行且实物可定位的半开区间，并回溯各合并段的贡献样品与原盒。"""
        clipped = [self._clip(row, q_top, q_bottom) for row in released_rows]
        merged = merge_half_open_ranges(clipped)
        ranges: list[SamplableRange] = []
        for span in merged:
            sample_ids: set[str] = set()
            box_ids: set[str] = set()
            for row, (r_top, r_bottom) in zip(released_rows, clipped):
                touches = abs(r_bottom - span.top_m) <= EPSILON_M or abs(span.bottom_m - r_top) <= EPSILON_M
                overlaps = compute_half_open_overlap(r_top, r_bottom, span.top_m, span.bottom_m) > 0.0
                if overlaps or touches:
                    sample_ids.add(str(row["sample_id"]))
                    box_ids.add(str(row["box_id"]))
            ranges.append(
                SamplableRange(
                    top_m=span.top_m,
                    bottom_m=span.bottom_m,
                    sample_ids=tuple(sorted(sample_ids)),
                    box_ids=tuple(sorted(box_ids)),
                )
            )
        return tuple(ranges)

    def _build_withheld_ranges(
        self,
        held_rows: list[Mapping[str, Any]],
        q_top: float,
        q_bottom: float,
    ) -> tuple[WithheldRange, ...]:
        """合并孔深窗内被扣留的区间，保留扣留原因以便解释为何不可取样。"""
        clipped = [self._clip(row, q_top, q_bottom) for row in held_rows]
        merged = merge_half_open_ranges(clipped)
        ranges: list[WithheldRange] = []
        for span in merged:
            reasons: set[str] = set()
            sample_ids: set[str] = set()
            box_ids: set[str] = set()
            for row, (r_top, r_bottom) in zip(held_rows, clipped):
                touches = abs(r_bottom - span.top_m) <= EPSILON_M or abs(span.bottom_m - r_top) <= EPSILON_M
                overlaps = compute_half_open_overlap(r_top, r_bottom, span.top_m, span.bottom_m) > 0.0
                if overlaps or touches:
                    reasons.add(str(row["hold_reason"]))
                    sample_ids.add(str(row["sample_id"]))
                    if str(row["box_id"]):
                        box_ids.add(str(row["box_id"]))
            ranges.append(
                WithheldRange(
                    top_m=span.top_m,
                    bottom_m=span.bottom_m,
                    hold_reasons=tuple(sorted(reasons)),
                    sample_ids=tuple(sorted(sample_ids)),
                    box_ids=tuple(sorted(box_ids)),
                )
            )
        return tuple(ranges)
