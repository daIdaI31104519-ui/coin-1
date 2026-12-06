import json
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
import h01_gmo_history as w1


class PlanTests(unittest.TestCase):
    def test_a01_plan_contract_and_dates(self):
        plan = w1.make_plan("mock", "w1-case01", "2024-01-10T00:00:00Z")
        self.assertEqual(plan["request_dates"], ["20240110", "20240111"])
        self.assertEqual(plan["required_start_at"], "2024-01-09T23:55:00Z")
        self.assertEqual(plan["research_end_at"], "2024-01-11T00:00:00Z")
        w1.validate_plan(plan)
        for field, value in (("endpoint", "http://wrong"), ("max_requests", True), ("run_id", "../bad")):
            with self.subTest(field=field), self.assertRaises(w1.W1Error):
                w1.validate_plan({**plan, field: value})

    def test_b01_time_conversion(self):
        self.assertEqual(w1.millis_to_utc("1704844800000"), "2024-01-10T00:00:00Z")
        self.assertEqual(w1.api_date(w1.utc("2024-01-10T20:59:00Z")), "20240110")
        self.assertEqual(w1.api_date(w1.utc("2024-01-10T21:00:00Z")), "20240111")


class TransformTests(unittest.TestCase):
    def test_c01_fixture_counts_and_state(self):
        fixture = w1.load_fixture()
        plan = w1.make_plan("mock", "w1-case02", fixture["research_start_at"])
        bodies = w1.mock_bodies(fixture)
        normalized, quality = w1.transform(plan, bodies, "0" * 64, mode="mock")
        self.assertEqual([r["raw_row_count"] for r in quality["requests"]], [1440, 1440])
        self.assertEqual(quality["summary"]["valid_count"], 1445)
        self.assertEqual(quality["summary"]["surplus_raw_row_count"], 1435)
        self.assertEqual(len(normalized["bars"]), 1445)
        self.assertTrue(all(b["research_eligible"] for b in normalized["bars"]))
        self.assertEqual(normalized["bars"][0]["start_at"], "2024-01-09T23:55:00Z")
        self.assertEqual(normalized["bars"][-1]["start_at"], "2024-01-10T23:59:00Z")

    def test_e01_synthetic_connector(self):
        fixture = w1.load_fixture()
        plan = w1.make_plan("mock", "w1-case03", fixture["research_start_at"])
        normalized, _ = w1.transform(plan, w1.mock_bodies(fixture), "0" * 64, mode="mock")
        s1_input = w1.to_h01_s1(normalized)
        self.assertEqual(len(s1_input["bars"]), 1445)
        self.assertEqual(s1_input["bars"][0]["close"], 100)


if __name__ == "__main__":
    unittest.main()

import copy
import hashlib
import os
import tempfile
from datetime import datetime, timedelta, timezone
from unittest.mock import patch


