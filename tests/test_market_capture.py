import json
import base64
import hashlib
import http.client
import io
import os
import socketserver
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import contextmanager, redirect_stderr
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from market_capture import (
    API_HOST, BODY_LIMIT, CaptureError, REQUEST_TARGET, _live_connection,
    capture_once, create_capture_record,
    read_capture, save_capture, validate_capture_record,
    validate_market_data,
)


FIXTURE = (ROOT / "tests" / "fixtures" / "synthetic_executions.json").read_bytes()


@contextmanager
def local_response(payload):
    requests = []

    class Handler(socketserver.BaseRequestHandler):
        def handle(self):
            request = self.request.recv(4096)
            requests.append(request)
            try:
                self.request.sendall(payload)
            except (BrokenPipeError, ConnectionResetError):
                pass

    with socketserver.TCPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.handle_request, daemon=True)
        thread.start()
        try:
            yield lambda: http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=1), requests
        finally:
            thread.join(timeout=2)


def http_payload(body, status=200, headers=(), *, length=True):
    header_lines = [f"HTTP/1.1 {status} Test\r\n".encode()]
    if length:
        header_lines.append(f"Content-Length: {len(body)}\r\n".encode())
    for key, value in headers:
        header_lines.append(f"{key}: {value}\r\n".encode())
    return b"".join(header_lines) + b"Connection: close\r\n\r\n" + body


def _replace_field(raw, field, old, new):
    return raw.replace(f'"{field}": {old}'.encode(), f'"{field}": {new}'.encode(), 1)


def independent_receiver(record_path, decision_at, read_finished_at, *, utc_study=False, full_ohlcv=False):
    """Test-only receiver with independent literals and availability checks."""
    ready = json.loads((record_path.parent / "ready.json").read_bytes())
    content = record_path.read_bytes()
    if ready["publication_status"] != "ready" or hashlib.sha256(content).hexdigest() != ready["record_sha256"]:
        raise ValueError("not published")
    record = json.loads(content)
    try:
        verified = read_capture(record_path)
    except CaptureError as exc:
        raise ValueError("record contract invalid") from exc
    if record != verified:
        raise ValueError("published record changed during read")
    if record["capture_id"] != ready["capture_id"] or record_path.parent.name != ready["capture_id"]:
        raise ValueError("identity mismatch")
    if record["source_mode"] != "mock" or record["request"]["product_code"] != "FX_BTC_JPY":
        raise ValueError("unexpected source")
    if record["timing"]["clock_status"] == "invalid":
        raise ValueError("capture clock is invalid")
    assessment = record["assessment"]
    if assessment["capture_status"] != "success" or assessment["quality_status"] != "valid" or not record["raw"]["body_complete"]:
        raise ValueError("not usable as verified data")
    if utc_study and assessment["market_time_basis"] != "verified":
        raise ValueError("market time basis unverified")
    if full_ohlcv and assessment["coverage"] != "complete":
        raise ValueError("coverage unknown")
    for name in ("received_at", "validated_at"):
        available = datetime.fromisoformat(record["timing"][name].replace("Z", "+00:00"))
        if available > decision_at:
            raise ValueError("future capture information")
    if read_finished_at > decision_at:
        raise ValueError("future reader information")
    body = base64.b64decode(record["raw"]["body_base64"], validate=True)
    if len(body) != record["raw"]["byte_count"] or hashlib.sha256(body).hexdigest() != record["raw"]["sha256"]:
        raise ValueError("raw bytes changed")
    executions = json.loads(body, parse_float=Decimal)
    return {
        "values": tuple((row["id"], row["price"], row["size"]) for row in executions),
        "capture_id": record["capture_id"], "raw_sha256": record["raw"]["sha256"],
    }


