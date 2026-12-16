import os
from pathlib import Path
import tempfile
import unittest

from game_automation_framework.contracts import ApiFault
from game_automation_framework.diagnostics import Diagnostics


class DiagnosticsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        parent = Path(os.environ.get("GAME_AUTOMATION_TEST_TEMP", tempfile.gettempdir()))
        if not parent.is_dir():
            self.skipTest("requires a writable test directory")
        self.directory = tempfile.TemporaryDirectory(dir=parent)
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.log = self.root / "fixture.log"
        self.rotated = self.root / "fixture.log.1"
        self.log.write_text("2026-12-08T12:00:00Z INFO [fixture] 前记录\n"
                            "2026-12-08T12:00:01Z ERROR [fixture] requestId=game-1 错误\n"
                            "    first stack frame\n"
                            "    second stack frame\n"
                            "2026-12-08T12:00:02Z INFO [fixture] 后记录\n", encoding="utf-8")
        self.source = {"source_ref": "service", "source": "server", "environment_id": "dev",
                       "path": str(self.log), "rotated_paths": [str(self.rotated)]}
        self.diagnostics = Diagnostics(self.root / "evidence", [self.source])

    async def test_batched_evidence_rolls_back_on_failure(self):
        self.diagnostics.open_writer()
        self.addCleanup(self.diagnostics.close_writer)
        with self.assertRaises(OSError):
            with self.diagnostics.batch():
                lost = self.diagnostics.put(run_id="fixture", kind="observation", data={"x": 1})
                raise OSError("injected bundle failure")
        with self.assertRaises(ApiFault) as failure:
            await self.diagnostics.read_artifact({"reference": lost})
        self.assertEqual(failure.exception.code, "NOT_FOUND")
        with self.diagnostics.batch():
            kept = self.diagnostics.put(run_id="fixture", kind="observation", data={"x": 2})
        result = await self.diagnostics.read_artifact({"reference": kept})
        self.assertEqual(result["data"], '{"x":2}')

    async def test_describe_sources_scopes_availability_and_hides_paths(self):
        from unittest.mock import patch

        missing = dict(self.source, source_ref="client-log", source="client", client_instance_id="i1",
                       path=str(self.root / "missing.log"))
        excluded = dict(self.source, source_ref="other-client", source="client", client_instance_id="i2")
        other = dict(self.source, source_ref="other-env", environment_id="remote")
        store = Diagnostics(self.root / "scoped", [self.source, missing, excluded, other])
        target = {"environment_id": "dev", "client_instance_id": "i1"}
        with patch("game_automation_framework.diagnostics.service.file_bookmark", side_effect=AssertionError):
            self.assertEqual(await store.describe_sources(target), [
                {"source_ref": "service", "source": "server", "state": "available"},
                {"source_ref": "client-log", "source": "client", "state": "unreadable"},
            ])
        self.log.rename(self.rotated)
        self.assertEqual((await store.describe_sources(target))[0]["state"], "available")
        self.assertEqual(await store.describe_sources(dict(target, environment_id="unconfigured")), [])

    async def test_logs_raw_context_rotation_and_bound_cursor(self):
        p = {"scope": {"environment_id": "dev"}, "limit_records": 1}
        first = await self.diagnostics.query_logs(p)
        self.assertEqual(first["items"][0]["level"], "INFO")
        with self.assertRaises(ApiFault) as changed:
            await self.diagnostics.query_logs(dict(p, text="错误", cursor=first["next_cursor"]))
        self.assertEqual(changed.exception.code, "INVALID_ARGUMENT")
        self.log.rename(self.rotated)
        self.log.write_text("2026-12-08T12:01:00Z INFO [fixture] new\n", encoding="utf-8")
        continuation = await self.diagnostics.query_logs(dict(p, cursor=first["next_cursor"]))
        failure = continuation["items"][0]
        self.assertEqual(failure["level"], "ERROR")
        self.assertIn("second stack frame", failure["text"])
        self.assertEqual(failure["request_ids"], ["game-1"])
        nearby = await self.diagnostics.read_log_context({"log_ref": failure["log_ref"], "before": 1, "after": 1})
        self.assertEqual([item["level"] for item in nearby["items"]], ["INFO", "ERROR", "INFO"])
        self.rotated.unlink()
        raw = await self.diagnostics.read_artifact({"reference": failure["raw_ref"]})
        self.assertIn("second stack frame", raw["data"])
        saved = await self.diagnostics.read_log_context({"log_ref": failure["log_ref"]})
        self.assertEqual(saved["coverage"]["status"], "partial")
        self.assertEqual(saved["items"][0]["raw_ref"], failure["raw_ref"])

    async def test_raw_utf8_and_persisted_operation_trace(self):
        ref = self.diagnostics.put(run_id="r1", kind="text", data="a你z")
        head = await self.diagnostics.read_artifact({"reference": ref, "limit_bytes": 3})
        self.assertEqual((head["data"], head["next_offset_bytes"], head["eof"]), ("a", 1, False))
        with self.assertRaises(ApiFault) as middle:
            await self.diagnostics.read_artifact({"reference": ref, "offset_bytes": 2})
        self.assertEqual(middle.exception.code, "INVALID_ARGUMENT")
        target = {"environment_id": "dev", "client_instance_id": "instance"}
        root, child = "op-1", "op-2"
        self.diagnostics.operation({"operation_id": root, "target": target}, run_id="r1",
                                   phase="submitted", detail={})
        saved = self.diagnostics.operation({"operation_id": child, "parent_operation_id": root, "target": target,
                                            "action_id": "native-action-id"}, run_id="r1", phase="reply",
                                           detail={"business_request_ids": ["game-1"]})
        restarted = Diagnostics(self.root / "evidence", [self.source])
        trace = await restarted.get_operation_trace({"operation_id": root})
        self.assertEqual([item["operation_id"] for item in trace["operations"]], [root, child])
        self.assertEqual(trace["business_requests"][0]["request_id"], "game-1")
        self.assertIn(saved, trace["evidence_refs"])
        logs = await restarted.query_logs({"scope": {"run_id": "r1"}, "sources": ["server"]})
        self.assertEqual(len(logs["items"]), 1)
        self.assertEqual(logs["items"][0]["correlation"]["grade"], "heuristic")

        traced = await restarted.get_operation_trace({"operation_id": root})
        self.assertEqual(traced["related_logs"][0]["log_ref"], logs["items"][0]["log_ref"])

    async def test_log_request_number_without_connection_identity_is_heuristic(self):
        scoped_source = dict(self.source, client_instance_id="instance")
        store = Diagnostics(self.root / "scoped", [scoped_source])
        store.operation({"operation_id": "op", "target": {"environment_id": "dev",
                                                          "client_instance_id": "instance"}},
                        run_id="run", phase="receipt", detail={"business_request_ids": ["game-1"]})

        queried = await store.query_logs({"scope": {"run_id": "run"}})
        match = queried["items"][0]
        self.assertEqual(match["correlation"]["grade"], "heuristic")
        self.assertIn("business_request_id_without_connection_identity", match["correlation"]["basis"])
        trace = await store.get_operation_trace({"operation_id": "op"})
        self.assertEqual(trace["related_logs"][0]["correlation"], match["correlation"])

        nearby = await store.read_log_context({"log_ref": match["log_ref"], "before": 0, "after": 0})
        self.assertEqual(nearby["items"][0]["correlation"]["grade"], "none")

    async def test_context_near_late_record_survives_rotation_between_pages(self):
        self.log.write_text("2026-12-08T12:00:00Z INFO very long " + "a" * 300_000 + "\n"
                            "2026-12-08T12:00:01Z INFO adjacent prior " + "b" * 1300 + "\n"
                            "2026-12-08T12:00:02Z ERROR late anchor\n"
                            "    anchored stack frame\n"
                            "2026-12-08T12:00:03Z INFO adjacent after\n", encoding="utf-8")
        request = {"scope": {"environment_id": "dev"}, "text": "late anchor"}
        page = await self.diagnostics.query_logs(request)
        while not page["items"] and page["next_cursor"]:
            page = await self.diagnostics.query_logs(dict(request, cursor=page["next_cursor"]))
        ref = page["items"][0]["log_ref"]
        context_request = {"log_ref": ref, "before": 1, "after": 1, "limit_bytes": 1024}
        first = await self.diagnostics.read_log_context(context_request)
        self.assertIn("adjacent prior", first["items"][0]["text"])
        self.assertFalse(first["items"][0]["text_complete"])
        self.assertTrue(first["next_cursor"])
        self.log.unlink()
        second = await self.diagnostics.read_log_context(dict(context_request, cursor=first["next_cursor"]))
        self.assertEqual([item["level"] for item in second["items"]], ["ERROR", "INFO"])
        self.assertIn("anchored stack frame", second["items"][0]["text"])
        self.assertEqual(second["coverage"]["status"], "complete")

    async def test_query_freezes_retained_file_windows_and_applies_utc_bounds(self):
        self.rotated.write_text("2026-12-08T12:00:00Z INFO old window\n", encoding="utf-8")
        self.log.write_text("2026-12-08T12:00:01Z INFO inclusive\n"
                            "2026-12-08T12:00:02Z INFO exclusive\n"
                            "2026-12-08T12:00:03 INFO timezone unknown\n", encoding="utf-8")
        scoped = {"scope": {"environment_id": "dev"}}
        first = await self.diagnostics.query_logs(dict(scoped, limit_records=1))
        self.assertIn("old window", first["items"][0]["text"])
        with self.log.open("a", encoding="utf-8") as append:
            append.write("2026-12-08T12:00:04Z INFO appended after cursor\n")
        second = await self.diagnostics.query_logs(dict(scoped, cursor=first["next_cursor"]))
        self.assertEqual(len(second["items"]), 3)
        self.assertIsNone(second["next_cursor"])

        bounded = await self.diagnostics.query_logs(dict(scoped, from_utc="2026-12-08T12:00:01Z",
                                                          to_utc="2026-12-08T12:00:02Z"))
        self.assertEqual(len(bounded["items"]), 1)
        self.assertIn("inclusive", bounded["items"][0]["text"])
        self.assertEqual(bounded["coverage"]["status"], "partial")
        self.assertIn("timestamp_unavailable", {gap["reason"] for gap in bounded["coverage"]["gaps"]})
        with self.assertRaises(ApiFault) as error:
            await self.diagnostics.query_logs(dict(scoped, from_utc="2026-12-08T12:00:01"))
        self.assertEqual(error.exception.code, "INVALID_ARGUMENT")