class W1Case(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.fixture = w1.load_fixture()
        self.plan = w1.make_plan("mock", "w1-testcase", self.fixture["research_start_at"])
        self.plan_raw = w1.json_bytes(self.plan)
        self.bodies = w1.mock_bodies(self.fixture)

    def mutate(self, day, action):
        value = w1.load_json(self.bodies[day])
        action(value["data"])
        self.bodies[day] = w1.json_bytes(value)
        return self.bodies

    def transform(self):
        return w1.transform(self.plan, self.bodies, w1.sha(self.plan_raw), mode="mock")

    def bar(self, normalized, minute):
        return normalized["bars"][minute + 5]

    def approval(self):
        return {"schema_version": "h01-s2w1-approval-v0.1", "plan_sha256": w1.sha(self.plan_raw), "approved_at": "2024-01-12T00:00:00Z", "approval_ref": "artificial-test-only", "usage_decision": "allowed", "checked_at": "2024-01-11T23:00:00Z", "sources": ["https://coin.z.com/jp/"], "usage_scope": ["acquire", "local_store", "process", "research_reuse"], "decision_basis": "artificial test", "limitations": [], "holdout_excluded": True}

    def live(self, transport=None, approval=None, **kw):
        self.plan = w1.make_plan("live", "w1-testlive", self.fixture["research_start_at"])
        self.plan_raw = w1.json_bytes(self.plan)
        approval = self.approval() if approval is None else approval
        count = iter([0.0, 2.1])
        output_root = kw.pop("output_root", self.root)
        return w1.execute(self.plan_raw, approval_raw=w1.json_bytes(approval), allow_network=True, transport=transport or (lambda day: (200, self.bodies[day], "identity")), output_root=output_root, clock=lambda: "2024-01-13T00:00:00Z", monotonic=lambda: next(count), **kw)


class AuthorizationAndTransportTests(W1Case):
    def test_a01_authorization_failure_causes_zero_calls(self):
        self.plan = w1.make_plan("live", "w1-testlive", self.fixture["research_start_at"])
        self.plan_raw = w1.json_bytes(self.plan)
        calls = []
        def transport(day):
            calls.append(day)
            raise AssertionError("must not call")
        with self.assertRaises(w1.W1Error):
            w1.execute(self.plan_raw, allow_network=False, transport=transport, output_root=self.root)
        bad = self.approval()
        bad["plan_sha256"] = "0" * 64
        with self.assertRaises(w1.W1Error):
            w1.execute(self.plan_raw, approval_raw=w1.json_bytes(bad), allow_network=True, transport=transport, output_root=self.root)
        self.assertEqual(calls, [])
        self.assertFalse((self.root / self.plan["run_id"]).exists())

    def test_a02_fixed_requests_and_live_state(self):
        calls = []
        def transport(day):
            calls.append(day)
            return 200, self.bodies[day], "identity"
        run_dir = self.live(transport)
        self.assertEqual(calls, ["20240110", "20240111"])
        normalized = w1.load_json((run_dir / "normalized.json").read_bytes())
        quality = w1.load_json((run_dir / "quality.json").read_bytes())
        self.assertEqual((normalized["source_kind"], quality["summary"]["finality_unknown_count"]), ("market_history", 1445))
        self.assertEqual(quality["summary"]["research_eligible_count"], 0)
        self.assertIsNone(normalized["bars"][0]["confirmed"])
        self.assertFalse(normalized["bars"][0]["research_eligible"])
        self.assertEqual(w1._verify_dir(run_dir, root=self.root)["status"], "complete")

    def test_a03_transport_failure_stops_second_request(self):
        calls = []
        def transport(day):
            calls.append(day)
            raise OSError("synthetic transport failure")
        with self.assertRaises(w1.W1Error):
            self.live(transport)
        self.assertEqual(calls, ["20240110"])
        failure = w1.load_json((self.root / "w1-testlive" / "failure.json").read_bytes())
        self.assertEqual((failure["code"], failure["attempted_requests"]), ("FETCH_FAILED", 1))
        self.assertFalse((self.root / "w1-testlive" / "manifest.json").exists())

    def test_a04_http_and_api_errors_preserve_body(self):
        for status, body, code in ((503, b"artificial upstream failure", "HTTP_ERROR"), (200, w1.json_bytes({"status": 9}), "API_ERROR")):
            with self.subTest(code=code), tempfile.TemporaryDirectory() as root:
                first = self.bodies["20240110"]
                calls = []
                def transport(day):
                    calls.append(day)
                    return status, body, "identity"
                with self.assertRaises(w1.W1Error):
                    self.live(transport, output_root=Path(root))
                self.assertEqual(calls, ["20240110"])
                saved = Path(root) / "w1-testlive"
                self.assertEqual((saved / "raw" / "20240110.body").read_bytes(), body)
                self.assertEqual(w1.load_json((saved / "failure.json").read_bytes())["code"], code)
                self.assertFalse((saved / "manifest.json").exists())

    def test_a05_response_size_and_compression(self):
        for result, code in (((200, b"x" * 4194305, "identity"), "RESPONSE_TOO_LARGE"), ((200, b"x", "gzip"), "FETCH_FAILED")):
            with self.subTest(code=code), tempfile.TemporaryDirectory() as root:
                with self.assertRaises(w1.W1Error):
                    self.live(lambda day: result, output_root=Path(root))
                saved = Path(root) / "w1-testlive"
                self.assertFalse((saved / "raw" / "20240110.body").exists())
                self.assertEqual(w1.load_json((saved / "failure.json").read_bytes())["code"], code)


class QualityCases(W1Case):
    def test_b02_api_date_window(self):
        first, end = w1.source_window("20240110")
        self.assertEqual((w1.stamp(first), w1.stamp(end)), ("2024-01-09T21:00:00Z", "2024-01-10T21:00:00Z"))
        self.assertEqual(w1.api_date(end), "20240111")

    def test_b03_raw_target_surplus_counts(self):
        normalized, quality = self.transform()
        self.assertEqual(quality["summary"]["raw_row_count"], 2880)
        self.assertEqual(quality["summary"]["target_raw_row_count"], 1445)
        self.assertEqual(quality["summary"]["surplus_raw_row_count"], 1435)
        self.assertEqual(len(normalized["bars"]), 1445)

    def test_b04_structure_and_source_range_rejected(self):
        for change, code in ((lambda rows: rows[0].update({"unknown": "x"}), "INVALID_RESPONSE"), (lambda rows: rows[0].update({"openTime": "0"}), "INVALID_TIMESTAMP"), (lambda rows: rows[0].update({"openTime": "1704766800000"}), "OUT_OF_SOURCE_RANGE")):
            with self.subTest(code=code):
                self.bodies = w1.mock_bodies(self.fixture)
                self.mutate("20240110", change)
                with self.assertRaises(w1.W1Error) as raised:
                    self.transform()
                self.assertEqual(raised.exception.code, code)

    def test_c02_ohlcv_and_close_precision(self):
        for field, value, expected in (("close", "0", "INVALID_OHLCV"), ("high", "1", "INVALID_OHLCV"), ("volume", "-1", "INVALID_OHLCV"), ("close", "1e-300", "INVALID_OHLCV"), ("close", "0.1234567890123456789", "CLOSE_PRECISION_UNSUPPORTED")):
            with self.subTest(field=field, value=value):
                self.bodies = w1.mock_bodies(self.fixture)
                def change(rows):
                    rows[180].update({field: value})
                    if expected == "CLOSE_PRECISION_UNSUPPORTED":
                        rows[180].update({name: value for name in ("open", "high", "low")})
                self.mutate("20240110", change)
                normalized, quality = self.transform()
                self.assertIn(expected, self.bar(normalized, 0)["reasons"])
                self.assertEqual(quality["summary"]["invalid_count"], 1)

    def test_c03_missing_and_empty(self):
        self.mutate("20240110", lambda rows: rows.pop(180))
        normalized, quality = self.transform()
        self.assertEqual((quality["summary"]["valid_count"], quality["summary"]["missing_count"]), (1444, 1))
        self.assertEqual(self.bar(normalized, 0)["reasons"], ["MISSING_BAR"])
        self.bodies = {day: w1.json_bytes({"status": 0, "data": [], "responsetime": self.fixture["simulated_received_at"]}) for day in self.plan["request_dates"]}
        normalized, quality = self.transform()
        self.assertEqual((quality["summary"]["valid_count"], quality["summary"]["missing_count"]), (0, 1445))

    def test_c04_duplicates_and_original_references(self):
        self.mutate("20240110", lambda rows: rows.insert(181, {**rows[180], "close": "100.0"}))
        normalized, quality = self.transform()
        self.assertEqual((quality["summary"]["identical_duplicate_extra_rows"], quality["summary"]["valid_count"]), (1, 1445))
        self.assertEqual([r["row_index"] for r in self.bar(normalized, 0)["raw_refs"]], [180, 181])
        self.bodies = w1.mock_bodies(self.fixture)
        self.mutate("20240110", lambda rows: rows.insert(181, {**rows[180], "close": "200", "high": "200"}))
        normalized, quality = self.transform()
        self.assertEqual((quality["summary"]["invalid_count"], quality["summary"]["conflicting_duplicate_group_count"]), (1, 1))
        self.assertIsNone(self.bar(normalized, 0)["ohlcv"])

    def test_c05_jump_and_order_preserved(self):
        self.mutate("20240110", lambda rows: rows[180].update({"open": "1000000", "high": "1000000", "low": "1000000", "close": "1000000"}))
        normalized, quality = self.transform()
        self.assertEqual(quality["summary"]["invalid_count"], 0)
        self.assertEqual(self.bar(normalized, 0)["ohlcv"]["close"], "1000000")
        self.mutate("20240110", lambda rows: rows.__setitem__(slice(180, 182), list(reversed(rows[180:182]))))
        normalized, quality = self.transform()
        self.assertTrue(quality["requests"][0]["out_of_order"])
        self.assertEqual(quality["summary"]["valid_count"], 1445)

    def test_c06_live_missing_and_invalid_state(self):
        self.mutate("20240110", lambda rows: (rows.pop(180), rows[180].update({"volume": "-1"})))
        live_plan = w1.make_plan("live", "w1-live-state", self.fixture["research_start_at"])
        metas = {day: {"acquired_at": "2024-01-13T00:00:00Z"} for day in live_plan["request_dates"]}
        normalized, quality = w1.transform(live_plan, self.bodies, "0" * 64, mode="live", metas=metas)
        self.assertEqual((quality["summary"]["valid_count"], quality["summary"]["invalid_count"], quality["summary"]["missing_count"]), (1443, 1, 1))
        self.assertEqual(quality["summary"]["finality_unknown_count"], 1444)
        self.assertEqual(quality["summary"]["research_eligible_count"], 0)
        self.assertEqual(self.bar(normalized, 0)["provider_finality"], "not_applicable")
        self.assertIsNone(self.bar(normalized, 0)["confirmed"])


class PersistenceCases(W1Case):
    def test_d01_original_bytes_and_manifest_hashes(self):
        run_dir = w1.execute(self.plan_raw, output_root=self.root)
        manifest = w1._verify_dir(run_dir, root=self.root)
        self.assertEqual((run_dir / "plan.json").read_bytes(), self.plan_raw)
        self.assertEqual(len(manifest["files"]), 7)
        self.assertEqual([f["path"] for f in manifest["files"]], sorted(f["path"] for f in manifest["files"]))
        for entry in manifest["files"]:
            saved = (run_dir / entry["path"]).read_bytes()
            self.assertEqual((entry["bytes"], entry["sha256"]), (len(saved), hashlib.sha256(saved).hexdigest()))
        for day in self.plan["request_dates"]:
            self.assertEqual((run_dir / "raw" / f"{day}.body").read_bytes(), self.bodies[day])

    def test_d02_tampering_and_missing_file_rejected(self):
        for file, operation in (("raw/20240110.body", "change"), ("normalized.json", "change"), ("quality.json", "change"), ("raw/20240111.meta.json", "remove")):
            with self.subTest(file=file), tempfile.TemporaryDirectory() as root:
                run_dir = w1.execute(self.plan_raw, output_root=Path(root))
                target = run_dir / file
                if operation == "remove":
                    target.unlink()
                else:
                    target.write_bytes(target.read_bytes() + b"x")
                with self.assertRaises(w1.W1Error):
                    w1._verify_dir(run_dir, root=Path(root))

    def test_d02_manifest_path_substitution_rejected(self):
        run_dir = w1.execute(self.plan_raw, output_root=self.root)
        manifest = w1.load_json((run_dir / "manifest.json").read_bytes())
        manifest["files"][0]["path"] = "../outside"
        (run_dir / "manifest.json").write_bytes(w1.json_bytes(manifest))
        with self.assertRaises(w1.W1Error):
            w1._verify_dir(run_dir, root=self.root)

    def test_d03_existing_run_id_not_overwritten(self):
        first = w1.execute(self.plan_raw, output_root=self.root)
        old = (first / "manifest.json").read_bytes()
        with self.assertRaises(w1.W1Error):
            w1.execute(self.plan_raw, output_root=self.root)
        self.assertEqual((first / "manifest.json").read_bytes(), old)

    def test_d03_publication_failure_has_no_manifest(self):
        original = w1.os.link
        def fail_quality(src, dst):
            if str(dst).endswith("quality.json"):
                raise OSError("synthetic disk failure")
            return original(src, dst)
        with patch.object(w1.os, "link", side_effect=fail_quality), self.assertRaises(w1.W1Error):
            w1.execute(self.plan_raw, output_root=self.root)
        run_dir = self.root / self.plan["run_id"]
        self.assertFalse((run_dir / "manifest.json").exists())
        self.assertEqual(w1.load_json((run_dir / "failure.json").read_bytes())["code"], "STORAGE_FAILED")
        with self.assertRaises(w1.W1Error):
            w1._verify_dir(run_dir, root=self.root)

    def test_d03_post_link_temp_cleanup_failure_does_not_reverse_success(self):
        original = Path.unlink
        def fail_temp(self, *args, **kwargs):
            if self.name.startswith(".w1-"):
                raise OSError("synthetic cleanup failure")
            return original(self, *args, **kwargs)
        with patch.object(Path, "unlink", fail_temp):
            run_dir = w1.execute(self.plan_raw, output_root=self.root)
        self.assertEqual(w1._verify_dir(run_dir, root=self.root)["status"], "complete")

    def test_d04_separate_process_verification(self):
        run_dir = w1.execute(self.plan_raw, output_root=self.root)
        code = "import sys; from pathlib import Path; sys.path.insert(0,sys.argv[1]); import h01_gmo_history as w; w._verify_dir(Path(sys.argv[2]),root=Path(sys.argv[3])); print('verified')"
        env = dict(os.environ, PYTHONIOENCODING="utf-8")
        result = subprocess.run([sys.executable, "-B", "-c", code, str(ROOT / "src"), str(run_dir), str(self.root)], capture_output=True, text=True, encoding="utf-8", env=env, check=False)
        self.assertEqual((result.returncode, result.stdout.strip(), result.stderr), (0, "verified", ""))

    def test_d04_python_and_code_hash_mismatch_rejected(self):
        for key, value in (("python_version", "0.0"), ("code_sha256", "0" * 64)):
            with self.subTest(key=key), tempfile.TemporaryDirectory() as root:
                run_dir = w1.execute(self.plan_raw, output_root=Path(root))
                manifest = w1.load_json((run_dir / "manifest.json").read_bytes())
                manifest[key] = value
                (run_dir / "manifest.json").write_bytes(w1.json_bytes(manifest))
                with self.assertRaises(w1.W1Error):
                    w1._verify_dir(run_dir, root=Path(root))


class ConnectorCases(W1Case):
    def test_e01_h01_s1_constant_prices_and_pairs(self):
        import h01_stage1 as s1
        normalized, _ = self.transform()
        s1_input = w1.json_bytes(w1.to_h01_s1(normalized))
        record = s1.build_record(s1_input)
        summary = record["summary"]
        self.assertEqual((summary["price_count"], summary["candidate_count"], summary["pair_valid_count"]), (289, 12, 12))
        self.assertTrue(all(item["x"] == 0 and item["y"] == 0 for item in record["experiences"]))

    def test_e02_future_change_does_not_alter_x(self):
        import h01_stage1 as s1
        baseline, _ = self.transform()
        original = s1.build_record(w1.json_bytes(w1.to_h01_s1(baseline)))
        self.mutate("20240110", lambda rows: rows[260].update({"open": "200", "high": "200", "low": "200", "close": "200"}))
        changed, _ = self.transform()
        altered = s1.build_record(w1.json_bytes(w1.to_h01_s1(changed)))
        first, second = original["experiences"][0], altered["experiences"][0]
        self.assertEqual((first["x"], first["x_status"], first["x_reasons"]), (second["x"], second["x_status"], second["x_reasons"]))

    def test_e03_live_profile_cannot_enter_synthetic_connector(self):
        live_plan = w1.make_plan("live", "w1-live-state", self.fixture["research_start_at"])
        metas = {day: {"acquired_at": "2024-01-13T00:00:00Z"} for day in live_plan["request_dates"]}
        normalized, _ = w1.transform(live_plan, self.bodies, "0" * 64, mode="live", metas=metas)
        with self.assertRaises(w1.W1Error):
            w1.to_h01_s1(normalized)


import socketserver
import threading


class HTTPFramingCases(unittest.TestCase):
    def call_local(self, payload):
        class Handler(socketserver.BaseRequestHandler):
            def handle(self):
                request = bytearray()
                while b"\r\n\r\n" not in request:
                    piece = self.request.recv(4096)
                    if not piece:
                        return
                    request.extend(piece)
                self.request.sendall(payload)
        with socketserver.TCPServer(("127.0.0.1", 0), Handler) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            port = server.server_address[1]
            class LocalHTTPS:
                def __init__(self, host, timeout, context):
                    if host != "api.coin.z.com" or timeout != 15 or context is None:
                        raise AssertionError("fixed HTTPS contract changed")
                    self.inner = w1.http.client.HTTPConnection("127.0.0.1", port, timeout=15)
                    self.response_class = None
                def request(self, method, path, headers):
                    if method != "GET" or not path.endswith("date=20240110") or headers != {"Accept-Encoding": "identity"}:
                        raise AssertionError("fixed request changed")
                    self.inner.request(method, path, headers=headers)
                def getresponse(self):
                    self.inner.response_class = self.response_class
                    return self.inner.getresponse()
                def close(self):
                    self.inner.close()
            try:
                with patch.object(w1.http.client, "HTTPSConnection", LocalHTTPS):
                    return w1._https_get("20240110")
            finally:
                server.shutdown()
                thread.join(timeout=3)

    def test_a02_local_http_normal_and_chunked(self):
        body = b'{"status":0,"data":[],"responsetime":"2024-01-12T00:00:00Z"}'
        normal = b"HTTP/1.1 200 OK\r\nContent-Length: " + str(len(body)).encode() + b"\r\nConnection: close\r\n\r\n" + body
        self.assertEqual(self.call_local(normal), (200, body, "identity"))
        chunked = b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n" + format(len(body), "x").encode() + b";foo=bar\r\n" + body + b"\r\n0\r\nX-Test: ok\r\n\r\n"
        self.assertEqual(self.call_local(chunked), (200, body, "identity"))

    def test_a03_local_http_malformed_headers_and_framing(self):
        body = b"ok"
        responses = (
            b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nnot-a-header\r\n\r\n" + body,
            b"HTTP/1.1 200 OK\r\nContent-Length: 9\r\nConnection: close\r\n\r\n" + body,
            b"HTTP/1.1 200 OK\r\nContent-Encoding: gzip\r\nContent-Length: 2\r\n\r\n" + body,
            b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n2;=\r\nok\r\n0\r\n\r\n",
            b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n2\r\nok\r\n0\r\nContent-Length: 999\r\n\r\n",
            b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n2\r\nok\r\n0\r\nnot-a-header\r\n\r\n",
        )
        for index, payload in enumerate(responses):
            with self.subTest(index=index), self.assertRaises(w1.W1Error):
                self.call_local(payload)

    def test_a04_nonstandard_http_status_preserves_body_for_failure(self):
        response = b"HTTP/1.1 600 Odd\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok"
        status, body, _ = self.call_local(response)
        self.assertEqual((status, body), (600, b"ok"))


class AdditionalBoundaryCases(W1Case):
    def test_a02_monotonic_spacing_and_two_requests(self):
        self.plan = w1.make_plan("live", "w1-testlive", self.fixture["research_start_at"])
        self.plan_raw = w1.json_bytes(self.plan)
        ticks = iter([0.0, 0.5, 2.0])
        sleeps = []
        calls = []
        def transport(day):
            calls.append(day)
            return 200, self.bodies[day], "identity"
        run_dir = w1.execute(self.plan_raw, approval_raw=w1.json_bytes(self.approval()), allow_network=True,
                             transport=transport, output_root=self.root, clock=lambda: "2024-01-13T00:00:00Z",
                             monotonic=lambda: next(ticks), sleeper=lambda seconds: sleeps.append(seconds))
        self.assertEqual(calls, ["20240110", "20240111"])
        self.assertEqual(sleeps, [1.5])
        self.assertEqual(w1._verify_dir(run_dir, root=self.root)["status"], "complete")

    def test_a01_approval_fields_and_dates_prevent_calls(self):
        self.plan = w1.make_plan("live", "w1-testlive", self.fixture["research_start_at"])
        self.plan_raw = w1.json_bytes(self.plan)
        baseline = self.approval()
        for key, value in (("holdout_excluded", False), ("sources", ["http://coin.z.com/"]),
                           ("usage_scope", ["acquire"]), ("checked_at", "2024-01-13T01:00:00Z"),
                           ("approved_at", "2024-01-14T00:00:00Z"), ("sources", ["https://coin.z.com:bad/"])):
            with self.subTest(key=key, value=value), tempfile.TemporaryDirectory() as root:
                approval = {**baseline, key: value}
                calls = []
                with self.assertRaises(w1.W1Error):
                    w1.execute(self.plan_raw, approval_raw=w1.json_bytes(approval), allow_network=True,
                               transport=lambda day: calls.append(day), output_root=Path(root), clock=lambda: "2024-01-13T00:00:00Z")
                self.assertEqual(calls, [])

    def test_a01_unfinished_api_date_prevents_calls(self):
        self.plan = w1.make_plan("live", "w1-testlive", self.fixture["research_start_at"])
        self.plan_raw = w1.json_bytes(self.plan)
        calls = []
        with self.assertRaises(w1.W1Error):
            w1.execute(self.plan_raw, approval_raw=w1.json_bytes(self.approval()), allow_network=True,
                       transport=lambda day: calls.append(day), output_root=self.root, clock=lambda: "2024-01-11T20:59:59Z")
        self.assertEqual(calls, [])

    def test_b04_json_duplicate_nan_and_provider_time(self):
        for raw, code in ((b'{"status":0,"status":0,"data":[],"responsetime":"2024-01-12T00:00:00Z"}', "INVALID_RESPONSE"),
                          (b'{"status":0,"data":[{"openTime":"1704844800000","open":NaN}],"responsetime":"2024-01-12T00:00:00Z"}', "INVALID_RESPONSE"),
                          (w1.json_bytes({"status":0,"data":[],"responsetime":"2024-01-12T00:00:00"}), "INVALID_RESPONSE")):
            with self.subTest(raw=raw[:30]):
                self.bodies["20240110"] = raw
                with self.assertRaises(w1.W1Error) as raised:
                    self.transform()
                self.assertEqual(raised.exception.code, code)

    def test_c02_numeric_normalization_and_exact_duplicate(self):
        self.mutate("20240110", lambda rows: (rows[180].update({"open":"000100.000", "high":"0100.0", "low":"100.0000", "close":"100.0", "volume":"0001.00"}), rows.insert(181, dict(rows[180]))))
        normalized, quality = self.transform()
        self.assertEqual(self.bar(normalized,0)["ohlcv"], {"open":"100", "high":"100", "low":"100", "close":"100", "volume":"1"})
        self.assertEqual(quality["summary"]["identical_duplicate_extra_rows"], 1)

    def test_c02_surplus_anomaly_does_not_invalidate_target(self):
        self.mutate("20240110", lambda rows: rows[0].update({"volume":"-1"}))
        normalized, quality = self.transform()
        self.assertEqual(quality["summary"]["valid_count"], 1445)
        self.assertTrue(any(issue["scope"] == "surplus" and "INVALID_OHLCV" in issue["codes"] for issue in quality["issues"]))

    def test_c04_invalid_duplicate_keeps_both_reasons(self):
        self.mutate("20240110", lambda rows: rows.insert(181,{**rows[180], "volume":"-1"}))
        normalized, quality = self.transform()
        self.assertEqual(self.bar(normalized,0)["reasons"], ["CONFLICTING_DUPLICATE", "INVALID_OHLCV"])
        self.assertEqual(quality["summary"]["conflicting_duplicate_group_count"],1)

    def test_d02_saved_meta_mismatch_rejected(self):
        run_dir = w1.execute(self.plan_raw, output_root=self.root)
        meta_path = run_dir / "raw" / "20240110.meta.json"
        meta = w1.load_json(meta_path.read_bytes())
        meta["request_date"] = "20240111"
        meta_path.write_bytes(w1.json_bytes(meta))
        with self.assertRaises(w1.W1Error):
            w1._verify_dir(run_dir, root=self.root)

    def test_e02_shared_price_boundary_and_future_local_fault(self):
        import h01_stage1 as s1
        baseline, _ = self.transform()
        original = s1.build_record(w1.json_bytes(w1.to_h01_s1(baseline)))
        # T=01:00. The minute starting at T belongs to the future, not X.
        self.mutate("20240110", lambda rows: rows[240].update({"close":"-1"}))
        changed, _ = self.transform()
        altered = s1.build_record(w1.json_bytes(w1.to_h01_s1(changed)))
        self.assertEqual((original["experiences"][0]["x"], original["experiences"][0]["x_reasons"]),
                         (altered["experiences"][0]["x"], altered["experiences"][0]["x_reasons"]))
        self.bodies = w1.mock_bodies(self.fixture)
        self.mutate("20240110", lambda rows: rows[239].update({"close":"-1"}))
        changed, _ = self.transform()
        altered = s1.build_record(w1.json_bytes(w1.to_h01_s1(changed)))
        self.assertNotEqual(altered["experiences"][0]["x_status"], original["experiences"][0]["x_status"])
        self.assertNotEqual(altered["experiences"][0]["y_status"], original["experiences"][0]["y_status"])


class CompletionBoundaryCases(W1Case):
    def test_d03_reversed_record_clock_never_publishes_manifest(self):
        times = iter(["2024-01-13T01:00:00Z", "2024-01-13T00:00:00Z"])
        with self.assertRaises(w1.W1Error):
            w1.execute(self.plan_raw, output_root=self.root, clock=lambda: next(times))
        run_dir = self.root / self.plan["run_id"]
        self.assertFalse((run_dir / "manifest.json").exists())
        self.assertEqual(w1.load_json((run_dir / "failure.json").read_bytes())["stage"], "publish")

    def test_d02_failure_record_invalidates_completed_folder(self):
        run_dir = w1.execute(self.plan_raw, output_root=self.root)
        (run_dir / "failure.json").write_bytes(b"{}")
        with self.assertRaises(w1.W1Error):
            w1._verify_dir(run_dir, root=self.root)

    def test_c02_close_precision_only_retains_ohlcv(self):
        price = "0.1234567890123456789"
        self.mutate("20240110", lambda rows: rows[180].update({k: price for k in ("open", "high", "low", "close")}))
        normalized, quality = self.transform()
        bar = self.bar(normalized, 0)
        self.assertEqual(bar["quality_status"], "invalid")
        self.assertEqual(bar["ohlcv"]["close"], price)
        self.assertFalse(bar["research_eligible"])
        self.assertEqual(quality["summary"]["invalid_count"], 1)

    def test_b04_invalid_response_persisted_as_failure(self):
        self.bodies["20240110"] = b'{"status":0,"data":nope}'
        with self.assertRaises(w1.W1Error):
            w1.execute(self.plan_raw, output_root=self.root, mock_body_override=self.bodies)
        run_dir = self.root / self.plan["run_id"]
        self.assertEqual((run_dir / "raw" / "20240110.body").read_bytes(), self.bodies["20240110"])
        self.assertFalse((run_dir / "raw" / "20240111.body").exists())
        self.assertFalse((run_dir / "manifest.json").exists())
        self.assertEqual(w1.load_json((run_dir / "failure.json").read_bytes())["code"], "INVALID_RESPONSE")

    def test_e02_future_changes_keep_x_and_reasons(self):
        import h01_stage1 as s1
        base, _ = self.transform()
        reference = s1.build_record(w1.json_bytes(w1.to_h01_s1(base)))["experiences"][0]
        mutations = (
            lambda rows: rows[240].update({"open":"200", "high":"200", "low":"200", "close":"200"}),
            lambda rows: rows.pop(240),
            lambda rows: rows[240].update({"close":"-1"}),
            lambda rows: rows.insert(241, {**rows[240], "close":"200", "high":"200"}),
        )
        for index, change in enumerate(mutations):
            with self.subTest(index=index):
                self.bodies = w1.mock_bodies(self.fixture)
                self.mutate("20240110", change)
                normalized, _ = self.transform()
                changed = s1.build_record(w1.json_bytes(w1.to_h01_s1(normalized)))["experiences"][0]
                self.assertEqual((reference["x"], reference["x_status"], reference["x_reasons"]),
                                 (changed["x"], changed["x_status"], changed["x_reasons"]))


import shutil
import uuid


class CliCases(unittest.TestCase):
    def test_a01_plan_run_mock_verify_and_collision_cli(self):
        script = ROOT / "src" / "h01_gmo_history.py"
        run_id = "w1-cli" + uuid.uuid4().hex[:12]
        env = dict(os.environ, PYTHONIOENCODING="utf-8")
        plan = subprocess.run([sys.executable,"-B",str(script),"plan","--mode","mock","--run-id",run_id,"--start","2024-01-10T00:00:00Z"], capture_output=True, env=env, check=False)
        self.assertEqual((plan.returncode, plan.stderr), (0, b""))
        with tempfile.TemporaryDirectory() as temp:
            plan_path = Path(temp) / "plan.json"
            plan_path.write_bytes(plan.stdout)
            run_dir = w1.OUTPUT_ROOT / run_id
            self.assertFalse(run_dir.exists())
            try:
                command = [sys.executable,"-B",str(script),"run-mock","--plan",str(plan_path)]
                run = subprocess.run(command, capture_output=True, text=True, encoding="utf-8", env=env, check=False)
                self.assertEqual((run.returncode, run.stderr), (0, ""))
                self.assertTrue((run_dir / "manifest.json").exists())
                verified = subprocess.run([sys.executable,"-B",str(script),"verify","--run-dir",str(run_dir)], capture_output=True, text=True, encoding="utf-8", env=env, check=False)
                self.assertEqual((verified.returncode, verified.stdout.strip(), verified.stderr), (0,"verified",""))
                collision = subprocess.run(command, capture_output=True, text=True, encoding="utf-8", env=env, check=False)
                self.assertEqual(collision.returncode, 1)
                self.assertEqual(collision.stdout, "")
                self.assertIn("STORAGE_FAILED", collision.stderr)
                target = run_dir / "normalized.json"
                target.write_bytes(target.read_bytes() + b"x")
                invalid = subprocess.run([sys.executable,"-B",str(script),"verify","--run-dir",str(run_dir)], capture_output=True, text=True, encoding="utf-8", env=env, check=False)
                self.assertEqual(invalid.returncode, 1)
                self.assertEqual(invalid.stdout, "")
                self.assertIn("VERIFY_FAILED", invalid.stderr)
            finally:
                if run_dir.exists():
                    self.assertEqual(run_dir.resolve().parent, w1.OUTPUT_ROOT.resolve())
                    shutil.rmtree(run_dir)

    def test_b04_malformed_plan_cli_fails_safely(self):
        script = ROOT / "src" / "h01_gmo_history.py"
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "plan.json"
            path.write_bytes(b"[]")
            result = subprocess.run([sys.executable,"-B",str(script),"run-mock","--plan",str(path)], capture_output=True, text=True, encoding="utf-8", env=dict(os.environ,PYTHONIOENCODING="utf-8"), check=False)
            self.assertEqual((result.returncode,result.stdout), (1,""))
            self.assertIn("AUTHORIZATION_INVALID",result.stderr)
            self.assertNotIn(str(path),result.stderr)


class FinalContractCases(W1Case):
    def test_e01_invalid_and_missing_connector_rules(self):
        self.mutate("20240110", lambda rows: (rows.pop(180), rows[180].update({"volume":"-1"})))
        normalized, _ = self.transform()
        converted = w1.to_h01_s1(normalized)
        self.assertEqual(len(converted["bars"]), 1444)
        at_missing = "2024-01-10T00:00:00Z"
        at_invalid = "2024-01-10T00:01:00Z"
        self.assertFalse(any(row["start_at"] == at_missing for row in converted["bars"]))
        invalid = next(row for row in converted["bars"] if row["start_at"] == at_invalid)
        self.assertEqual(invalid, {"start_at": at_invalid, "close": None, "confirmed": True})

    def test_d04_verify_never_writes(self):
        run_dir = w1.execute(self.plan_raw, output_root=self.root)
        before = {str(p.relative_to(run_dir)): p.read_bytes() for p in run_dir.rglob("*") if p.is_file()}
        w1._verify_dir(run_dir, root=self.root)
        after = {str(p.relative_to(run_dir)): p.read_bytes() for p in run_dir.rglob("*") if p.is_file()}
        self.assertEqual(before, after)
        self.assertFalse(any(p.name.startswith(".w1-") for p in run_dir.rglob("*")))

    def test_a01_mock_never_uses_transport(self):
        with patch.object(w1, "_https_get", side_effect=AssertionError("network attempted")) as transport:
            run_dir = w1.execute(self.plan_raw, output_root=self.root)
        transport.assert_not_called()
        self.assertEqual(w1._verify_dir(run_dir, root=self.root)["source_kind"], "synthetic")


class SpacingProofCases(W1Case):
    def test_a02_slow_clock_before_first_send_preserves_two_seconds(self):
        self.plan = w1.make_plan("live", "w1-testlive", self.fixture["research_start_at"])
        self.plan_raw = w1.json_bytes(self.plan)
        state = {"seconds": 0.0, "clock_calls": 0, "starts": []}
        def clock():
            state["clock_calls"] += 1
            if state["clock_calls"] == 2:
                state["seconds"] += 1.5
            base = datetime(2024,1,13,tzinfo=timezone.utc)
            return w1.stamp(base + timedelta(seconds=state["seconds"]))
        def transport(day):
            state["starts"].append(state["seconds"])
            return 200, self.bodies[day], "identity"
        w1.execute(self.plan_raw, approval_raw=w1.json_bytes(self.approval()), allow_network=True,
                   transport=transport, output_root=self.root, clock=clock,
                   monotonic=lambda: state["seconds"], sleeper=lambda delay: state.__setitem__("seconds",state["seconds"]+delay))
        self.assertEqual(len(state["starts"]),2)
        self.assertGreaterEqual(state["starts"][1]-state["starts"][0],2)


class FormalPatternCases(W1Case):
    def test_a01_existing_live_folder_blocks_transport(self):
        self.plan = w1.make_plan("live", "w1-testlive", self.fixture["research_start_at"])
        self.plan_raw = w1.json_bytes(self.plan)
        (self.root / self.plan["run_id"]).mkdir()
        calls=[]
        with self.assertRaises(w1.W1Error):
            w1.execute(self.plan_raw, approval_raw=w1.json_bytes(self.approval()), allow_network=True,
                       transport=lambda day: calls.append(day), output_root=self.root, clock=lambda:"2024-01-13T00:00:00Z")
        self.assertEqual(calls,[])

    def test_a03_429_timeout_disconnect_tls_redirect(self):
        import ssl
        cases=(
            (lambda: (429,b"rate limited artificial","identity"), "HTTP_ERROR", True),
            (lambda: (302,b"redirect artificial","identity"), "HTTP_ERROR", True),
            (lambda: (_ for _ in ()).throw(TimeoutError("artificial timeout")), "FETCH_FAILED", False),
            (lambda: (_ for _ in ()).throw(ConnectionResetError("artificial reset")), "FETCH_FAILED", False),
            (lambda: (_ for _ in ()).throw(ssl.SSLError("artificial TLS failure")), "FETCH_FAILED", False),
        )
        for factory, code, original_saved in cases:
            with self.subTest(code=code,original_saved=original_saved), tempfile.TemporaryDirectory() as root:
                calls=[]
                def transport(day):
                    calls.append(day)
                    return factory()
                with self.assertRaises(w1.W1Error):
                    self.live(transport,output_root=Path(root))
                folder=Path(root)/"w1-testlive"
                self.assertEqual(calls,["20240110"])
                self.assertEqual((folder/"raw"/"20240110.body").exists(),original_saved)
                self.assertFalse((folder/"raw"/"20240111.body").exists())
                self.assertFalse((folder/"manifest.json").exists())
                self.assertEqual(w1.load_json((folder/"failure.json").read_bytes())["code"],code)

    def test_a04_boolean_status_is_invalid_and_body_retained(self):
        bad=w1.json_bytes({"status":True,"data":[],"responsetime":"2024-01-12T00:00:00Z"})
        calls=[]
        def transport(day):
            calls.append(day)
            return 200,bad,"identity"
        with self.assertRaises(w1.W1Error):
            self.live(transport)
        folder=self.root/"w1-testlive"
        self.assertEqual(calls,["20240110"])
        self.assertEqual((folder/"raw"/"20240110.body").read_bytes(),bad)
        self.assertEqual(w1.load_json((folder/"failure.json").read_bytes())["code"],"INVALID_RESPONSE")

    def test_a05_bad_utf8_duplicate_json_nonstandard_number(self):
        cases=(b"\xff",b'{"status":0,"status":0,"data":[],"responsetime":"2024-01-12T00:00:00Z"}',b'{"status":0,"data":[{"openTime":"1704844800000","open":NaN}],"responsetime":"2024-01-12T00:00:00Z"}')
        for bad in cases:
            with self.subTest(bad=bad[:20]),tempfile.TemporaryDirectory() as root:
                altered={**self.bodies,"20240110":bad}
                with self.assertRaises(w1.W1Error):
                    w1.execute(self.plan_raw,output_root=Path(root),mock_body_override=altered)
                folder=Path(root)/self.plan["run_id"]
                self.assertEqual((folder/"raw"/"20240110.body").read_bytes(),bad)
                self.assertFalse((folder/"manifest.json").exists())

    def test_b01_exact_end_at(self):
        normalized,_=self.transform()
        item=self.bar(normalized,0)
        self.assertEqual((item["start_at"],item["end_at"]),("2024-01-10T00:00:00Z","2024-01-10T00:01:00Z"))

    def test_b04_second_offset_mock_date_and_lower_bound(self):
        self.mutate("20240110",lambda rows:rows[180].update({"openTime":"1704844800001"}))
        with self.assertRaises(w1.W1Error) as raised:
            self.transform()
        self.assertEqual(raised.exception.code,"INVALID_TIMESTAMP")
        with self.assertRaises(w1.W1Error):
            w1.make_plan("mock","w1-badstart","2024-01-11T00:00:00Z")
        with self.assertRaises(w1.W1Error):
            w1.make_plan("live","w1-badstart","2021-04-14T00:00:00Z")

    def test_c01_decimal_100_5_and_64_char_no_rounding(self):
        self.mutate("20240110",lambda rows:rows[180].update({"open":"00100.5000","high":"00100.5000","low":"00100.5000","close":"00100.5000","volume":"0001.000"}))
        normalized,_=self.transform()
        self.assertEqual(self.bar(normalized,0)["ohlcv"],{"open":"100.5","high":"100.5","low":"100.5","close":"100.5","volume":"1"})
        self.bodies=w1.mock_bodies(self.fixture)
        long_price="1."+"0"*61+"1"
        self.assertEqual(len(long_price),64)
        self.mutate("20240110",lambda rows:rows[180].update({name:long_price for name in ("open","high","low","close")}))
        normalized,_=self.transform()
        self.assertEqual(self.bar(normalized,0)["ohlcv"]["close"],long_price)
        self.assertEqual(self.bar(normalized,0)["reasons"],["CLOSE_PRECISION_UNSUPPORTED"])

    def test_c02_boolean_nonfinite_and_10000000000000001(self):
        cases=(True,"NaN","Infinity","10000000000000001")
        for value in cases:
            with self.subTest(value=value):
                self.bodies=w1.mock_bodies(self.fixture)
                def change(rows):
                    rows[180].update({name:value for name in ("open","high","low","close")})
                self.mutate("20240110",change)
                normalized,_=self.transform()
                expected="CLOSE_PRECISION_UNSUPPORTED" if value=="10000000000000001" else "INVALID_OHLCV"
                self.assertIn(expected,self.bar(normalized,0)["reasons"])

    def test_c05_large_fall_is_valid(self):
        self.mutate("20240110",lambda rows:rows[180].update({name:"1" for name in ("open","high","low","close")}))
        normalized,quality=self.transform()
        self.assertEqual(self.bar(normalized,0)["quality_status"],"valid")
        self.assertEqual(self.bar(normalized,0)["ohlcv"]["close"],"1")
        self.assertEqual(quality["summary"]["valid_count"],1445)

    def test_d02_fixture_and_manifest_required_entry_rejection(self):
        folder=w1.execute(self.plan_raw,output_root=self.root)
        manifest_path=folder/"manifest.json"
        original=manifest_path.read_bytes()
        manifest=w1.load_json(original)
        manifest["files"].pop()
        manifest_path.write_bytes(w1.json_bytes(manifest))
        with self.assertRaises(w1.W1Error):
            w1._verify_dir(folder,root=self.root)
        manifest_path.write_bytes(original)
        with tempfile.TemporaryDirectory() as temp:
            fixture=Path(temp)/"fixture.json"
            fixture.write_bytes(w1.FIXTURE_PATH.read_bytes()+b" ")
            with patch.object(w1,"FIXTURE_PATH",fixture),self.assertRaises(w1.W1Error):
                w1._verify_dir(folder,root=self.root)

    def test_d02_crossed_raw_bodies_rejected(self):
        folder=w1.execute(self.plan_raw,output_root=self.root)
        a=folder/"raw"/"20240110.body"
        b=folder/"raw"/"20240111.body"
        a.write_bytes(b.read_bytes())
        with self.assertRaises(w1.W1Error):
            w1._verify_dir(folder,root=self.root)

    def test_d03_each_major_publication_failure(self):
        for name in ("plan.json","20240110.body","20240110.meta.json","20240111.body","20240111.meta.json","normalized.json","quality.json","manifest.json"):
            with self.subTest(name=name),tempfile.TemporaryDirectory() as root:
                original=w1.os.link
                def refuse(src,dst):
                    if str(dst).endswith(name):
                        raise OSError("artificial storage failure")
                    return original(src,dst)
                with patch.object(w1.os,"link",side_effect=refuse),self.assertRaises(w1.W1Error):
                    w1.execute(self.plan_raw,output_root=Path(root))
                folder=Path(root)/self.plan["run_id"]
                self.assertFalse((folder/"manifest.json").exists())
                self.assertEqual(w1.load_json((folder/"failure.json").read_bytes())["code"],"STORAGE_FAILED")

    def test_d03_second_request_failure_keeps_first_raw(self):
        calls=[]
        def transport(day):
            calls.append(day)
            if day=="20240111":
                raise TimeoutError("artificial second request timeout")
            return 200,self.bodies[day],"identity"
        with self.assertRaises(w1.W1Error):
            self.live(transport)
        folder=self.root/"w1-testlive"
        self.assertEqual(calls,["20240110","20240111"])
        self.assertEqual((folder/"raw"/"20240110.body").read_bytes(),self.bodies["20240110"])
        self.assertFalse((folder/"manifest.json").exists())
        self.assertEqual(w1.load_json((folder/"failure.json").read_bytes())["attempted_requests"],2)

    def test_e03_injected_live_requires_isolated_root(self):
        self.plan=w1.make_plan("live","w1-testlive",self.fixture["research_start_at"])
        self.plan_raw=w1.json_bytes(self.plan)
        calls=[]
        with self.assertRaises(w1.W1Error):
            w1.execute(self.plan_raw,approval_raw=w1.json_bytes(self.approval()),allow_network=True,
                       transport=lambda day:calls.append(day),clock=lambda:"2024-01-13T00:00:00Z")
        self.assertEqual(calls,[])
        self.assertFalse((w1.OUTPUT_ROOT/self.plan["run_id"]).exists())


class IndependentReviewF01ToF04(W1Case):
    def _live_plan(self, run_id="w1-review-f01"):
        self.plan = w1.make_plan("live", run_id, self.fixture["research_start_at"])
        self.plan_raw = w1.json_bytes(self.plan)
        return w1.json_bytes(self.approval())

    def test_f01_explicit_relative_nested_and_linked_formal_roots_rejected_before_work(self):
        approval = self._live_plan("w1-review-" + uuid.uuid4().hex[:10])
        roots = [w1.OUTPUT_ROOT, w1.OUTPUT_ROOT / "f01-nested",
                 Path(os.path.relpath(w1.OUTPUT_ROOT, Path.cwd()))]
        with tempfile.TemporaryDirectory() as base:
            alias = Path(base) / "formal-alias"
            junction = False
            try:
                alias.symlink_to(w1.OUTPUT_ROOT, target_is_directory=True)
            except OSError:
                if os.name != "nt":
                    raise
                created = subprocess.run(["cmd", "/c", "mklink", "/J", str(alias), str(w1.OUTPUT_ROOT)],
                                         capture_output=True, text=True, check=False)
                self.assertEqual(created.returncode, 0)
                junction = True
            roots.append(alias)
            try:
                for root in roots:
                    with self.subTest(root=str(root)), patch.object(Path, "mkdir", side_effect=AssertionError("mkdir reached")) as mkdir:
                        calls = []
                        with self.assertRaises(w1.W1Error) as raised:
                            w1.execute(self.plan_raw, approval_raw=approval, allow_network=True,
                                       transport=lambda day: calls.append(day), output_root=root,
                                       clock=lambda: "2024-01-13T00:00:00Z")
                        self.assertEqual(raised.exception.code, "AUTHORIZATION_INVALID")
                        mkdir.assert_not_called()
                        self.assertEqual(calls, [])
            finally:
                alias.rmdir() if junction else alias.unlink()

    def test_f01_mock_override_cannot_target_formal_root(self):
        self.plan = w1.make_plan("mock", "w1-review-" + uuid.uuid4().hex[:10], self.fixture["research_start_at"])
        self.plan_raw = w1.json_bytes(self.plan)
        with patch.object(Path, "mkdir", side_effect=AssertionError("mkdir reached")) as mkdir:
            with self.assertRaises(w1.W1Error) as raised:
                w1.execute(self.plan_raw, output_root=w1.OUTPUT_ROOT,
                           mock_body_override=self.bodies)
            self.assertEqual(raised.exception.code, "AUTHORIZATION_INVALID")
            mkdir.assert_not_called()

    def test_f01_falsey_artificial_transport_never_falls_back_to_network(self):
        approval = self._live_plan()
        calls = []
        class FalseTransport:
            def __bool__(self):
                return False
            def __call__(self, day):
                calls.append(day)
                return 200, self_bodies[day], "identity"
        self_bodies = self.bodies
        with patch.object(w1, "_https_get", side_effect=AssertionError("network fallback")) as real:
            folder = w1.execute(self.plan_raw, approval_raw=approval, allow_network=True,
                                transport=FalseTransport(), output_root=self.root,
                                clock=lambda: "2024-01-13T00:00:00Z",
                                monotonic=iter([0.0, 2.1]).__next__)
        real.assert_not_called()
        self.assertEqual(calls, ["20240110", "20240111"])
        self.assertEqual(w1._verify_dir(folder, root=self.root)["status"], "complete")

    def test_f02_second_start_before_first_receipt_stops_without_second_call(self):
        approval = self._live_plan()
        times = iter(["2024-01-13T00:00:00Z", "2024-01-13T00:00:10Z",
                      "2024-01-13T00:00:20Z", "2024-01-13T00:00:05Z",
                      "2024-01-13T00:00:06Z", "2024-01-13T00:00:25Z",
                      "2024-01-13T00:00:30Z"])
        calls = []
        def transport(day):
            calls.append(day)
            return 200, self.bodies[day], "identity"
        with self.assertRaises(w1.W1Error):
            w1.execute(self.plan_raw, approval_raw=approval, allow_network=True,
                       transport=transport, output_root=self.root, clock=lambda: next(times),
                       monotonic=iter([0.0, 2.1]).__next__)
        folder = self.root / self.plan["run_id"]
        self.assertEqual(calls, ["20240110"])
        self.assertEqual((folder / "raw" / "20240110.body").read_bytes(), self.bodies["20240110"])
        self.assertFalse((folder / "manifest.json").exists())
        self.assertEqual(w1.load_json((folder / "failure.json").read_bytes())["attempted_requests"], 1)

    def test_f02_waited_second_start_is_checked_against_first_receipt(self):
        approval = self._live_plan()
        times = iter(["2024-01-13T00:00:00Z", "2024-01-13T00:00:10Z",
                      "2024-01-13T00:00:20Z", "2024-01-13T00:00:05Z",
                      "2024-01-13T00:00:06Z", "2024-01-13T00:00:07Z",
                      "2024-01-13T00:00:25Z", "2024-01-13T00:00:30Z"])
        calls = []
        with self.assertRaises(w1.W1Error):
            w1.execute(self.plan_raw, approval_raw=approval, allow_network=True,
                       transport=lambda day: (calls.append(day), (200, self.bodies[day], "identity"))[1],
                       output_root=self.root, clock=lambda: next(times),
                       monotonic=iter([0.0, 0.5, 2.0]).__next__, sleeper=lambda _: None)
        self.assertEqual(calls, ["20240110"])
        self.assertFalse((self.root / self.plan["run_id"] / "manifest.json").exists())

    def test_f02_equal_boundary_is_allowed_and_rechecks_monotonic_spacing(self):
        approval = self._live_plan()
        times = iter(["2024-01-13T00:00:00Z", "2024-01-13T00:00:10Z",
                      "2024-01-13T00:00:20Z", "2024-01-13T00:00:20Z",
                      "2024-01-13T00:00:21Z", "2024-01-13T00:00:25Z",
                      "2024-01-13T00:00:30Z"])
        folder = w1.execute(self.plan_raw, approval_raw=approval, allow_network=True,
                            transport=lambda day: (200, self.bodies[day], "identity"),
                            output_root=self.root, clock=lambda: next(times),
                            monotonic=iter([0.0, 2.1]).__next__)
        self.assertEqual(w1._verify_dir(folder, root=self.root)["status"], "complete")

    def test_f02_verify_rejects_semantic_reversal_after_hash_recalculation(self):
        approval = self._live_plan()
        times = iter(["2024-01-13T00:00:00Z", "2024-01-13T00:00:10Z",
                      "2024-01-13T00:00:20Z", "2024-01-13T00:00:21Z",
                      "2024-01-13T00:00:22Z", "2024-01-13T00:00:25Z",
                      "2024-01-13T00:00:30Z"])
        folder = w1.execute(self.plan_raw, approval_raw=approval, allow_network=True,
                            transport=lambda day: (200, self.bodies[day], "identity"),
                            output_root=self.root, clock=lambda: next(times),
                            monotonic=iter([0.0, 2.1]).__next__)
        meta_path = folder / "raw" / "20240111.meta.json"
        meta = w1.load_json(meta_path.read_bytes())
        meta["request_started_at"] = "2024-01-13T00:00:05Z"
        meta["acquired_at"] = "2024-01-13T00:00:06Z"
        changed = w1.json_bytes(meta)
        meta_path.write_bytes(changed)
        manifest_path = folder / "manifest.json"
        manifest = w1.load_json(manifest_path.read_bytes())
        entry = next(e for e in manifest["files"] if e["path"] == "raw/20240111.meta.json")
        entry["bytes"], entry["sha256"] = len(changed), w1.sha(changed)
        manifest_path.write_bytes(w1.json_bytes(manifest))
        with self.assertRaises(w1.W1Error):
            w1._verify_dir(folder, root=self.root)

    def test_f03_lost_mkdir_race_preserves_competitor_folder_and_zero_calls(self):
        approval = self._live_plan("w1-race-" + uuid.uuid4().hex[:10])
        target = self.root / self.plan["run_id"]
        original_mkdir = Path.mkdir
        marker = target / "other-owner.bin"
        fired = False
        def racing_mkdir(path, *args, **kwargs):
            nonlocal fired
            if path == target and not fired:
                fired = True
                original_mkdir(path, *args, **kwargs)
                marker.write_bytes(b"owned elsewhere")
                raise FileExistsError("competitor reserved the ID")
            return original_mkdir(path, *args, **kwargs)
        calls = []
        with patch.object(Path, "mkdir", racing_mkdir):
            with self.assertRaises(w1.W1Error):
                w1.execute(self.plan_raw, approval_raw=approval, allow_network=True,
                           transport=lambda day: calls.append(day), output_root=self.root,
                           clock=lambda: "2024-01-13T00:00:00Z")
        self.assertTrue(fired)
        self.assertEqual(calls, [])
        self.assertEqual(sorted(p.name for p in target.iterdir()), ["other-owner.bin"])
        self.assertEqual(marker.read_bytes(), b"owned elsewhere")

    def test_f04_external_plan_overflow_is_w1error_in_all_entry_paths(self):
        beginning = w1.utc("9999-12-31T00:00:00Z")
        with self.assertRaises(w1.W1Error):
            w1.make_plan_fields("live", "w1-overflow", beginning)
        bad = dict(self.plan)
        bad["run_id"] = "w1-f04-" + uuid.uuid4().hex[:10]
        bad["research_start_at"] = "9999-12-31T00:00:00Z"
        with self.assertRaises(w1.W1Error):
            w1.validate_plan(bad)
        folder = self.root / bad["run_id"]
        folder.mkdir()
        (folder / "plan.json").write_bytes(w1.json_bytes(bad))
        with self.assertRaises(w1.W1Error):
            w1._verify_dir(folder, root=self.root)
        script = ROOT / "src" / "h01_gmo_history.py"
        plan_path = self.root / "overflow-plan.json"
        plan_path.write_bytes(w1.json_bytes(bad))
        result = subprocess.run([sys.executable, "-B", str(script), "run-mock", "--plan", str(plan_path)],
                                capture_output=True, text=True, encoding="utf-8",
                                env=dict(os.environ, PYTHONIOENCODING="utf-8"), check=False)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, "")
        self.assertNotIn("Traceback", result.stderr)
        self.assertFalse((w1.OUTPUT_ROOT / bad["run_id"]).exists())

    def test_f01_linked_run_directory_cannot_alias_formal_scope(self):
        approval = self._live_plan("w1-alias-" + uuid.uuid4().hex[:10])
        alias = self.root / self.plan["run_id"]
        junction = False
        try:
            alias.symlink_to(w1.OUTPUT_ROOT, target_is_directory=True)
        except OSError:
            if os.name != "nt":
                raise
            created = subprocess.run(["cmd", "/c", "mklink", "/J", str(alias), str(w1.OUTPUT_ROOT)],
                                     capture_output=True, text=True, check=False)
            self.assertEqual(created.returncode, 0)
            junction = True
        try:
            calls = []
            with self.assertRaises(w1.W1Error) as raised:
                w1.execute(self.plan_raw, approval_raw=approval, allow_network=True,
                           transport=lambda day: calls.append(day), output_root=self.root,
                           clock=lambda: "2024-01-13T00:00:00Z")
            self.assertEqual(raised.exception.code, "AUTHORIZATION_INVALID")
            self.assertEqual(calls, [])
        finally:
            alias.rmdir() if junction else alias.unlink()