class MarketQualityTests(unittest.TestCase):
    def test_m01_artificial_fixture(self):
        quality, count, issues = validate_market_data(FIXTURE)
        self.assertEqual((quality, count), ("valid", 3))
        self.assertEqual(sum(Decimal(str(row["size"])) for row in json.loads(FIXTURE)), Decimal("0.04000001"))
        self.assertEqual(sum(issue["code"] == "missing_order_id" for issue in issues), 6)

    def test_m03_invalid_price(self):
        raw = FIXTURE.replace(b'"price": 10000000', b'"price": -100', 1)
        quality, count, issues = validate_market_data(raw)
        self.assertEqual((quality, count), ("invalid", 3))
        self.assertIn("invalid_price", [issue["code"] for issue in issues])

    def test_m03_numeric_types_values_and_missing_fields(self):
        cases = [
            ("price", "10000000", "-100", "invalid_price"),
            ("price", "10000000", "0", "invalid_price"),
            ("price", "10000000", '"10000"', "invalid_price"),
            ("price", "10000000", "true", "invalid_price"),
            ("size", "0.01", "-0.1", "invalid_size"),
            ("size", "0.01", "0", "invalid_size"),
            ("size", "0.01", "true", "invalid_size"),
            ("id", "10001", "true", "invalid_id"),
            ("id", "10001", "1.5", "invalid_id"),
            ("id", "10001", "1.0", "invalid_id"),
            ("side", '"BUY"', '"UNKNOWN"', "invalid_side"),
        ]
        for field, old, new, expected in cases:
            with self.subTest(field=field, value=new):
                quality, count, issues = validate_market_data(_replace_field(FIXTURE, field, old, new))
                self.assertEqual((quality, count), ("invalid", 3))
                self.assertIn(expected, [issue["code"] for issue in issues])
        missing = FIXTURE.replace(b'"price": 10000000,', b'', 1)
        self.assertEqual(validate_market_data(missing)[0], "invalid")

    def test_m03_strict_json_and_shapes(self):
        cases = [
            (b"[NaN]", "invalid_json", None),
            (b"[Infinity]", "invalid_json", None),
            (_replace_field(FIXTURE, "price", "10000000", "1e99999999999999999999999999999"), "invalid_json", None),
            (b"[" * 50000 + b"]" * 50000, "invalid_json", None),
            (b"\xff", "invalid_utf8", None),
            (b"{\"x\":1}", "not_array", None),
            (b"[1]", "not_object", 1),
            (b'[{"id":1,"id":1}]', "duplicate_json_key", None),
            (b"", "invalid_json", None),
        ]
        for body, expected, count in cases:
            with self.subTest(body=body[:20]):
                quality, actual_count, issues = validate_market_data(body)
                self.assertEqual((quality, actual_count), ("invalid", count))
                self.assertIn(expected, [issue["code"] for issue in issues])

    def test_m02_execution_time_forms_and_invalidity(self):
        for timestamp in (
            '"2026-12-01T12:00:00"', '"2026-12-01T12:00:00.123456789"',
            '"2026-12-01T12:00:00.123456Z"', '"2026-12-01T12:00:00+00:00"',
        ):
            with self.subTest(valid=timestamp):
                quality = validate_market_data(_replace_field(FIXTURE, "exec_date", '"2026-12-01T12:00:00.123456"', timestamp))[0]
                self.assertEqual(quality, "valid")
        for timestamp in (
            '"2026-12-01"', '"2026-02-30T12:00:00"',
            '"2026-12-01T25:00:00"', '"2026-12-01T12:00:00+99:00"',
            '"2026-12-01T12:00:00+00:99"',
            '"2026-12-01T12:00:00+0000"',
        ):
            with self.subTest(invalid=timestamp):
                quality = validate_market_data(_replace_field(FIXTURE, "exec_date", '"2026-12-01T12:00:00.123456"', timestamp))[0]
                self.assertEqual(quality, "invalid")

    def test_m03_order_ids_and_duplicate_semantics(self):
        original = {"id": 1, "price": 100, "size": 0.01, "side": "BUY", "exec_date": "2026-12-01T12:00:00", "extra": {"flag": True}}
        cases = [
            (dict(reversed(list(original.items()))), "valid", "duplicate_execution"),
            ({**original, "price": 100.0}, "valid", "duplicate_execution"),
            ({**original, "price": 101}, "invalid", "conflicting_execution"),
            ({**original, "extra": {"flag": 1}}, "invalid", "conflicting_execution"),
            ({**original, "extra": {"array": [1, 2]}}, "invalid", "conflicting_execution"),
        ]
        for second, quality, code in cases:
            with self.subTest(second=second):
                raw = json.dumps([original, second]).encode()
                actual_quality, count, issues = validate_market_data(raw)
                self.assertEqual((actual_quality, count), (quality, 2))
                self.assertIn(code, [issue["code"] for issue in issues])
        bad_order = FIXTURE.replace(b'"price": 10000000,', b'"price": 10000000, "buy_child_order_acceptance_id": 1,', 1)
        self.assertIn("invalid_order_id", [issue["code"] for issue in validate_market_data(bad_order)[2]])
        with_orders = [dict(original, buy_child_order_acceptance_id="B1", sell_child_order_acceptance_id="S1")]
        self.assertEqual(validate_market_data(json.dumps(with_orders).encode()), ("valid", 1, []))
        array_first = {**original, "extra": {"array": [1, 2]}}
        array_second = {**original, "extra": {"array": [2, 1]}}
        quality, _, issues = validate_market_data(json.dumps([array_first, array_second]).encode())
        self.assertEqual(quality, "invalid")
        self.assertIn("conflicting_execution", [issue["code"] for issue in issues])
        self.assertEqual(validate_market_data(FIXTURE)[0], "valid")

    def test_f01_deep_json_identity_and_duplicate_comparison(self):
        for depth in (300, 600, 1500):
            base = (b'{"id":1,"price":1,"size":1,"side":"BUY",'
                    b'"exec_date":"2026-12-01T12:00:00","extra":' + b'[' * depth)
            first = base + b'0' + b']' * depth + b'}'
            second_same = first
            second_different = base + b'1' + b']' * depth + b'}'
            for kind, body in (
                ("single", b'[' + first + b']'),
                ("same_id_same", b'[' + first + b',' + second_same + b']'),
                ("same_id_different", b'[' + first + b',' + second_different + b']'),
            ):
                with self.subTest(depth=depth, kind=kind):
                    try:
                        json.loads(body)
                    except RecursionError:
                        expected_quality, expected_count, expected_code = "invalid", None, "invalid_json"
                    else:
                        expected_quality = "invalid" if kind == "same_id_different" else "valid"
                        expected_count = 1 if kind == "single" else 2
                        expected_code = ("conflicting_execution" if kind == "same_id_different" else
                                         "duplicate_execution" if kind == "same_id_same" else None)
                    quality, count, issues = validate_market_data(body)
                    self.assertEqual((quality, count), (expected_quality, expected_count))
                    if expected_code:
                        self.assertIn(expected_code, [issue["code"] for issue in issues])
                    with tempfile.TemporaryDirectory() as root, local_response(http_payload(body)) as (factory, _):
                        code, path, record = capture_once(Path(root), factory)
                        self.assertEqual(code, 0 if expected_quality == "valid" else 2)
                        self.assertEqual(record["assessment"]["quality_status"], expected_quality)
                        self.assertEqual(base64.b64decode(record["raw"]["body_base64"]), body)
                        self.assertEqual(read_capture(path), record)

    def test_f01_parser_depth_limit_keeps_complete_original(self):
        body = b"[" * 50000 + b"]" * 50000
        with tempfile.TemporaryDirectory() as root, local_response(http_payload(body)) as (factory, _):
            code, path, record = capture_once(Path(root), factory)
            self.assertEqual(code, 2)
            self.assertEqual(record["assessment"]["capture_status"], "success")
            self.assertEqual(record["assessment"]["quality_status"], "invalid")
            self.assertIsNone(record["assessment"]["record_count"])
            self.assertTrue(record["raw"]["body_complete"])
            self.assertEqual(base64.b64decode(record["raw"]["body_base64"]), body)
            self.assertEqual(record["raw"]["sha256"], hashlib.sha256(body).hexdigest())
            self.assertTrue((path.parent / "ready.json").exists())
            self.assertEqual(read_capture(path), record)


