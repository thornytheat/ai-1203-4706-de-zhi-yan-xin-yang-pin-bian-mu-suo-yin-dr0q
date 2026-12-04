"""M8 来件核准与实物放行的数据契约定义（采用不可变 NamedTuple）。"""

from __future__ import annotations

from typing import Any, NamedTuple


class ApprovalRecordInput(NamedTuple):
    """核准单内单条编录记录：携带原盒定位信息，盒号为空表示实物不可定位。"""

    sample_id: str
    top_m: float
    bottom_m: float
    box_id: str
    box_top_m: float | None
    box_bottom_m: float | None
    lithology: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "sample_id": self.sample_id,
            "top_m": self.top_m,
            "bottom_m": self.bottom_m,
            "box_id": self.box_id,
            "box_top_m": self.box_top_m,
            "box_bottom_m": self.box_bottom_m,
            "lithology": self.lithology,
        }


class ApprovalForm(NamedTuple):
    """岩芯编目来件核准单；form_id 为幂等键，超时重试返回首次裁决且不新增记录。"""

    form_id: str
    borehole_id: str
    submitted_by: str
    note: str
    records: tuple[ApprovalRecordInput, ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            "form_id": self.form_id,
            "borehole_id": self.borehole_id,
            "submitted_by": self.submitted_by,
            "note": self.note,
            "records": [rec.as_dict() for rec in self.records],
        }


class DepthRange(NamedTuple):
    """半开孔深区间 [top_m, bottom_m)，与全链路半开语义保持一致。"""

    top_m: float
    bottom_m: float

    def as_dict(self) -> dict[str, Any]:
        return {"top_m": self.top_m, "bottom_m": self.bottom_m}


class HeldRecordDetail(NamedTuple):
    """被扣留编录记录的诊断明细：扣留原因与冲突的已核准样品归属。"""

    sample_id: str
    box_id: str
    top_m: float
    bottom_m: float
    hold_reason: str
    conflict_with: tuple[str, ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            "sample_id": self.sample_id,
            "box_id": self.box_id,
            "top_m": self.top_m,
            "bottom_m": self.bottom_m,
            "hold_reason": self.hold_reason,
            "conflict_with": list(self.conflict_with),
        }


class AdjudicationDecision(NamedTuple):
    """核准单裁决结果：盒粒度放行范围与扣留明细；持久化后支持超时重试幂等回放。"""

    form_id: str
    borehole_id: str
    status: str
    released_sample_ids: tuple[str, ...]
    held_records: tuple[HeldRecordDetail, ...]
    release_ranges: tuple[DepthRange, ...]
    adjudicated_at: str
    idempotent_replay: bool
    payload_mismatch: bool

    def as_dict(self) -> dict[str, Any]:
        return {
            "form_id": self.form_id,
            "borehole_id": self.borehole_id,
            "status": self.status,
            "released_sample_ids": list(self.released_sample_ids),
            "released_count": len(self.released_sample_ids),
            "held_records": [item.as_dict() for item in self.held_records],
            "held_count": len(self.held_records),
            "release_ranges": [item.as_dict() for item in self.release_ranges],
            "adjudicated_at": self.adjudicated_at,
            "idempotent_replay": self.idempotent_replay,
            "payload_mismatch": self.payload_mismatch,
        }


class SamplableRange(NamedTuple):
    """孔深窗内可取样的半开区间及其贡献样品与原盒（均已核准放行且实物可定位）。"""

    top_m: float
    bottom_m: float
    sample_ids: tuple[str, ...]
    box_ids: tuple[str, ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            "top_m": self.top_m,
            "bottom_m": self.bottom_m,
            "sample_ids": list(self.sample_ids),
            "box_ids": list(self.box_ids),
        }


class WithheldRange(NamedTuple):
    """孔深窗内被扣留、不得作为可取样范围返回的半开区间及扣留原因。"""

    top_m: float
    bottom_m: float
    hold_reasons: tuple[str, ...]
    sample_ids: tuple[str, ...]
    box_ids: tuple[str, ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            "top_m": self.top_m,
            "bottom_m": self.bottom_m,
            "hold_reasons": list(self.hold_reasons),
            "sample_ids": list(self.sample_ids),
            "box_ids": list(self.box_ids),
        }


class SamplableReport(NamedTuple):
    """钻孔孔深窗可取样范围报告：仅覆盖已核准放行且实物可定位的孔段。"""

    borehole_id: str
    query_top_m: float
    query_bottom_m: float
    samplable_ranges: tuple[SamplableRange, ...]
    withheld_ranges: tuple[WithheldRange, ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            "borehole_id": self.borehole_id,
            "query_top_m": self.query_top_m,
            "query_bottom_m": self.query_bottom_m,
            "samplable_ranges": [item.as_dict() for item in self.samplable_ranges],
            "withheld_ranges": [item.as_dict() for item in self.withheld_ranges],
        }