class IndependentReviewF05ToF07(W1Case):
    def _live_plan(self):
        self.plan = w1.make_plan("live", "w1-review-f05", self.fixture["research_start_at"])
        self.plan_raw = w1.json_bytes(self.plan)
        return w1.json_bytes(self.approval())

    def _junction(self, link, target):
        if os.name == "nt":
            result = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)],
                                    capture_output=True, text=True, check=False)
            self.assertEqual(result.returncode, 0, result.stderr)
            if hasattr(link, "is_junction"):
                self.assertTrue(link.is_junction())
            else:
                self.assertEqual(link.resolve(), target.resolve())
            self.assertFalse(link.is_symlink())
        else:
            link.symlink_to(target, target_is_directory=True)
            self.assertTrue(link.is_symlink())

    def test_f05_reversed_receipt_preserves_first_or_second_complete_body(self):
        approval = self._live_plan()
        cases = (
            (["2024-01-13T00:00:00Z", "2024-01-13T00:00:10Z",
              "2024-01-13T00:00:05Z"], 1),
            (["2024-01-13T00:00:00Z", "2024-01-13T00:00:10Z",
              "2024-01-13T00:00:20Z", "2024-01-13T00:00:21Z",
              "2024-01-13T00:00:19Z"], 2),
        )
        for clock_values, expected_attempts in cases:
            with self.subTest(attempts=expected_attempts), tempfile.TemporaryDirectory() as base:
                calls = []
                def transport(day):
                    calls.append(day)
                    return 200, self.bodies[day], "identity"
                with self.assertRaises(w1.W1Error) as caught:
                    w1.execute(self.plan_raw, approval_raw=approval, allow_network=True,
                               transport=transport, output_root=Path(base),
                               clock=iter(clock_values).__next__,
                               monotonic=iter([0.0, 2.1]).__next__)
                self.assertEqual((caught.exception.code, caught.exception.stage), ("FETCH_FAILED", "fetch"))
                folder = Path(base) / self.plan["run_id"]
                self.assertEqual(calls, self.plan["request_dates"][:expected_attempts])
                for index, day in enumerate(calls):
                    body = self.bodies[day]
                    body_path = folder / "raw" / f"{day}.body"
                    meta_path = folder / "raw" / f"{day}.meta.json"
                    self.assertTrue(body_path.is_file())
                    self.assertEqual(body_path.read_bytes(), body)
                    meta = w1.load_json(meta_path.read_bytes())
                    self.assertEqual((meta["body_bytes"], meta["body_sha256"]),
                                     (len(body), hashlib.sha256(body).hexdigest()))
                    self.assertEqual(meta["request_index"], index)
                    self.assertEqual(meta["acquired_at"], clock_values[2 if index == 0 else 4])
                failure = w1.load_json((folder / "failure.json").read_bytes())
                self.assertEqual((failure["code"], failure["attempted_requests"], failure["request_date"]),
                                 ("FETCH_FAILED", expected_attempts, calls[-1]))
                for name in ("normalized.json", "quality.json", "manifest.json"):
                    self.assertFalse((folder / name).exists())
                with self.assertRaises(w1.W1Error):
                    w1._verify_dir(folder, root=Path(base))

    def test_f05_save_failure_keeps_earlier_original_and_failure_record(self):
        approval = self._live_plan()
        original_link = w1.os.link
        def fail_second_meta(source, target):
            if str(target).endswith("20240111.meta.json"):
                raise OSError("artificial metadata storage failure")
            return original_link(source, target)
        times = iter(["2024-01-13T00:00:00Z", "2024-01-13T00:00:10Z",
                      "2024-01-13T00:00:20Z", "2024-01-13T00:00:21Z",
                      "2024-01-13T00:00:19Z"])
        with patch.object(w1.os, "link", side_effect=fail_second_meta), self.assertRaises(w1.W1Error):
            w1.execute(self.plan_raw, approval_raw=approval, allow_network=True,
                       transport=lambda day: (200, self.bodies[day], "identity"),
                       output_root=self.root, clock=lambda: next(times),
                       monotonic=iter([0.0, 2.1]).__next__)
        folder = self.root / self.plan["run_id"]
        self.assertEqual((folder / "raw" / "20240110.body").read_bytes(), self.bodies["20240110"])
        self.assertTrue((folder / "raw" / "20240111.body").is_file())
        self.assertFalse((folder / "raw" / "20240111.meta.json").exists())
        self.assertEqual(w1.load_json((folder / "failure.json").read_bytes())["attempted_requests"], 2)
        self.assertFalse((folder / "manifest.json").exists())

    def test_f06_provider_response_time_valid_and_invalid_boundaries(self):
        for value in ("2024-01-12T00:00:00Z", "2024-01-12T00:00:00+09:00",
                      "2024-01-12T00:00:00-05:30", "2024-01-12T00:00:00.123+00:00",
                      "2024-01-12T00:00:00+23:59"):
            with self.subTest(valid=value):
                w1._provider_time(value)
        for value in ("2024-01-12T00:00:00+00:99", "2024-01-12T00:00:00+09:60",
                      "2024-01-12T00:00:00-00:99", "2024-01-12T00:00:00+24:00",
                      "2024-01-12T00:00:00+23:60", "2024-02-30T00:00:00Z",
                      "2024-01-12T00:00:00"):
            with self.subTest(invalid=value):
                with self.assertRaises(w1.W1Error) as caught:
                    w1._provider_time(value)
                self.assertEqual(caught.exception.code, "INVALID_RESPONSE")

    def test_f06_invalid_provider_time_stops_after_saved_body(self):
        day = self.plan["request_dates"][0]
        response = w1.load_json(self.bodies[day])
        response["responsetime"] = "2024-01-12T00:00:00+00:99"
        bad_body = w1.json_bytes(response)
        self.bodies[day] = bad_body
        with self.assertRaises(w1.W1Error) as caught:
            w1.execute(self.plan_raw, output_root=self.root, mock_body_override=self.bodies)
        self.assertEqual(caught.exception.code, "INVALID_RESPONSE")
        folder = self.root / self.plan["run_id"]
        self.assertEqual((folder / "raw" / f"{day}.body").read_bytes(), bad_body)
        self.assertFalse((folder / "raw" / f"{self.plan['request_dates'][1]}.body").exists())
        self.assertFalse((folder / "manifest.json").exists())
        failure = w1.load_json((folder / "failure.json").read_bytes())
        self.assertEqual((failure["code"], failure["attempted_requests"]), ("INVALID_RESPONSE", 1))

    def test_f06_verify_rejects_bad_time_despite_rehashed_body_meta_manifest(self):
        approval = self._live_plan()
        folder = w1.execute(self.plan_raw, approval_raw=approval, allow_network=True,
                            transport=lambda day: (200, self.bodies[day], "identity"),
                            output_root=self.root, clock=lambda: "2024-01-13T00:00:00Z",
                            monotonic=iter([0.0, 2.1]).__next__)
        self.assertEqual(w1._verify_dir(folder, root=self.root)["status"], "complete")
        day = self.plan["request_dates"][0]
        body_path = folder / "raw" / f"{day}.body"
        meta_path = folder / "raw" / f"{day}.meta.json"
        response = w1.load_json(body_path.read_bytes())
        response["responsetime"] = "2024-01-12T00:00:00+00:99"
        bad_body = w1.json_bytes(response)
        body_path.write_bytes(bad_body)
        meta = w1.load_json(meta_path.read_bytes())
        meta["body_bytes"], meta["body_sha256"] = len(bad_body), w1.sha(bad_body)
        meta_path.write_bytes(w1.json_bytes(meta))
        manifest_path = folder / "manifest.json"
        manifest = w1.load_json(manifest_path.read_bytes())
        for entry in manifest["files"]:
            if entry["path"] in (f"raw/{day}.body", f"raw/{day}.meta.json"):
                raw = (folder / entry["path"]).read_bytes()
                entry["bytes"], entry["sha256"] = len(raw), w1.sha(raw)
        manifest_path.write_bytes(w1.json_bytes(manifest))
        with self.assertRaises(w1.W1Error) as caught:
            w1._verify_dir(folder, root=self.root)
        self.assertEqual(caught.exception.code, "INVALID_RESPONSE")

    def test_f07_formal_ancestor_junctions_stop_before_any_request(self):
        approval = self._live_plan()
        for ancestor in ("outputs", "outputs/h01", "outputs/h01/s2w1"):
            with self.subTest(ancestor=ancestor), tempfile.TemporaryDirectory() as base:
                repo = Path(base) / "repo"
                repo.mkdir()
                formal = repo / "outputs" / "h01" / "s2w1"
                link = repo / ancestor
                link.parent.mkdir(parents=True, exist_ok=True)
                outside = Path(base) / "outside"
                outside.mkdir()
                self._junction(link, outside)
                try:
                    with patch.object(w1, "ROOT", repo), patch.object(w1, "OUTPUT_ROOT", formal), \
                         patch.object(w1, "_https_get", side_effect=AssertionError("network reached")) as get:
                        with self.assertRaises(w1.W1Error):
                            w1.execute(self.plan_raw, approval_raw=approval, allow_network=True,
                                       clock=lambda: "2024-01-13T00:00:00Z")
                        get.assert_not_called()
                    self.assertEqual(list(outside.iterdir()), [])
                finally:
                    link.rmdir() if os.name == "nt" else link.unlink()

    def test_f07_formal_run_junction_cannot_verify_external_record(self):
        with tempfile.TemporaryDirectory() as base:
            repo = Path(base) / "repo"
            repo.mkdir()
            formal = repo / "outputs" / "h01" / "s2w1"
            formal.mkdir(parents=True)
            outside_root = Path(base) / "outside"
            with patch.object(w1, "ROOT", repo), patch.object(w1, "OUTPUT_ROOT", formal):
                outside_record = w1.execute(self.plan_raw, output_root=outside_root)
                self.assertEqual(w1._verify_dir(outside_record, root=outside_root)["status"], "complete")
                link = formal / self.plan["run_id"]
                self._junction(link, outside_record)
                try:
                    with self.assertRaises(w1.W1Error):
                        w1._verify_dir(link, root=formal)
                finally:
                    link.rmdir() if os.name == "nt" else link.unlink()

    def test_f07_raw_junction_cannot_verify_or_publish_outside(self):
        with tempfile.TemporaryDirectory() as base:
            repo = Path(base) / "repo"
            repo.mkdir()
            formal = repo / "outputs" / "h01" / "s2w1"
            with patch.object(w1, "ROOT", repo), patch.object(w1, "OUTPUT_ROOT", formal):
                folder = w1.execute(self.plan_raw)
                self.assertEqual(w1._verify_dir(folder, root=formal)["status"], "complete")
                raw = folder / "raw"
                outside_raw = Path(base) / "outside-raw"
                raw.rename(outside_raw)
                self._junction(raw, outside_raw)
                try:
                    with self.assertRaises(w1.W1Error):
                        w1._verify_dir(folder, root=formal)
                finally:
                    raw.rmdir() if os.name == "nt" else raw.unlink()

    def test_f07_raw_junction_inserted_before_write_never_changes_target(self):
        with tempfile.TemporaryDirectory() as base:
            repo = Path(base) / "repo"
            repo.mkdir()
            formal = repo / "outputs" / "h01" / "s2w1"
            outside = Path(base) / "outside-raw"
            outside.mkdir()
            original_publish = w1._publish
            linked = []
            def inject_raw_link(path, body):
                original_publish(path, body)
                if path.name == "plan.json":
                    raw = path.parent / "raw"
                    self._junction(raw, outside)
                    linked.append(raw)
            try:
                with patch.object(w1, "ROOT", repo), patch.object(w1, "OUTPUT_ROOT", formal), \
                     patch.object(w1, "_publish", side_effect=inject_raw_link):
                    with self.assertRaises(w1.W1Error):
                        w1.execute(self.plan_raw)
                self.assertEqual(len(linked), 1)
                self.assertEqual(list(outside.iterdir()), [])
            finally:
                for raw in linked:
                    raw.rmdir() if os.name == "nt" else raw.unlink()