class CaptureFlowTests(unittest.TestCase):
    def _capture_body(self, body, *, status=200, headers=(), length=True, clock=None):
        payload = http_payload(body, status, headers, length=length)
        with tempfile.TemporaryDirectory() as root, local_response(payload) as (factory, requests):
            code, path, record = capture_once(Path(root), factory, now=clock)
            self.assertEqual(len(requests), 1)
            self.assertEqual(read_capture(path), record)
            return code, record, requests[0]

    def test_m01_fixed_request_and_artificial_capture(self):
        dates = iter([
            datetime(2026, 12, 1, 12, 0, 2, 0, timezone.utc),
            datetime(2026, 12, 1, 12, 0, 2, 350000, timezone.utc),
            datetime(2026, 12, 1, 12, 0, 2, 350000, timezone.utc),
            datetime(2026, 12, 1, 12, 0, 2, 360000, timezone.utc),
        ])
        ticks = iter([10.0, 10.35])
        payload = http_payload(FIXTURE)
        with tempfile.TemporaryDirectory() as root, local_response(payload) as (factory, requests):
            code, path, record = capture_once(Path(root), factory, now=lambda: next(dates), monotonic=lambda: next(ticks))
            self.assertEqual(code, 0)
            self.assertEqual(len(requests), 1)
            self.assertIn(f"GET {REQUEST_TARGET} HTTP/1.1".encode(), requests[0])
            self.assertIn(b"Accept-Encoding: identity", requests[0])
            self.assertNotIn(b"Authorization:", requests[0])
            self.assertEqual(record["source_mode"], "mock")
            self.assertEqual(record["request"]["product_code"], "FX_BTC_JPY")
            self.assertEqual(record["request"]["count"], 100)
            self.assertEqual(record["assessment"]["record_count"], 3)
            self.assertEqual(record["assessment"]["coverage"], "unknown")
            self.assertEqual(record["assessment"]["market_time_basis"], "unverified")
            self.assertEqual(record["timing"], {
                "requested_at": "2026-12-01T12:00:02.000000Z",
                "received_at": "2026-12-01T12:00:02.350000Z",
                "fetch_ended_at": "2026-12-01T12:00:02.350000Z",
                "validated_at": "2026-12-01T12:00:02.360000Z",
                "elapsed_ms": 350,
                "clock_status": "unverified",
            })
            self.assertEqual(base64.b64decode(record["raw"]["body_base64"]), FIXTURE)
            self.assertEqual(read_capture(path), record)
            self.assertTrue((path.parent / "ready.json").exists())

    def test_m01_live_factory_is_fixed_https_without_connecting(self):
        with mock.patch("market_capture.ssl.create_default_context") as context, mock.patch("market_capture.http.client.HTTPSConnection") as constructor:
            self.assertIs(_live_connection(), constructor.return_value)
            constructor.assert_called_once_with(API_HOST, timeout=10, context=context.return_value)
            constructor.return_value.connect.assert_not_called()

    def test_m01_read_does_not_create_a_connection(self):
        with tempfile.TemporaryDirectory() as root:
            record = PublicationTests()._record()
            path = save_capture(record, Path(root))
            with mock.patch("market_capture.http.client.HTTPSConnection") as constructor:
                self.assertEqual(read_capture(path), record)
                constructor.assert_not_called()

    def test_m02_clock_reversal_preserves_quality(self):
        dates = iter([
            datetime(2026, 12, 1, 12, 0, 2, tzinfo=timezone.utc),
            datetime(2026, 12, 1, 12, 0, 1, tzinfo=timezone.utc),
            datetime(2026, 12, 1, 12, 0, 1, tzinfo=timezone.utc),
            datetime(2026, 12, 1, 12, 0, 1, tzinfo=timezone.utc),
        ])
        code, record, _ = self._capture_body(FIXTURE, clock=lambda: next(dates))
        self.assertEqual(code, 2)
        self.assertEqual(record["timing"]["clock_status"], "invalid")
        self.assertEqual(record["assessment"]["quality_status"], "valid")
        self.assertIn("clock_reversed", [issue["code"] for issue in record["assessment"]["issues"]])

    def test_m04_http_status_redirect_and_unsupported_headers(self):
        cases = [
            (429, (), True, "http_error"), (500, (), True, "http_error"),
            (302, (("Location", "https://example.invalid/"),), True, "redirect"),
            (200, (("Content-Encoding", "gzip"),), True, "unsupported_content_encoding"),
            (200, (("Transfer-Encoding", "gzip"),), False, "unsupported_transfer_encoding"),
            (200, (), False, "unverifiable_framing"),
        ]
        for status, headers, length, expected in cases:
            with self.subTest(status=status, headers=headers, length=length):
                code, record, request = self._capture_body(b"[]", status=status, headers=headers, length=length)
                self.assertEqual(code, 1)
                self.assertEqual(record["assessment"]["quality_status"], "not_evaluated")
                self.assertIsNone(record["assessment"]["record_count"])
                self.assertIsNone(record["timing"]["validated_at"])
                self.assertIn(expected, [issue["code"] for issue in record["assessment"]["issues"]])

    def test_f05_header_parser_defects_make_capture_fail(self):
        cases = (
            ("bare", b"not-a-header\r\n"),
            ("transfer", b"not-a-header\r\nTransfer-Encoding: chunked\r\n"),
            ("length", b"not-a-header\r\nContent-Length: 999\r\n"),
        )
        for name, extra in cases:
            with self.subTest(name=name):
                payload = (
                    b"HTTP/1.1 200 OK\r\n"
                    + f"Content-Length: {len(FIXTURE)}\r\n".encode()
                    + extra + b"Connection: close\r\n\r\n" + FIXTURE
                )
                with local_response(payload) as (factory, _):
                    connection = factory()
                    try:
                        connection.request("GET", "/")
                        response = connection.getresponse()
                        self.assertIn(
                            "MissingHeaderBodySeparatorDefect",
                            [type(defect).__name__ for defect in response.headers.defects],
                        )
                    finally:
                        connection.close()
                with tempfile.TemporaryDirectory() as root, local_response(payload) as (factory, _):
                    code, path, record = capture_once(Path(root), factory)
                    self.assertEqual(code, 1)
                    self.assertEqual(record["assessment"]["capture_status"], "failed")
                    self.assertEqual(record["assessment"]["quality_status"], "not_evaluated")
                    self.assertFalse(record["raw"]["body_complete"])
                    self.assertIsNone(record["timing"]["received_at"])
                    self.assertIsNone(record["timing"]["validated_at"])
                    self.assertEqual(base64.b64decode(record["raw"]["body_base64"]), FIXTURE)
                    self.assertIn("invalid_http_headers", [issue["code"] for issue in record["assessment"]["issues"]])
                    self.assertTrue((path.parent / "ready.json").is_file())
                    self.assertEqual(read_capture(path), record)

    def test_f05_valid_length_and_chunked_headers_still_pass(self):
        chunked = f"{len(FIXTURE):X}\r\n".encode() + FIXTURE + b"\r\n0\r\n\r\n"
        cases = (
            ("length", http_payload(FIXTURE)),
            ("chunked", http_payload(chunked, headers=(("Transfer-Encoding", "chunked"),), length=False)),
        )
        for name, payload in cases:
            with self.subTest(name=name), tempfile.TemporaryDirectory() as root, local_response(payload) as (factory, _):
                code, path, record = capture_once(Path(root), factory)
                self.assertEqual(code, 0)
                self.assertEqual(record["assessment"]["capture_status"], "success")
                self.assertEqual(record["assessment"]["quality_status"], "valid")
                self.assertTrue(record["raw"]["body_complete"])
                self.assertIsNotNone(record["timing"]["received_at"])
                self.assertIsNotNone(record["timing"]["validated_at"])
                self.assertEqual(base64.b64decode(record["raw"]["body_base64"]), FIXTURE)
                self.assertNotIn("invalid_http_headers", [issue["code"] for issue in record["assessment"]["issues"]])
                self.assertEqual(read_capture(path), record)

    def test_m04_partial_length_and_chunk_termination(self):
        short = b'[{"id":1}]'
        cases = [
            (http_payload(short, headers=(("Content-Length", str(len(short) + 5)),), length=False), "content_length_mismatch"),
            (http_payload(b"3\r\n[] \r\n0\r\n\r\n", headers=(("Transfer-Encoding", "chunked"),), length=False), None),
            (http_payload(b"3\r\n[] \r\n", headers=(("Transfer-Encoding", "chunked"),), length=False), "incomplete_body"),
            (http_payload(b"3\r\n[] \r\n0\r\n", headers=(("Transfer-Encoding", "chunked"),), length=False), "incomplete_body"),
        ]
        for payload, expected in cases:
            with self.subTest(expected=expected, payload=payload[-20:]):
                with tempfile.TemporaryDirectory() as root, local_response(payload) as (factory, _):
                    code, path, record = capture_once(Path(root), factory)
                    self.assertEqual(record["raw"]["body_complete"], expected is None)
                    self.assertEqual(code, 2 if expected is None else 1)
                    self.assertEqual(record["assessment"]["quality_status"], "empty" if expected is None else "not_evaluated")
                    if expected:
                        self.assertIn(expected, [issue["code"] for issue in record["assessment"]["issues"]])
                        self.assertIsNone(record["timing"]["received_at"])
                    self.assertEqual(read_capture(path), record)
        code, record, _ = self._capture_body(FIXTURE, headers=(("Content-Length", str(len(FIXTURE) + 5)),), length=False)
        self.assertEqual(code, 1)
        self.assertEqual(base64.b64decode(record["raw"]["body_base64"]), FIXTURE)

    def test_m04_body_limit_and_json_outcomes(self):
        exact = b"[]" + b" " * (BODY_LIMIT - 2)
        cases = [
            (exact, 2, "success", "empty", BODY_LIMIT),
            (exact + b" ", 1, "failed", "not_evaluated", BODY_LIMIT),
            (b"\xff", 2, "success", "invalid", 1),
            (b"{broken", 2, "success", "invalid", 7),
            (b"", 2, "success", "invalid", 0),
            (b"[]", 2, "success", "empty", 2),
        ]
        for body, expected_code, capture_status, quality, saved_count in cases:
            with self.subTest(size=len(body), body=body[:8]):
                code, record, _ = self._capture_body(body)
                self.assertEqual(code, expected_code)
                self.assertEqual(record["assessment"]["capture_status"], capture_status)
                self.assertEqual(record["assessment"]["quality_status"], quality)
                self.assertEqual(record["raw"]["byte_count"], saved_count)
                self.assertEqual(len(base64.b64decode(record["raw"]["body_base64"])), saved_count)

    def test_m04_connection_error_timeout_and_null_original(self):
        for exception in (ConnectionRefusedError("injected"), TimeoutError("injected")):
            with self.subTest(exception=type(exception).__name__), tempfile.TemporaryDirectory() as root:
                def fail():
                    raise exception
                code, path, record = capture_once(Path(root), fail)
                self.assertEqual(code, 1)
                self.assertEqual(record["assessment"]["quality_status"], "not_evaluated")
                self.assertIsNone(record["timing"]["received_at"])
                self.assertIsNone(record["timing"]["validated_at"])
                self.assertIsNotNone(record["timing"]["fetch_ended_at"])
                self.assertIsNone(record["raw"]["body_base64"])
                self.assertIsNone(record["raw"]["sha256"])
                self.assertIsNone(record["raw"]["byte_count"])
                self.assertEqual(read_capture(path), record)

    def test_m04_no_body_bytes_before_interruption_are_not_a_complete_zero_body(self):
        with tempfile.TemporaryDirectory() as root:
            payload = http_payload(b"", headers=(("Content-Length", "10"),), length=False)
            with local_response(payload) as (factory, _):
                code, path, record = capture_once(Path(root), factory)
            self.assertEqual(code, 1)
            self.assertFalse(record["raw"]["body_complete"])
            self.assertIsNone(record["raw"]["body_base64"])
            self.assertIsNone(record["raw"]["sha256"])
            self.assertIsNone(record["raw"]["byte_count"])
            self.assertEqual(read_capture(path), record)

    def test_m04_uppercase_chunked_and_strict_chunk_syntax(self):
        valid = http_payload(b"3\r\n[] \r\n0\r\n\r\n", headers=(("Transfer-Encoding", "CHUNKED"),), length=False)
        invalid_chunks = (
            b"3\n[] \r\n0\r\n\r\n",
            b"3\r\n[] \n0\r\n\r\n",
            b"3\r\n[] \r\n0\n\r\n",
        )
        with tempfile.TemporaryDirectory() as root, local_response(valid) as (factory, _):
            code, path, record = capture_once(Path(root), factory)
            self.assertEqual((code, record["assessment"]["quality_status"]), (2, "empty"))
            self.assertEqual(read_capture(path), record)
        for body in invalid_chunks:
            with self.subTest(body=body), tempfile.TemporaryDirectory() as root:
                payload = http_payload(body, headers=(("Transfer-Encoding", "chunked"),), length=False)
                with local_response(payload) as (factory, _):
                    code, path, record = capture_once(Path(root), factory)
                    self.assertEqual(code, 1)
                    self.assertFalse(record["raw"]["body_complete"])
                    self.assertEqual(record["assessment"]["quality_status"], "not_evaluated")
                    self.assertEqual(read_capture(path), record)

    def test_f02_chunk_extensions_and_trailers(self):
        payloads = (
            ("plain", f"{len(FIXTURE):X}\r\n".encode() + FIXTURE + b"\r\n0\r\n\r\n", True),
            ("token_extension", f"{len(FIXTURE):X};trace=abc\r\n".encode() + FIXTURE + b"\r\n0\r\n\r\n", True),
            ("quoted_extension_and_trailer", f"{len(FIXTURE):X};trace=\"a;b\"\r\n".encode() + FIXTURE + b"\r\n0\r\nX-Trace: local\r\n\r\n", True),
            ("bad_extension", b"2;=\r\n[]\r\n0\r\n\r\n", False),
            ("bad_trailer", f"{len(FIXTURE):X}\r\n".encode() + FIXTURE + b"\r\n0\r\nnot-a-header\r\n\r\n", False),
            ("forbidden_length_trailer", f"{len(FIXTURE):X}\r\n".encode() + FIXTURE + b"\r\n0\r\nContent-Length: 999\r\n\r\n", False),
        )
        for name, chunked, expected_success in payloads:
            with self.subTest(name=name), tempfile.TemporaryDirectory() as root:
                payload = http_payload(chunked, headers=(("Transfer-Encoding", "chunked"),), length=False)
                with local_response(payload) as (factory, requests):
                    code, path, record = capture_once(Path(root), factory)
                self.assertEqual(len(requests), 1)
                self.assertEqual(record["assessment"]["capture_status"], "success" if expected_success else "failed")
                self.assertEqual(record["assessment"]["quality_status"], "valid" if expected_success else "not_evaluated")
                self.assertEqual(record["raw"]["body_complete"], expected_success)
                self.assertEqual(code, 0 if expected_success else 1)
                if name != "bad_extension":
                    self.assertEqual(base64.b64decode(record["raw"]["body_base64"]), FIXTURE)
                self.assertEqual(read_capture(path), record)

    def test_f04_unrecognized_http_status_is_capture_failure(self):
        with tempfile.TemporaryDirectory() as root:
            with local_response(http_payload(FIXTURE, status=600)) as (factory, requests):
                code, path, record = capture_once(Path(root), factory)
            self.assertEqual(len(requests), 1)
            self.assertEqual(code, 1)
            self.assertEqual(record["raw"]["http_status"], 600)
            self.assertEqual(record["assessment"]["capture_status"], "failed")
            self.assertEqual(record["assessment"]["quality_status"], "not_evaluated")
            self.assertIsNone(record["assessment"]["record_count"])
            self.assertIsNone(record["timing"]["validated_at"])
            self.assertIn("http_error", [issue["code"] for issue in record["assessment"]["issues"]])
            self.assertTrue((path.parent / "ready.json").exists())
            self.assertEqual(read_capture(path), record)

    def test_m04_conflicting_and_malformed_framing_headers(self):
        cases = (
            (b"[]", (("Content-Length", "abc"),), "invalid_content_length"),
            (b"[]", (("Content-Length", "9" * 5000),), "invalid_content_length"),
            (b"[]", (("Content-Length", "2"), ("Content-Length", "2")), "invalid_content_length"),
            (b"2\r\n[]\r\n0\r\n\r\n", (("Transfer-Encoding", "chunked"), ("Content-Length", "2")), "conflicting_framing"),
        )
        for body, headers, expected in cases:
            with self.subTest(expected=expected, header_length=sum(len(value) for _, value in headers)), tempfile.TemporaryDirectory() as root:
                payload = http_payload(body, headers=headers, length=False)
                with local_response(payload) as (factory, _):
                    code, path, record = capture_once(Path(root), factory)
                    self.assertEqual(code, 1)
                    self.assertFalse(record["raw"]["body_complete"])
                    self.assertEqual(record["assessment"]["quality_status"], "not_evaluated")
                    self.assertIn(expected, [issue["code"] for issue in record["assessment"]["issues"]])
                    self.assertEqual(read_capture(path), record)

    def test_m04_timeout_keeps_received_prefix(self):
        received_requests = []

        class Stall(socketserver.BaseRequestHandler):
            def handle(self):
                received_requests.append(self.request.recv(4096))
                self.request.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 10\r\n\r\n12345")
                threading.Event().wait(0.3)

        with socketserver.TCPServer(("127.0.0.1", 0), Stall) as server, tempfile.TemporaryDirectory() as root:
            thread = threading.Thread(target=server.handle_request, daemon=True)
            thread.start()
            factory = lambda: http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=0.05)
            code, path, record = capture_once(Path(root), factory)
            thread.join(timeout=1)
            self.assertEqual(code, 1)
            self.assertEqual(len(received_requests), 1)
            self.assertEqual(base64.b64decode(record["raw"]["body_base64"]), b"12345")
            self.assertFalse(record["raw"]["body_complete"])
            self.assertIsNone(record["timing"]["received_at"])
            self.assertEqual(read_capture(path), record)

    def test_m09_coverage_never_claimed(self):
        hundred = [{"id": index + 1, "price": 100, "size": 0.01, "side": "BUY", "exec_date": "2026-12-01T12:00:00"} for index in range(100)]
        cases = [json.dumps(hundred).encode(), FIXTURE, b"[]", json.dumps([{**hundred[0], "id": 1}, {**hundred[0], "id": 999}]).encode()]
        for body in cases:
            with self.subTest(count=len(json.loads(body))):
                code, record, _ = self._capture_body(body)
                self.assertEqual(record["assessment"]["coverage"], "unknown")
                self.assertEqual(record["assessment"]["record_count"], len(json.loads(body)))


