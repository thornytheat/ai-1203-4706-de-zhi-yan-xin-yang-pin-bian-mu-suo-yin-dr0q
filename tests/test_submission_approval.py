"""M8 来件核准与实物放行：盒粒度裁决、幂等回放、已核准归属保护与可取样范围检索测试。"""

from __future__ import annotations

import io
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stdout
from pathlib import Path

from core_sample_index.catalog_orchestrator import CoreCatalogOrchestrator
from core_sample_index.console_app import run_entrypoint
from core_sample_index.core_repository import CoreCatalogStore
from core_sample_index.http_service import CoreIndexHTTPServer
from core_sample_index.submission_approval import (
    HOLD_BOX_UNLOCATABLE,
    HOLD_OVERLAP_APPROVED,
    STATUS_PARTIAL_RELEASE,
    STATUS_RELEASED,
    SubmissionApprovalService,
    merge_half_open_ranges,
    parse_approval_form,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SAMPLE_DIR = PROJECT_ROOT / "sample_data"
CONFIG_DIR = PROJECT_ROOT / "configs"


def _record(
    sample_id: str,
    top: float,
    bottom: float,
    box_id: str = "",
    box_top: float | None = None,
    box_bottom: float | None = None,
    lithology: str = "测试岩性",
) -> dict:
    return {
        "sample_id": sample_id,
        "top_m": top,
        "bottom_m": bottom,
        "box_id": box_id,
        "box_top_m": box_top,
        "box_bottom_m": box_bottom,
        "lithology": lithology,
    }


def _form_payload(form_id: str, records: list[dict], borehole: str = "ZK-204") -> dict:
    return {
        "form_id": form_id,
        "borehole_id": borehole,
        "submitted_by": "geologist_test",
        "note": "单元测试核准单",
        "records": records,
    }


class TestSubmissionApproval(unittest.TestCase):
    """覆盖来件核准裁决、幂等回放、归属保护与可取样范围输出。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "approval.sqlite3"
        self.archive_dir = Path(self._tmp.name) / "lineage_snaps"
        self.orchestrator = CoreCatalogOrchestrator(
            db_file=self.db_path,
            archive_dir=self.archive_dir,
            stratigraphy_cfg_path=CONFIG_DIR / "stratigraphy_rules.json",
            rerank_cfg_path=CONFIG_DIR / "rerank_profile.json",
        )
        self.service: SubmissionApprovalService = self.orchestrator.approvals

    def tearDown(self) -> None:
        self._tmp.cleanup()

    # --------------------------------------------------------------
    # 测试夹具：首批核准单 A 与局部重合来件核准单 B
    # --------------------------------------------------------------

    def _submit_form_a(self) -> dict:
        form = parse_approval_form(_form_payload(
            "APF-TEST-A",
            [
                _record("CORE-A-001", 0.0, 120.0, "BX-001", 0.0, 120.0),
                _record("CORE-A-002", 120.0, 215.0, "BX-002", 120.0, 215.0),
            ],
        ))
        return self.orchestrator.submit_approval_form(form)

    def _submit_form_b(self) -> dict:
        form = parse_approval_form(_form_payload(
            "APF-TEST-B",
            [
                # BX-009 原盒跨 200-340m，与已核准的 [120,215) 在 [200,215) 重合
                _record("CORE-B-001", 200.0, 270.0, "BX-009", 200.0, 340.0),
                _record("CORE-B-002", 270.0, 340.0, "BX-009", 200.0, 340.0),
                _record("CORE-B-003", 340.0, 468.5, "BX-010", 340.0, 468.5),
                # 无原盒号 → 实物不可定位
                _record("CORE-B-004", 468.5, 590.0, ""),
            ],
        ))
        return self.orchestrator.submit_approval_form(form)

    def _released_rows(self, borehole: str = "ZK-204") -> list[dict]:
        return self.orchestrator.store.query_rows(
            "SELECT * FROM approval_records WHERE borehole_id = ? AND decision = 'RELEASED' "
            "ORDER BY top_m ASC, sample_id ASC",
            (borehole,),
        )

    # --------------------------------------------------------------
    # 裁决行为
    # --------------------------------------------------------------

    def test_partial_overlap_releases_only_box_granular_clear_ranges(self) -> None:
        dec_a = self._submit_form_a()["decision"]
        self.assertEqual(dec_a["status"], STATUS_RELEASED)
        # 相邻半开区间 [0,120) 与 [120,215) 合并放行且不重不漏
        self.assertEqual(dec_a["release_ranges"], [{"top_m": 0.0, "bottom_m": 215.0}])

        dec_b = self._submit_form_b()["decision"]
        self.assertEqual(dec_b["status"], STATUS_PARTIAL_RELEASE)
        self.assertEqual(dec_b["released_sample_ids"], ["CORE-B-003"])
        # 关键断言：放行范围是 [340,468.5) 而非深度算术裁出的 [215,468.5)，
        # 因为 BX-009 原盒跨重合区，无法从原盒中单独取出剩余岩芯，整盒扣留
        self.assertEqual(dec_b["release_ranges"], [{"top_m": 340.0, "bottom_m": 468.5}])

        held = {item["sample_id"]: item for item in dec_b["held_records"]}
        self.assertEqual(set(held), {"CORE-B-001", "CORE-B-002", "CORE-B-004"})
        self.assertEqual(held["CORE-B-001"]["hold_reason"], HOLD_OVERLAP_APPROVED)
        self.assertEqual(held["CORE-B-002"]["hold_reason"], HOLD_OVERLAP_APPROVED)
        self.assertEqual(held["CORE-B-001"]["conflict_with"], ["CORE-A-002"])
        self.assertEqual(held["CORE-B-004"]["hold_reason"], HOLD_BOX_UNLOCATABLE)

    def test_idempotent_retry_returns_first_decision_without_new_records(self) -> None:
        self._submit_form_a()
        first = self._submit_form_b()["decision"]
        counts_after_first = self.service.count_records()

        replay = self._submit_form_b()["decision"]
        self.assertTrue(replay["idempotent_replay"])
        self.assertFalse(replay["payload_mismatch"])
        # 首次裁决结果原样返回（含裁决时间戳），不新增核准记录
        for key in ("status", "released_sample_ids", "held_records", "release_ranges", "adjudicated_at"):
            self.assertEqual(replay[key], first[key])
        self.assertEqual(self.service.count_records(), counts_after_first)
        self.assertEqual(self.service.count_records(), (6, 2))

    def test_retry_with_tampered_payload_flags_mismatch_but_keeps_first_decision(self) -> None:
        self._submit_form_a()
        first = self._submit_form_b()["decision"]

        tampered = parse_approval_form(_form_payload(
            "APF-TEST-B",
            [_record("CORE-B-999", 600.0, 700.0, "BX-099", 600.0, 700.0)],
        ))
        replay = self.orchestrator.submit_approval_form(tampered)["decision"]
        self.assertTrue(replay["idempotent_replay"])
        self.assertTrue(replay["payload_mismatch"])
        self.assertEqual(replay["released_sample_ids"], first["released_sample_ids"])
        self.assertEqual(self.service.count_records(), (6, 2))

    def test_pending_records_never_rewrite_approved_attribution(self) -> None:
        self._submit_form_a()
        approved_before = self._released_rows()
        self.assertEqual([r["sample_id"] for r in approved_before], ["CORE-A-001", "CORE-A-002"])

        self._submit_form_b()
        approved_after = self._released_rows()
        # 已核准归属只增不改：A 的两条记录原样保留，仅追加 B 中无冲突的 CORE-B-003
        self.assertEqual(
            [r["sample_id"] for r in approved_after],
            ["CORE-A-001", "CORE-A-002", "CORE-B-003"],
        )
        for before_row in approved_before:
            after_row = next(r for r in approved_after if r["sample_id"] == before_row["sample_id"])
            self.assertEqual(before_row, after_row)

        # 待核被扣的 BX-009 孔段归属仍属于已核准的 A 盒
        report = self.orchestrator.samplable_report("ZK-204", 200.0, 215.0)
        self.assertEqual(len(report["samplable_ranges"]), 1)
        self.assertEqual(report["samplable_ranges"][0]["box_ids"], ["BX-002"])

    def test_unlocatable_interval_never_returned_as_samplable(self) -> None:
        self._submit_form_a()
        self._submit_form_b()
        report = self.orchestrator.samplable_report("ZK-204", 0.0, 600.0)

        samplable = [(r["top_m"], r["bottom_m"]) for r in report["samplable_ranges"]]
        self.assertEqual(samplable, [(0.0, 215.0), (340.0, 468.5)])
        # 实物不可定位的 [468.5,590) 绝不出现在可取样范围
        for top, bottom in samplable:
            self.assertFalse(top < 590.0 and bottom > 468.5)

        withheld = {(r["top_m"], r["bottom_m"]): r for r in report["withheld_ranges"]}
        self.assertIn((200.0, 340.0), withheld)
        self.assertEqual(withheld[(200.0, 340.0)]["hold_reasons"], [HOLD_OVERLAP_APPROVED])
        self.assertIn((468.5, 590.0), withheld)
        self.assertEqual(withheld[(468.5, 590.0)]["hold_reasons"], [HOLD_BOX_UNLOCATABLE])
        self.assertEqual(withheld[(468.5, 590.0)]["box_ids"], [])

    def test_samplable_window_clipping_and_contributors(self) -> None:
        self._submit_form_a()
        self._submit_form_b()
        report = self.orchestrator.samplable_report("ZK-204", 100.0, 400.0)
        samplable = report["samplable_ranges"]
        self.assertEqual(
            [(r["top_m"], r["bottom_m"]) for r in samplable],
            [(100.0, 215.0), (340.0, 400.0)],
        )
        self.assertEqual(samplable[0]["sample_ids"], ["CORE-A-001", "CORE-A-002"])
        self.assertEqual(samplable[0]["box_ids"], ["BX-001", "BX-002"])
        self.assertEqual(samplable[1]["sample_ids"], ["CORE-B-003"])

    def test_adjacent_release_ranges_merge_and_conserve_meters(self) -> None:
        form = parse_approval_form(_form_payload(
            "APF-TEST-ADJ",
            [
                _record("CORE-C-001", 0.0, 45.5, "BX-101", 0.0, 45.5),
                _record("CORE-C-002", 45.5, 120.0, "BX-102", 45.5, 120.0),
            ],
            borehole="ZK-305",
        ))
        decision = self.orchestrator.submit_approval_form(form)["decision"]
        self.assertEqual(decision["release_ranges"], [{"top_m": 0.0, "bottom_m": 120.0}])
        merged_total = sum(r["bottom_m"] - r["top_m"] for r in decision["release_ranges"])
        piece_total = (45.5 - 0.0) + (120.0 - 45.5)
        self.assertAlmostEqual(merged_total, piece_total, places=6)

    def test_merge_half_open_ranges_handles_unsorted_and_touching(self) -> None:
        merged = merge_half_open_ranges([(45.5, 120.0), (0.0, 45.5), (200.0, 260.0), (210.0, 270.0)])
        self.assertEqual(
            [(r.top_m, r.bottom_m) for r in merged],
            [(0.0, 120.0), (200.0, 270.0)],
        )

    # --------------------------------------------------------------
    # 输入校验
    # --------------------------------------------------------------

    def test_form_validation_rejects_bad_payloads(self) -> None:
        with self.assertRaisesRegex(ValueError, "FORM_ID_REQUIRED"):
            parse_approval_form(_form_payload("", [_record("X", 0.0, 1.0)]))
        with self.assertRaisesRegex(ValueError, "FORM_RECORDS_REQUIRED"):
            parse_approval_form(_form_payload("F-1", []))
        with self.assertRaisesRegex(ValueError, "INVALID_DEPTH_INTERVAL"):
            parse_approval_form(_form_payload("F-2", [_record("X", 10.0, 10.0)]))
        with self.assertRaisesRegex(ValueError, "DUPLICATE_SAMPLE_ID_IN_FORM"):
            parse_approval_form(_form_payload("F-3", [_record("X", 0.0, 1.0), _record("X", 1.0, 2.0)]))
        with self.assertRaisesRegex(ValueError, "BOX_RANGE_INCOMPLETE"):
            parse_approval_form(_form_payload("F-4", [_record("X", 0.0, 1.0, "BX-1", 0.0, None)]))

    def test_samplable_rejects_invalid_window(self) -> None:
        with self.assertRaisesRegex(ValueError, "INVALID_HALF_OPEN_WINDOW"):
            self.orchestrator.samplable_report("ZK-204", 100.0, 100.0)
        with self.assertRaisesRegex(ValueError, "BOREHOLE_ID_REQUIRED"):
            self.orchestrator.samplable_report("  ", 0.0, 100.0)

    # --------------------------------------------------------------
    # 谱系与编排层
    # --------------------------------------------------------------

    def test_orchestrator_records_lineage_once_per_adjudication(self) -> None:
        first = self._submit_form_a()
        self.assertIsNotNone(first["lineage_event_id"])
        replay = self._submit_form_a()
        self.assertIsNone(replay["lineage_event_id"])

        events = self.orchestrator.lineage.list_events(event_kind="APPROVAL")
        self.assertEqual(len(events), 1)
        self.assertTrue(self.orchestrator.lineage.verify_snapshot_integrity(events[0].event_id).ok)
        ledger = self.orchestrator.lineage.build_lineage_ledger()
        self.assertEqual(ledger.corrupted_snapshots, 0)

    def test_concurrent_submissions_are_serialized_without_attribution_drift(self) -> None:
        """两份编录同时提交：写事务串行化裁决，先裁者成为后者的已核准归属，绝不互相覆盖。"""
        form_a = parse_approval_form(_form_payload(
            "APF-TEST-A",
            [
                _record("CORE-A-001", 0.0, 120.0, "BX-001", 0.0, 120.0),
                _record("CORE-A-002", 120.0, 215.0, "BX-002", 120.0, 215.0),
            ],
        ))
        form_b = parse_approval_form(_form_payload(
            "APF-TEST-B",
            [
                _record("CORE-B-001", 200.0, 270.0, "BX-009", 200.0, 340.0),
                _record("CORE-B-002", 270.0, 340.0, "BX-009", 200.0, 340.0),
                _record("CORE-B-003", 340.0, 468.5, "BX-010", 340.0, 468.5),
                _record("CORE-B-004", 468.5, 590.0, ""),
            ],
        ))
        outcomes: list[dict] = []
        outcomes_lock = threading.Lock()

        def _submit(form) -> None:
            result = self.orchestrator.submit_approval_form(form)
            with outcomes_lock:
                outcomes.append(result)

        threads = [threading.Thread(target=_submit, args=(f,)) for f in (form_a, form_b)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)
        self.assertEqual(len(outcomes), 2)

        # 无论裁决先后，核准记录恰好各落一份，归属不发生漂移
        self.assertEqual(self.service.count_records(), (6, 2))
        released_ids = [r["sample_id"] for r in self._released_rows()]
        self.assertEqual(len(released_ids), len(set(released_ids)))
        # 重合区 [200,215) 只能归属唯一一方原盒
        zone = self.orchestrator.samplable_report("ZK-204", 200.0, 215.0)
        self.assertEqual(len(zone["samplable_ranges"]), 1)
        self.assertEqual(len(zone["samplable_ranges"][0]["box_ids"]), 1)
        # 实物不可定位孔段在任意裁决顺序下都不可取样
        full = self.orchestrator.samplable_report("ZK-204", 0.0, 600.0)
        for span in full["samplable_ranges"]:
            self.assertFalse(span["top_m"] < 590.0 and span["bottom_m"] > 468.5)

    def test_fetch_decision_and_list_adjudications(self) -> None:
        self._submit_form_a()
        self._submit_form_b()
        fetched = self.orchestrator.fetch_approval_decision("APF-TEST-B")
        self.assertIsNotNone(fetched)
        self.assertEqual(fetched["status"], STATUS_PARTIAL_RELEASE)
        self.assertFalse(fetched["idempotent_replay"])
        self.assertIsNone(self.orchestrator.fetch_approval_decision("APF-NOPE"))

        listing = self.service.list_adjudications()
        self.assertEqual(len(listing), 2)
        self.assertEqual(listing[0]["form_id"], "APF-TEST-B")
        self.assertEqual(listing[0]["released_count"], 1)
        self.assertEqual(listing[0]["held_count"], 3)

    # --------------------------------------------------------------
    # HTTP 与 CLI 集成
    # --------------------------------------------------------------

    def _post_json(self, base_url: str, path: str, payload: dict) -> dict:
        req = urllib.request.Request(
            f"{base_url}{path}",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=3) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def test_http_approval_and_samplable_routes(self) -> None:
        server = CoreIndexHTTPServer(("127.0.0.1", 0), self.orchestrator)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            base_url = f"http://127.0.0.1:{port}"
            with urllib.request.urlopen(f"{base_url}/routes", timeout=3) as resp:
                paths = {item["path"] for item in json.loads(resp.read().decode("utf-8"))["routes"]}
            self.assertIn("/api/approvals", paths)
            self.assertIn("/api/samplable", paths)

            form_a = json.loads((SAMPLE_DIR / "approval_form_zk204_a.json").read_text(encoding="utf-8"))
            form_b = json.loads((SAMPLE_DIR / "approval_form_zk204_b.json").read_text(encoding="utf-8"))
            out_a = self._post_json(base_url, "/api/approvals", form_a)
            self.assertEqual(out_a["decision"]["status"], STATUS_RELEASED)
            out_b = self._post_json(base_url, "/api/approvals", form_b)
            self.assertEqual(out_b["decision"]["status"], STATUS_PARTIAL_RELEASE)
            self.assertEqual(out_b["decision"]["release_ranges"], [{"top_m": 340.0, "bottom_m": 468.5}])

            # 同一核准单超时重试：HTTP 层同样幂等回放
            out_b_retry = self._post_json(base_url, "/api/approvals", form_b)
            self.assertTrue(out_b_retry["decision"]["idempotent_replay"])
            self.assertIsNone(out_b_retry["lineage_event_id"])

            with urllib.request.urlopen(f"{base_url}/api/approvals?form_id=APF-ZK204-2026-012", timeout=3) as resp:
                fetched = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(fetched["decision"]["form_id"], "APF-ZK204-2026-012")
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(f"{base_url}/api/approvals?form_id=APF-UNKNOWN", timeout=3)
            self.assertEqual(ctx.exception.code, 404)

            report = self._post_json(
                base_url,
                "/api/samplable",
                {"borehole_id": "ZK-204", "top_m": 0.0, "bottom_m": 600.0},
            )
            self.assertEqual(
                [(r["top_m"], r["bottom_m"]) for r in report["samplable_ranges"]],
                [(0.0, 215.0), (340.0, 468.5)],
            )
            with urllib.request.urlopen(
                f"{base_url}/api/samplable?borehole_id=ZK-204&top_m=100.0&bottom_m=400.0",
                timeout=3,
            ) as resp:
                report_get = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(
                [(r["top_m"], r["bottom_m"]) for r in report_get["samplable_ranges"]],
                [(100.0, 215.0), (340.0, 400.0)],
            )

            # 孔深检索附带可取样范围
            self._post_json(base_url, "/api/ingest", {
                "summary_note": "http_epoch",
                "records": [{
                    "sample_id": "CORE-HTTP-01", "borehole_id": "ZK-204",
                    "top_m": "0.0", "bottom_m": "45.5", "lithology": "硅化花岗闪长岩",
                    "minerals": "黄铜矿,石英", "bulk_density": "2.75", "recovery_pct": "96.0",
                    "description": "HTTP 验证样品", "batch_code": "B-HTTP",
                }],
            })
            search_out = self._post_json(base_url, "/api/search", {
                "query": "黄铜矿", "borehole_id": "ZK-204",
                "top_m": 0.0, "bottom_m": 600.0, "include_samplable": True,
            })
            self.assertIn("samplable", search_out)
            self.assertEqual(
                [(r["top_m"], r["bottom_m"]) for r in search_out["samplable"]["samplable_ranges"]],
                [(0.0, 215.0), (340.0, 468.5)],
            )
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)

    def test_cli_approve_and_samplable_commands(self) -> None:
        common = [
            "--db", str(self.db_path),
            "--archive-dir", str(self.archive_dir),
            "--stratigraphy-cfg", str(CONFIG_DIR / "stratigraphy_rules.json"),
            "--rerank-cfg", str(CONFIG_DIR / "rerank_profile.json"),
        ]
        for form_name in ("approval_form_zk204_a.json", "approval_form_zk204_b.json"):
            buf = io.StringIO()
            with redirect_stdout(buf):
                code = run_entrypoint([*common, "approve", "--form", str(SAMPLE_DIR / form_name)])
            self.assertEqual(code, 0)
            payload = json.loads(buf.getvalue())
            self.assertIn(payload["decision"]["status"], {STATUS_RELEASED, STATUS_PARTIAL_RELEASE})

        # 超时重试同一核准单：幂等回放，不新增核准记录
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = run_entrypoint([*common, "approve", "--form", str(SAMPLE_DIR / "approval_form_zk204_b.json")])
        self.assertEqual(code, 0)
        replay = json.loads(buf.getvalue())
        self.assertTrue(replay["decision"]["idempotent_replay"])

        buf = io.StringIO()
        with redirect_stdout(buf):
            code = run_entrypoint([*common, "samplable", "--borehole", "ZK-204", "--top", "0", "--bottom", "600"])
        self.assertEqual(code, 0)
        report = json.loads(buf.getvalue())
        self.assertEqual(
            [(r["top_m"], r["bottom_m"]) for r in report["samplable_ranges"]],
            [(0.0, 215.0), (340.0, 468.5)],
        )
        withheld_reasons = {
            reason for r in report["withheld_ranges"] for reason in r["hold_reasons"]
        }
        self.assertEqual(withheld_reasons, {HOLD_OVERLAP_APPROVED, HOLD_BOX_UNLOCATABLE})


if __name__ == "__main__":
    unittest.main()