class PublicationTests(unittest.TestCase):
    def _record(self):
        timing = {
            "requested_at": "2026-12-01T12:00:02.000000Z",
            "received_at": "2026-12-01T12:00:02.350000Z",
            "fetch_ended_at": "2026-12-01T12:00:02.350000Z",
            "validated_at": None,
            "elapsed_ms": 350,
            "clock_status": "unverified",
        }
        raw = {
            "http_status": 200, "content_length": len(FIXTURE),
            "transfer_encoding": None, "content_encoding": None,
            "body_complete": True, "encoding": "base64",
            "body_base64": base64.b64encode(FIXTURE).decode(),
            "sha256": hashlib.sha256(FIXTURE).hexdigest(), "byte_count": len(FIXTURE),
        }
        fetch = {"raw": raw, "timing": timing, "capture_status": "success", "issues": []}
        return create_capture_record(
            fetch, "capture_test", "mock",
            now=lambda: datetime(2026, 12, 1, 12, 0, 2, 360000, timezone.utc),
        )

    def test_m05_ready_round_trip(self):
        with tempfile.TemporaryDirectory() as root:
            path = save_capture(self._record(), Path(root))
            self.assertTrue(path.exists())
            self.assertTrue((path.parent / "ready.json").exists())
            before = path.read_bytes()
            loaded = read_capture(path)
            self.assertEqual(loaded["assessment"]["record_count"], 3)
            self.assertEqual(path.read_bytes(), before)

    def test_m05_missing_ready_rejected(self):
        with tempfile.TemporaryDirectory() as root:
            path = save_capture(self._record(), Path(root))
            (path.parent / "ready.json").unlink()
            with self.assertRaises(CaptureError):
                read_capture(path)

    def _rewrite_record(self, path, change):
        record = json.loads(path.read_bytes())
        change(record)
        content = (json.dumps(record, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode()
        path.write_bytes(content)
        ready_path = path.parent / "ready.json"
        ready = json.loads(ready_path.read_bytes())
        ready["record_sha256"] = hashlib.sha256(content).hexdigest()
        ready_path.write_text(json.dumps(ready), encoding="utf-8")

    def test_m05_exact_original_metadata_and_read_only(self):
        with tempfile.TemporaryDirectory() as root:
            path = save_capture(self._record(), Path(root))
            ready_path = path.parent / "ready.json"
            before_record = path.read_bytes()
            before_ready = ready_path.read_bytes()
            record = read_capture(path)
            self.assertEqual(base64.b64decode(record["raw"]["body_base64"]), FIXTURE)
            self.assertEqual(record["raw"]["sha256"], hashlib.sha256(FIXTURE).hexdigest())
            self.assertEqual(record["raw"]["byte_count"], len(FIXTURE))
            self.assertEqual(record["implementation"]["source_sha256"], hashlib.sha256((ROOT / "src" / "market_capture.py").read_bytes()).hexdigest())
            self.assertTrue(record["implementation"]["python_version"])
            self.assertEqual(ready_path.read_bytes(), before_ready)
            self.assertEqual(path.read_bytes(), before_record)

    def test_m05_corrupt_ready_record_hash_and_id(self):
        for corrupt in ("ready_hash", "ready_id", "record_hash", "ready_status"):
            with self.subTest(corrupt=corrupt), tempfile.TemporaryDirectory() as root:
                path = save_capture(self._record(), Path(root))
                ready_path = path.parent / "ready.json"
                if corrupt == "record_hash":
                    path.write_bytes(path.read_bytes() + b" ")
                else:
                    ready = json.loads(ready_path.read_bytes())
                    if corrupt == "ready_hash":
                        ready["record_sha256"] = "0" * 64
                    elif corrupt == "ready_id":
                        ready["capture_id"] = "capture_wrong"
                    else:
                        ready["publication_status"] = "pending"
                    ready_path.write_text(json.dumps(ready), encoding="utf-8")
                with self.assertRaises(CaptureError):
                    read_capture(path)

    def test_m05_reject_tampered_record_even_with_updated_ready_hash(self):
        cases = [
            ("schema", lambda record: record.update(schema_version="9")),
            ("validation_version", lambda record: record["assessment"].update(validation_version="9")),
            ("missing_field", lambda record: record["raw"].pop("body_complete")),
            ("bad_base64", lambda record: record["raw"].update(body_base64="!!!")),
            ("wrong_raw_hash", lambda record: record["raw"].update(sha256="0" * 64)),
            ("wrong_byte_count", lambda record: record["raw"].update(byte_count=1)),
            ("wrong_product", lambda record: record["request"].update(product_code="BTC_JPY")),
            ("wrong_count_type", lambda record: record["request"].update(count=100.0)),
            ("wrong_source_mode", lambda record: record.update(source_mode="unknown")),
            ("wrong_status", lambda record: record["assessment"].update(capture_status="failed")),
            ("wrong_quality", lambda record: record["assessment"].update(quality_status="empty")),
            ("wrong_count", lambda record: record["assessment"].update(record_count=999)),
            ("wrong_count_type", lambda record: record["assessment"].update(record_count=3.0)),
            ("missing_issue", lambda record: record["assessment"].update(issues=[])),
            ("wrong_issue_location", lambda record: record["assessment"]["issues"][0].update(location="$.wrong")),
            ("missing_receive_time", lambda record: record["timing"].update(received_at=None)),
            ("failed_complete_http200", lambda record: (record["assessment"].update(capture_status="failed", quality_status="not_evaluated", record_count=None, issues=[{"code": "http_error", "severity": "error", "location": "raw.http_status", "message": "fake"}]), record["timing"].update(validated_at=None))),
        ]
        for name, change in cases:
            with self.subTest(name=name), tempfile.TemporaryDirectory() as root:
                path = save_capture(self._record(), Path(root))
                self._rewrite_record(path, change)
                with self.assertRaises(CaptureError):
                    read_capture(path)

    def test_m05_changed_raw_and_recomputed_hash_still_rejected(self):
        with tempfile.TemporaryDirectory() as root:
            path = save_capture(self._record(), Path(root))
            def change(record):
                body = b"[]"
                record["raw"].update(body_base64=base64.b64encode(body).decode(), sha256=hashlib.sha256(body).hexdigest(), byte_count=len(body), content_length=len(body))
            self._rewrite_record(path, change)
            with self.assertRaises(CaptureError):
                read_capture(path)

    def test_m05_clock_issue_is_required_when_time_reverses(self):
        record = self._record()
        record["timing"]["received_at"] = "2026-12-01T12:00:01.000000Z"
        record["timing"]["clock_status"] = "invalid"
        with self.assertRaises(CaptureError):
            validate_capture_record(record)

    def test_f03_spurious_clock_issue_rejected_after_rehash(self):
        with tempfile.TemporaryDirectory() as root:
            path = save_capture(self._record(), Path(root))
            def add_false_clock_issue(record):
                record["assessment"]["issues"].append({
                    "code": "clock_reversed", "severity": "error", "location": "timing",
                    "message": "PC clock moved backwards",
                })
            self._rewrite_record(path, add_false_clock_issue)
            with self.assertRaises(CaptureError):
                read_capture(path)

    def test_f03_true_clock_reversal_stays_readable(self):
        dates = iter([
            datetime(2026, 12, 1, 12, 0, 2, tzinfo=timezone.utc),
            datetime(2026, 12, 1, 12, 0, 1, tzinfo=timezone.utc),
            datetime(2026, 12, 1, 12, 0, 1, tzinfo=timezone.utc),
            datetime(2026, 12, 1, 12, 0, 1, tzinfo=timezone.utc),
        ])
        with tempfile.TemporaryDirectory() as root, local_response(http_payload(FIXTURE)) as (factory, _):
            code, path, record = capture_once(Path(root), factory, now=lambda: next(dates))
            self.assertEqual(code, 2)
            self.assertEqual(record["timing"]["clock_status"], "invalid")
            self.assertIn("clock_reversed", [issue["code"] for issue in record["assessment"]["issues"]])
            self.assertEqual(read_capture(path), record)

    def test_m05_validate_candidate_never_requires_ready(self):
        body = validate_capture_record(self._record())
        self.assertEqual(body, FIXTURE)

    def test_m06_save_failures_never_publish_ready(self):
        scenarios = ("permission", "disk_full", "candidate_validation", "published_validation", "ready_publish")
        for scenario in scenarios:
            with self.subTest(scenario=scenario), tempfile.TemporaryDirectory() as root:
                record = self._record()
                directory = Path(root) / record["capture_id"]
                if scenario == "permission":
                    patcher = mock.patch("market_capture.Path.mkdir", side_effect=PermissionError("injected"))
                elif scenario == "disk_full":
                    patcher = mock.patch("market_capture.os.fsync", side_effect=OSError("injected ENOSPC"))
                elif scenario == "candidate_validation":
                    patcher = mock.patch("market_capture.validate_capture_record", side_effect=CaptureError("injected"))
                elif scenario == "published_validation":
                    real_validate = validate_capture_record
                    calls = iter([False, True])
                    def validate_then_fail(candidate):
                        if next(calls):
                            raise CaptureError("injected")
                        return real_validate(candidate)
                    patcher = mock.patch("market_capture.validate_capture_record", side_effect=validate_then_fail)
                else:
                    original_replace = os.replace
                    def fail_ready(source, target):
                        if Path(target).name == "ready.json":
                            raise OSError("injected")
                        return original_replace(source, target)
                    patcher = mock.patch("market_capture.os.replace", side_effect=fail_ready)
                with patcher, self.assertRaises(CaptureError):
                    save_capture(record, Path(root))
                self.assertFalse((directory / "ready.json").exists())
                with self.assertRaises(CaptureError):
                    read_capture(directory / "record.json")

    def test_m06_temp_write_and_cleanup_failure_cannot_make_record_ready(self):
        with tempfile.TemporaryDirectory() as root:
            record = self._record()
            with mock.patch("market_capture._write_synced_temp", side_effect=OSError("injected write error")):
                with self.assertRaises(CaptureError):
                    save_capture(record, Path(root))
            self.assertFalse((Path(root) / "capture_test" / "ready.json").exists())
        with tempfile.TemporaryDirectory() as root:
            record = self._record()
            original_replace = os.replace
            def fail_ready(source, target):
                if Path(target).name == "ready.json":
                    raise OSError("injected")
                return original_replace(source, target)
            with mock.patch("market_capture.os.replace", side_effect=fail_ready), mock.patch("market_capture.Path.unlink", side_effect=OSError("cleanup failed")):
                with self.assertRaises(CaptureError):
                    save_capture(record, Path(root))
            path = Path(root) / "capture_test" / "record.json"
            self.assertFalse((path.parent / "ready.json").exists())
            with self.assertRaises(CaptureError):
                read_capture(path)

    def test_m06_capture_error_and_save_error_priority(self):
        import market_capture
        with tempfile.TemporaryDirectory() as root:
            def fail_connection():
                raise ConnectionRefusedError("injected")
            with mock.patch("market_capture.save_capture", side_effect=CaptureError("injected save error")):
                with self.assertRaises(CaptureError):
                    capture_once(Path(root), fail_connection)
        with mock.patch("market_capture._capture", side_effect=CaptureError("injected save error")):
            stderr = io.StringIO()
            with redirect_stderr(stderr):
                self.assertEqual(market_capture.main(["capture", "--live", "--out-dir", "unused"]), 3)
            self.assertIn("保存失敗", stderr.getvalue())

    def test_m07_new_ids_collision_and_interrupted_dir(self):
        with tempfile.TemporaryDirectory() as root:
            paths = []
            for _ in range(2):
                with local_response(http_payload(FIXTURE)) as (factory, _):
                    code, path, _ = capture_once(Path(root), factory)
                    self.assertEqual(code, 0)
                    paths.append(path)
            self.assertNotEqual(paths[0].parent, paths[1].parent)
            first_record = paths[0].read_bytes()
            first_ready = (paths[0].parent / "ready.json").read_bytes()
            with self.assertRaises(CaptureError):
                save_capture({**self._record(), "capture_id": paths[0].parent.name}, Path(root))
            self.assertEqual(paths[0].read_bytes(), first_record)
            self.assertEqual((paths[0].parent / "ready.json").read_bytes(), first_ready)
            self.assertEqual(read_capture(paths[1])["assessment"]["quality_status"], "valid")
            interrupted = Path(root) / "capture_interrupted"
            interrupted.mkdir()
            with self.assertRaises(CaptureError):
                save_capture({**self._record(), "capture_id": interrupted.name}, Path(root))
            self.assertFalse((interrupted / "ready.json").exists())

    def test_m05_cli_read_in_separate_process_and_no_live_without_flag(self):
        script = ROOT / "src" / "market_capture.py"
        environment = dict(os.environ, PYTHONIOENCODING="utf-8")
        with tempfile.TemporaryDirectory() as root:
            path = save_capture(self._record(), Path(root))
            command = [sys.executable, "-B", str(script), "read", "--record", str(path)]
            result = subprocess.run(command, capture_output=True, text=True, encoding="utf-8", env=environment, check=False)
            self.assertEqual(result.returncode, 0)
            self.assertIn("取得=success 品質=valid 件数=3", result.stdout)
            self.assertIn("FX_BTC_JPY", result.stdout)
            self.assertIn("取得元=mock", result.stdout)
            self.assertIn("elapsed_ms=350", result.stdout)
            self.assertIn("網羅性=unknown", result.stdout)
            self.assertIn("市場時刻基準=unverified", result.stdout)
            self.assertIn("警告=6", result.stdout)
            self.assertEqual(result.stderr, "")
            (path.parent / "ready.json").unlink()
            result = subprocess.run(command, capture_output=True, text=True, encoding="utf-8", env=environment, check=False)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(result.stdout, "")
            self.assertIn("検証に失敗", result.stderr)
            result = subprocess.run([sys.executable, "-B", str(script), "capture", "--out-dir", str(root)], capture_output=True, text=True, encoding="utf-8", env=environment, check=False)
            self.assertEqual(result.returncode, 2)
            self.assertEqual(result.stdout, "")
            self.assertIn("--live", result.stderr)

    def test_m05_cli_reads_failed_and_invalid_records_without_quality_claim(self):
        script = ROOT / "src" / "market_capture.py"
        environment = dict(os.environ, PYTHONIOENCODING="utf-8")
        for body, status, capture_status, quality in (
            (b"[]", 429, "failed", "not_evaluated"),
            (b"not-json", 200, "success", "invalid"),
        ):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as root:
                with local_response(http_payload(body, status)) as (factory, _):
                    _, path, _ = capture_once(Path(root), factory)
                result = subprocess.run([sys.executable, "-B", str(script), "read", "--record", str(path)], capture_output=True, text=True, encoding="utf-8", env=environment, check=False)
                self.assertEqual(result.returncode, 0)
                self.assertIn(f"取得={capture_status} 品質={quality}", result.stdout)
                self.assertIn("終了コード=0", result.stdout)
                self.assertEqual(result.stderr, "")


class DownstreamContractTests(unittest.TestCase):
    def _saved(self, root, body=FIXTURE, *, status=200, length=True, headers=()):
        with local_response(http_payload(body, status, headers, length=length)) as (factory, _):
            return capture_once(Path(root), factory)

    def test_m10_independent_receiver_values_reproducibility_and_trace(self):
        decision = datetime(2100, 1, 1, tzinfo=timezone.utc)
        read_finished = datetime(2099, 1, 1, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as root:
            code, path, _ = self._saved(root)
            self.assertEqual(code, 0)
            before_record = path.read_bytes()
            before_ready = (path.parent / "ready.json").read_bytes()
            first = independent_receiver(path, decision, read_finished)
            second = independent_receiver(path, decision, read_finished)
            self.assertEqual(first, second)
            self.assertEqual(first["values"], (
                (10001, 10000000, Decimal("0.01")),
                (10002, 10000500, Decimal("0.00000001")),
                (10003, 9999500, Decimal("0.03")),
            ))
            self.assertEqual(sum(value[2] for value in first["values"]), Decimal("0.04000001"))
            self.assertEqual(first["capture_id"], path.parent.name)
            self.assertEqual(first["raw_sha256"], hashlib.sha256(FIXTURE).hexdigest())
            self.assertEqual(path.read_bytes(), before_record)
            self.assertEqual((path.parent / "ready.json").read_bytes(), before_ready)
            for use in ({"utc_study": True}, {"full_ohlcv": True}):
                with self.subTest(use=use), self.assertRaises(ValueError):
                    independent_receiver(path, decision, read_finished, **use)

    def test_m02_m10_receiver_blocks_future_receive_validation_and_read(self):
        dates = iter([
            datetime(2026, 12, 1, 12, 0, 2, tzinfo=timezone.utc),
            datetime(2026, 12, 1, 12, 0, 2, 350000, tzinfo=timezone.utc),
            datetime(2026, 12, 1, 12, 0, 2, 350000, tzinfo=timezone.utc),
            datetime(2026, 12, 1, 12, 0, 2, 360000, tzinfo=timezone.utc),
        ])
        with tempfile.TemporaryDirectory() as root, local_response(http_payload(FIXTURE)) as (factory, _):
            _, path, _ = capture_once(Path(root), factory, now=lambda: next(dates))
            cases = [
                (datetime(2026, 12, 1, 12, 0, 2, 200000, tzinfo=timezone.utc), datetime(2026, 12, 1, 12, 0, 2, 100000, tzinfo=timezone.utc)),
                (datetime(2026, 12, 1, 12, 0, 2, 355000, tzinfo=timezone.utc), datetime(2026, 12, 1, 12, 0, 2, 100000, tzinfo=timezone.utc)),
                (datetime(2026, 12, 1, 12, 0, 2, 400000, tzinfo=timezone.utc), datetime(2026, 12, 1, 12, 0, 2, 500000, tzinfo=timezone.utc)),
            ]
            for decision, read_finished in cases:
                with self.subTest(decision=decision), self.assertRaises(ValueError):
                    independent_receiver(path, decision, read_finished)
            decision = datetime(2026, 12, 1, 12, 0, 2, 500000, tzinfo=timezone.utc)
            self.assertEqual(len(independent_receiver(path, decision, decision)["values"]), 3)

    def test_m10_receiver_refuses_unready_wrong_profile_and_bad_states(self):
        decision = datetime(2100, 1, 1, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as root:
            _, path, _ = self._saved(root)
            (path.parent / "ready.json").unlink()
            with self.assertRaises((ValueError, OSError)):
                independent_receiver(path, decision, decision)
        for change in (
            lambda record: record.update(source_mode="live"),
            lambda record: record["request"].update(product_code="BTC_JPY"),
        ):
            with tempfile.TemporaryDirectory() as root:
                _, path, _ = self._saved(root)
                record = json.loads(path.read_bytes())
                change(record)
                content = json.dumps(record).encode()
                path.write_bytes(content)
                ready_path = path.parent / "ready.json"
                ready = json.loads(ready_path.read_bytes())
                ready["record_sha256"] = hashlib.sha256(content).hexdigest()
                ready_path.write_text(json.dumps(ready), encoding="utf-8")
                with self.assertRaises(ValueError):
                    independent_receiver(path, decision, decision)
        for body, status, length, headers in (
            (b"[]", 429, True, ()),
            (b"not json", 200, True, ()),
            (FIXTURE, 200, False, (("Content-Length", str(len(FIXTURE) + 1)),)),
        ):
            with self.subTest(status=status, body=body[:8]), tempfile.TemporaryDirectory() as root:
                code, path, record = self._saved(root, body, status=status, length=length, headers=headers)
                self.assertNotEqual(code, 0)
                self.assertEqual(read_capture(path), record)
                with self.assertRaises(ValueError):
                    independent_receiver(path, decision, decision)

    def test_m10_receiver_refuses_invalid_pc_clock(self):
        dates = iter([
            datetime(2026, 12, 1, 12, 0, 2, tzinfo=timezone.utc),
            datetime(2026, 12, 1, 12, 0, 1, tzinfo=timezone.utc),
            datetime(2026, 12, 1, 12, 0, 1, tzinfo=timezone.utc),
            datetime(2026, 12, 1, 12, 0, 1, tzinfo=timezone.utc),
        ])
        with tempfile.TemporaryDirectory() as root, local_response(http_payload(FIXTURE)) as (factory, _):
            code, path, _ = capture_once(Path(root), factory, now=lambda: next(dates))
            self.assertEqual(code, 2)
            with self.assertRaises(ValueError):
                independent_receiver(path, datetime(2100, 1, 1, tzinfo=timezone.utc), datetime(2099, 1, 1, tzinfo=timezone.utc))

    def test_m09_two_captures_dont_imply_contiguous_coverage(self):
        with tempfile.TemporaryDirectory() as root:
            _, first_path, first = self._saved(root)
            later = FIXTURE.replace(b"2026-12-01", b"2026-12-02")
            _, second_path, second = self._saved(root, later)
            self.assertNotEqual(first_path, second_path)
            self.assertEqual(first["assessment"]["coverage"], "unknown")
            self.assertEqual(second["assessment"]["coverage"], "unknown")
            self.assertEqual(json.loads(base64.b64decode(first["raw"]["body_base64"]))[0]["id"], 10001)
            self.assertEqual(json.loads(base64.b64decode(second["raw"]["body_base64"]))[0]["id"], 10001)


if __name__ == "__main__":
    unittest.main()
