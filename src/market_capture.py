"""One-shot market execution capture with explicit publication and quality states."""

import argparse
import base64
import binascii
from collections import Counter
import hashlib
import http.client
import json
import os
import platform
import re
import ssl
import sys
import tempfile
import time
import uuid
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path


VERSION = "0.1"
API_HOST = "api.bitflyer.com"
API_PATH = "/v1/getexecutions"
REQUEST_TARGET = f"{API_PATH}?product_code=FX_BTC_JPY&count=100"
BODY_LIMIT = 1_048_576
REQUEST = {
    "exchange": "bitflyer",
    "product_code": "FX_BTC_JPY",
    "method": "GET",
    "endpoint": API_PATH,
    "count": 100,
    "price_currency": "JPY",
    "size_unit": "BTC",
}
EXEC_DATE_PATTERN = re.compile(
    r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})?\Z"
)
PC_DATE_PATTERN = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}Z\Z")
CAPTURE_ID_PATTERN = re.compile(r"capture_[A-Za-z0-9_-]+\Z")
SHA256_PATTERN = re.compile(r"[0-9a-f]{64}\Z")
QUALITY_CODES = {
    "invalid_utf8", "invalid_json", "duplicate_json_key", "not_array",
    "not_object", "invalid_id", "invalid_price", "invalid_size",
    "invalid_side", "invalid_exec_date", "missing_order_id",
    "invalid_order_id", "duplicate_execution", "conflicting_execution",
}
HTTP_TOKEN = rb"[!#$%&'*+.^_`|~0-9A-Za-z-]+"
HTTP_QUOTED = rb'"(?:[\x09\x20-\x21\x23-\x5b\x5d-\x7e\x80-\xff]|\\[\x09\x20-\x7e\x80-\xff])*"'
CHUNK_LINE_PATTERN = re.compile(
    rb"(?P<size>[0-9A-Fa-f]+)(?:[ \t]*;[ \t]*" + HTTP_TOKEN
    + rb"(?:[ \t]*=[ \t]*(?:" + HTTP_TOKEN + rb"|" + HTTP_QUOTED + rb"))?)*[ \t]*\Z"
)
FORBIDDEN_TRAILERS = {b"content-length", b"transfer-encoding", b"content-encoding"}


class CaptureError(Exception):
    """A saved capture cannot be trusted or a save operation failed."""


def _issue(code, severity, location, message):
    return {"code": code, "severity": severity, "location": location, "message": message}


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate_json_key")
        result[key] = value
    return result


def _reject_constant(value):
    raise ValueError("invalid_constant")


def _parse_json(raw):
    return json.loads(
        raw.decode("utf-8"), parse_int=int, parse_float=Decimal,
        parse_constant=_reject_constant, object_pairs_hook=_unique_object,
    )


def _json_equal(left, right):
    pending = [(left, right)]
    while pending:
        left, right = pending.pop()
        if type(left) in (int, Decimal) and type(right) in (int, Decimal):
            if Decimal(left) != Decimal(right):
                return False
        elif type(left) is not type(right):
            return False
        elif type(left) is dict:
            if left.keys() != right.keys():
                return False
            pending.extend((left[key], right[key]) for key in left)
        elif type(left) is list:
            if len(left) != len(right):
                return False
            pending.extend(zip(left, right))
        elif left != right:
            return False
    return True


def _valid_execution_time(value):
    if not isinstance(value, str) or not EXEC_DATE_PATTERN.fullmatch(value):
        return False
    offset = re.search(r"[+-](\d{2}):(\d{2})\Z", value)
    if offset and (int(offset.group(1)) > 23 or int(offset.group(2)) > 59):
        return False
    try:
        datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return False
    return True


def validate_market_data(body):
    """Return (quality_status, record_count, issues); never rewrite body."""
    try:
        executions = _parse_json(body)
    except UnicodeDecodeError:
        return "invalid", None, [_issue("invalid_utf8", "error", "$", "Body is not UTF-8")]
    except (ValueError, InvalidOperation, RecursionError) as exc:
        code = "duplicate_json_key" if str(exc) == "duplicate_json_key" else "invalid_json"
        return "invalid", None, [_issue(code, "error", "$", "Body is not strict JSON")]
    if not isinstance(executions, list):
        return "invalid", None, [_issue("not_array", "error", "$", "Top level must be an array")]

    issues = []
    seen = {}
    for index, execution in enumerate(executions):
        location = f"$[{index}]"
        if not isinstance(execution, dict):
            issues.append(_issue("not_object", "error", location, "Execution must be an object"))
            continue
        execution_id = execution.get("id")
        if type(execution_id) is not int or execution_id <= 0:
            issues.append(_issue("invalid_id", "error", f"{location}.id", "ID must be a positive integer"))
        else:
            if execution_id in seen:
                code = "duplicate_execution" if _json_equal(seen[execution_id], execution) else "conflicting_execution"
                severity = "warning" if code == "duplicate_execution" else "error"
                issues.append(_issue(code, severity, f"{location}.id", "Repeated execution ID"))
            else:
                seen[execution_id] = execution

        for field in ("price", "size"):
            value = execution.get(field)
            valid_number = type(value) in (int, Decimal) and Decimal(value).is_finite() and value > 0
            if not valid_number:
                issues.append(_issue(f"invalid_{field}", "error", f"{location}.{field}", f"{field} must be positive and finite"))
        if execution.get("side") not in ("BUY", "SELL", "") or type(execution.get("side")) is not str:
            issues.append(_issue("invalid_side", "error", f"{location}.side", "Unsupported side"))
        if not _valid_execution_time(execution.get("exec_date")):
            issues.append(_issue("invalid_exec_date", "error", f"{location}.exec_date", "Invalid execution time"))
        for field in ("buy_child_order_acceptance_id", "sell_child_order_acceptance_id"):
            if field not in execution:
                issues.append(_issue("missing_order_id", "warning", f"{location}.{field}", "Order ID is absent"))
            elif type(execution[field]) is not str:
                issues.append(_issue("invalid_order_id", "error", f"{location}.{field}", "Order ID must be a string"))

    quality = "invalid" if any(issue["severity"] == "error" for issue in issues) else "empty" if not executions else "valid"
    return quality, len(executions), issues


class _StrictHTTPResponse(http.client.HTTPResponse):
    def _read_next_chunk_size(self):
        line = self.fp.readline(65537)
        if len(line) > 65536 or not line.endswith(b"\r\n"):
            raise http.client.IncompleteRead(b"")
        match = CHUNK_LINE_PATTERN.fullmatch(line[:-2])
        if match is None:
            raise http.client.IncompleteRead(b"")
        return int(match.group("size"), 16)

    def _get_chunk_left(self):
        chunk_left = self.chunk_left
        if not chunk_left:
            if chunk_left is not None and self._safe_read(2) != b"\r\n":
                raise http.client.IncompleteRead(b"")
            try:
                chunk_left = self._read_next_chunk_size()
            except ValueError as exc:
                raise http.client.IncompleteRead(b"") from exc
            if chunk_left == 0:
                self._read_and_discard_trailer()
                self._close_conn()
                chunk_left = None
            self.chunk_left = chunk_left
        return chunk_left

    def _read_and_discard_trailer(self):
        while True:
            line = self.fp.readline(65537)
            if len(line) > 65536 or not line or not line.endswith(b"\r\n"):
                raise http.client.IncompleteRead(b"")
            if line == b"\r\n":
                return
            name, separator, value = line[:-2].partition(b":")
            if (not separator or not re.fullmatch(HTTP_TOKEN, name)
                    or name.lower() in FORBIDDEN_TRAILERS
                    or not re.fullmatch(rb"[\x09\x20-\x7e\x80-\xff]*", value)):
                raise http.client.IncompleteRead(b"")


def _utc_stamp(now):
    current = now()
    if current.tzinfo is None or current.utcoffset() is None:
        raise CaptureError("Clock did not return a timezone-aware time")
    return current.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _live_connection():
    return http.client.HTTPSConnection(API_HOST, timeout=10, context=ssl.create_default_context())


def _response_headers(response):
    headers = {}
    for key, value in response.getheaders():
        headers.setdefault(key.lower(), []).append(value)
    content_length = None
    transfer_encoding = headers.get("transfer-encoding", [None])[0]
    content_encoding = headers.get("content-encoding", [None])[0]
    problems = []
    if response.headers.defects:
        problems.append(_issue("invalid_http_headers", "error", "raw", "HTTP header parsing failed"))
    length_values = headers.get("content-length", [])
    if length_values:
        if len(length_values) != 1 or not re.fullmatch(r"[0-9]+", length_values[0]):
            problems.append(_issue("invalid_content_length", "error", "raw.content_length", "Invalid Content-Length"))
        else:
            try:
                content_length = int(length_values[0])
            except ValueError:
                problems.append(_issue("invalid_content_length", "error", "raw.content_length", "Invalid Content-Length"))
    if len(headers.get("transfer-encoding", [])) > 1 or (
        transfer_encoding is not None and transfer_encoding.lower() != "chunked"
    ):
        problems.append(_issue("unsupported_transfer_encoding", "error", "raw.transfer_encoding", "Unsupported transfer encoding"))
    if transfer_encoding is not None and length_values:
        problems.append(_issue("conflicting_framing", "error", "raw", "Conflicting body framing"))
    if len(headers.get("content-encoding", [])) > 1 or (
        content_encoding is not None and content_encoding.lower() != "identity"
    ):
        problems.append(_issue("unsupported_content_encoding", "error", "raw.content_encoding", "Unsupported content encoding"))
    return content_length, transfer_encoding, content_encoding, problems


def fetch_market_data(connection_factory, *, now=None, monotonic=None):
    """Fetch once through an injected connection; the CLI injects only fixed HTTPS."""
    now = now or (lambda: datetime.now(timezone.utc))
    monotonic = monotonic or time.monotonic
    requested_at = _utc_stamp(now)
    started = monotonic()
    raw = {
        "http_status": None, "content_length": None, "transfer_encoding": None,
        "content_encoding": None, "body_complete": False, "encoding": "base64",
        "body_base64": None, "sha256": None, "byte_count": None,
    }
    body = None
    received_at = None
    issues = []
    complete = False
    connection = None
    try:
        connection = connection_factory()
        connection.response_class = _StrictHTTPResponse
        connection.request("GET", REQUEST_TARGET, headers={"Accept-Encoding": "identity"})
        response = connection.getresponse()
        raw["http_status"] = response.status
        length, transfer, encoding, header_issues = _response_headers(response)
        raw["content_length"] = length
        raw["transfer_encoding"] = transfer
        raw["content_encoding"] = encoding
        issues.extend(header_issues)
        body_parts = []
        byte_count = 0
        reached_end = False
        try:
            while byte_count <= BODY_LIMIT:
                chunk = response.read1(min(65536, BODY_LIMIT + 1 - byte_count))
                if not chunk:
                    reached_end = True
                    break
                body_parts.append(chunk)
                byte_count += len(chunk)
        except http.client.IncompleteRead as exc:
            if exc.partial:
                body_parts.append(exc.partial[:BODY_LIMIT + 1 - byte_count])
            issues.append(_issue("incomplete_body", "error", "raw", "HTTP body ended prematurely"))
        except (OSError, http.client.HTTPException) as exc:
            code = "timeout" if isinstance(exc, TimeoutError) else "interrupted_body"
            issues.append(_issue(code, "error", "raw", "HTTP body read failed"))
        collected = b"".join(body_parts)
        body = collected[:BODY_LIMIT]
        if len(collected) > BODY_LIMIT:
            issues.append(_issue("body_too_large", "error", "raw", "Body exceeds size limit"))
        elif reached_end:
            if length is not None and len(collected) != length:
                issues.append(_issue("content_length_mismatch", "error", "raw", "Body length differs from Content-Length"))
            elif transfer is None and length is None:
                issues.append(_issue("unverifiable_framing", "error", "raw", "Body completion cannot be verified"))
            elif not header_issues:
                complete = True
        if response.status != 200:
            code = "redirect" if 300 <= response.status < 400 else "http_error"
            issues.append(_issue(code, "error", "raw.http_status", "HTTP status is not 200"))
        if complete:
            received_at = _utc_stamp(now)
        elif not body:
            body = None
    except (OSError, http.client.HTTPException) as exc:
        code = "timeout" if isinstance(exc, TimeoutError) else "connection_error"
        issues.append(_issue(code, "error", "request", "HTTP request failed"))
    finally:
        if connection is not None:
            try:
                connection.close()
            except OSError:
                pass
    fetch_ended_at = _utc_stamp(now)
    elapsed = Decimal(str(monotonic())) - Decimal(str(started))
    if elapsed < 0:
        elapsed = 0
        issues.append(_issue("monotonic_clock_reversed", "error", "timing.elapsed_ms", "Monotonic clock reversed"))
    if body is not None:
        raw["body_base64"] = base64.b64encode(body).decode("ascii")
        raw["sha256"] = hashlib.sha256(body).hexdigest()
        raw["byte_count"] = len(body)
    raw["body_complete"] = complete
    capture_status = "success" if raw["http_status"] == 200 and complete and not issues else "failed"
    return {
        "raw": raw,
        "timing": {
            "requested_at": requested_at, "received_at": received_at,
            "fetch_ended_at": fetch_ended_at, "validated_at": None,
        "elapsed_ms": int(elapsed * 1000), "clock_status": "unverified",
        },
        "capture_status": capture_status,
        "issues": issues,
    }


def _pc_time(value):
    if not isinstance(value, str) or not PC_DATE_PATTERN.fullmatch(value):
        raise CaptureError("Invalid PC timestamp")
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise CaptureError("Invalid PC timestamp") from exc


def _clock_reversed(timing):
    values = [timing[name] for name in ("requested_at", "received_at", "fetch_ended_at", "validated_at") if timing[name] is not None]
    moments = [_pc_time(value) for value in values]
    return any(later < earlier for earlier, later in zip(moments, moments[1:]))


def create_capture_record(fetch, capture_id, source_mode, *, now=None):
    now = now or (lambda: datetime.now(timezone.utc))
    timing = dict(fetch["timing"])
    issues = list(fetch["issues"])
    if fetch["capture_status"] == "success":
        body = base64.b64decode(fetch["raw"]["body_base64"], validate=True)
        quality, count, quality_issues = validate_market_data(body)
        issues.extend(quality_issues)
        timing["validated_at"] = _utc_stamp(now)
    else:
        quality, count = "not_evaluated", None
    if _clock_reversed(timing):
        timing["clock_status"] = "invalid"
        issues.append(_issue("clock_reversed", "error", "timing", "PC clock moved backwards"))
    return {
        "schema_version": VERSION, "capture_id": capture_id, "source_mode": source_mode,
        "implementation": {
            "implementation_version": VERSION,
            "source_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
            "python_version": platform.python_version(),
        },
        "request": dict(REQUEST), "timing": timing, "raw": dict(fetch["raw"]),
        "assessment": {
            "validation_version": VERSION, "capture_status": fetch["capture_status"],
            "quality_status": quality, "record_count": count,
            "coverage": "unknown", "market_time_basis": "unverified", "issues": issues,
        },
    }


def _require_mapping(value, fields, name):
    if type(value) is not dict or not set(fields).issubset(value):
        raise CaptureError(f"Invalid {name} structure")


def _require_sha256(value, name):
    if type(value) is not str or not SHA256_PATTERN.fullmatch(value):
        raise CaptureError(f"Invalid {name} hash")


def _decode_body(raw):
    values = (raw["body_base64"], raw["sha256"], raw["byte_count"])
    if all(value is None for value in values):
        if raw["body_complete"]:
            raise CaptureError("Complete body is absent")
        return None
    if any(value is None for value in values):
        raise CaptureError("Incomplete raw body metadata")
    if type(values[0]) is not str or type(values[2]) is not int or values[2] < 0:
        raise CaptureError("Invalid raw body metadata")
    try:
        body = base64.b64decode(values[0], validate=True)
    except (binascii.Error, ValueError) as exc:
        raise CaptureError("Invalid Base64 body") from exc
    if base64.b64encode(body).decode("ascii") != values[0]:
        raise CaptureError("Noncanonical Base64 body")
    _require_sha256(values[1], "raw body")
    if len(body) != values[2] or hashlib.sha256(body).hexdigest() != values[1]:
        raise CaptureError("Raw body hash or byte count differs")
    if len(body) > BODY_LIMIT:
        raise CaptureError("Stored raw body exceeds limit")
    return body


def validate_capture_record(record):
    """Validate a candidate without requiring a publication certificate."""
    _require_mapping(record, ("schema_version", "capture_id", "source_mode", "implementation", "request", "timing", "raw", "assessment"), "capture")
    if record["schema_version"] != VERSION:
        raise CaptureError("Unsupported record version")
    if type(record["capture_id"]) is not str or not CAPTURE_ID_PATTERN.fullmatch(record["capture_id"]):
        raise CaptureError("Invalid capture ID")
    if record["source_mode"] not in ("live", "mock") or type(record["source_mode"]) is not str:
        raise CaptureError("Invalid source mode")
    _require_mapping(record["implementation"], ("implementation_version", "source_sha256", "python_version"), "implementation")
    implementation = record["implementation"]
    if implementation["implementation_version"] != VERSION or type(implementation["python_version"]) is not str or not implementation["python_version"]:
        raise CaptureError("Unsupported implementation information")
    _require_sha256(implementation["source_sha256"], "source")
    if type(record["request"]) is not dict or record["request"] != REQUEST or type(record["request"].get("count")) is not int:
        raise CaptureError("Unexpected request profile")

    _require_mapping(record["timing"], ("requested_at", "received_at", "fetch_ended_at", "validated_at", "elapsed_ms", "clock_status"), "timing")
    timing = record["timing"]
    for field in ("requested_at", "fetch_ended_at"):
        _pc_time(timing[field])
    for field in ("received_at", "validated_at"):
        if timing[field] is not None:
            _pc_time(timing[field])
    if type(timing["elapsed_ms"]) is not int or timing["elapsed_ms"] < 0:
        raise CaptureError("Invalid elapsed time")
    if timing["clock_status"] not in ("unverified", "invalid"):
        raise CaptureError("Invalid clock status")

    _require_mapping(record["raw"], ("http_status", "content_length", "transfer_encoding", "content_encoding", "body_complete", "encoding", "body_base64", "sha256", "byte_count"), "raw")
    raw = record["raw"]
    if raw["http_status"] is not None and (type(raw["http_status"]) is not int or not 100 <= raw["http_status"] <= 999):
        raise CaptureError("Invalid HTTP status")
    if raw["content_length"] is not None and (type(raw["content_length"]) is not int or raw["content_length"] < 0):
        raise CaptureError("Invalid Content-Length")
    if any(value is not None and type(value) is not str for value in (raw["transfer_encoding"], raw["content_encoding"])):
        raise CaptureError("Invalid HTTP encoding metadata")
    if type(raw["body_complete"]) is not bool or raw["encoding"] != "base64":
        raise CaptureError("Invalid body state")
    body = _decode_body(raw)
    if raw["body_complete"] and body is None:
        raise CaptureError("Complete response has no body bytes")
    if raw["body_complete"] and raw["content_length"] is not None and len(body) != raw["content_length"]:
        raise CaptureError("Content-Length does not match raw body")
    if raw["body_complete"] != (timing["received_at"] is not None):
        raise CaptureError("Receive time contradicts body completion")

    _require_mapping(record["assessment"], ("validation_version", "capture_status", "quality_status", "record_count", "coverage", "market_time_basis", "issues"), "assessment")
    assessment = record["assessment"]
    if assessment["validation_version"] != VERSION:
        raise CaptureError("Unsupported validation version")
    if assessment["capture_status"] not in ("success", "failed") or assessment["quality_status"] not in ("valid", "empty", "invalid", "not_evaluated"):
        raise CaptureError("Invalid assessment status")
    if assessment["record_count"] is not None and (type(assessment["record_count"]) is not int or assessment["record_count"] < 0):
        raise CaptureError("Invalid record count")
    if assessment["coverage"] != "unknown" or assessment["market_time_basis"] != "unverified":
        raise CaptureError("Unsupported market knowledge state")
    if type(assessment["issues"]) is not list:
        raise CaptureError("Invalid issue list")
    for issue in assessment["issues"]:
        _require_mapping(issue, ("code", "severity", "location", "message"), "issue")
        if any(type(issue[field]) is not str or not issue[field] for field in ("code", "severity", "location", "message")):
            raise CaptureError("Invalid issue field")
        if issue["severity"] not in ("error", "warning"):
            raise CaptureError("Invalid issue severity")

    reversed_clock = _clock_reversed(timing)
    clock_issues = [issue for issue in assessment["issues"] if issue["code"] == "clock_reversed"]
    if reversed_clock:
        if timing["clock_status"] != "invalid" or len(clock_issues) != 1 or clock_issues[0]["severity"] != "error" or clock_issues[0]["location"] != "timing":
            raise CaptureError("PC clock reversal is inconsistent")
    elif timing["clock_status"] != "unverified" or clock_issues:
        raise CaptureError("Clock status or issue contradicts PC timestamps")
    if assessment["capture_status"] == "success":
        if raw["http_status"] != 200 or not raw["body_complete"] or timing["validated_at"] is None:
            raise CaptureError("Successful capture lacks complete HTTP 200 body")
        if (raw["transfer_encoding"] is not None and raw["transfer_encoding"].lower() != "chunked") or (
            raw["content_encoding"] is not None and raw["content_encoding"].lower() != "identity"
        ):
            raise CaptureError("Successful capture has unsupported encoding")
        if raw["transfer_encoding"] is not None and raw["content_length"] is not None:
            raise CaptureError("Successful capture has conflicting framing")
        quality, count, expected_issues = validate_market_data(body)
        if assessment["quality_status"] != quality or assessment["record_count"] != count:
            raise CaptureError("Saved quality or record count contradicts raw body")
        actual_issues = [issue for issue in assessment["issues"] if issue["code"] in QUALITY_CODES]
        if actual_issues != expected_issues:
            raise CaptureError("Saved quality issues contradict raw body")
        if any(issue["severity"] == "error" and issue["code"] not in QUALITY_CODES and issue["code"] != "clock_reversed" for issue in assessment["issues"]):
            raise CaptureError("Successful capture has an unrelated error")
    else:
        if assessment["quality_status"] != "not_evaluated" or assessment["record_count"] is not None or timing["validated_at"] is not None:
            raise CaptureError("Failed capture was evaluated as market data")
        if any(issue["code"] in QUALITY_CODES for issue in assessment["issues"]):
            raise CaptureError("Failed capture has market quality findings")
        if not any(issue["severity"] == "error" and issue["code"] != "clock_reversed" for issue in assessment["issues"]):
            raise CaptureError("Failed capture lacks a capture error")
    if raw["body_complete"]:
        if raw["transfer_encoding"] is None and raw["content_length"] is None:
            raise CaptureError("Complete body lacks verifiable framing")
        if (raw["transfer_encoding"] is not None and raw["transfer_encoding"].lower() != "chunked") or (
            raw["content_encoding"] is not None and raw["content_encoding"].lower() != "identity"
        ) or (raw["transfer_encoding"] is not None and raw["content_length"] is not None):
            raise CaptureError("Complete body has unsupported framing or encoding")
        if assessment["capture_status"] == "failed" and raw["http_status"] == 200:
            raise CaptureError("Complete HTTP 200 body cannot be a failed capture")
    if raw["http_status"] is None and body is not None:
        raise CaptureError("Body bytes lack an HTTP response")
    if raw["http_status"] is not None and raw["http_status"] != 200:
        expected = "redirect" if 300 <= raw["http_status"] < 400 else "http_error"
        if not any(issue["code"] == expected and issue["severity"] == "error" for issue in assessment["issues"]):
            raise CaptureError("HTTP status issue is missing")
    return body


def _serialized(value):
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False) + "\n").encode("utf-8")


def _write_synced_temp(directory, prefix, content):
    descriptor, name = tempfile.mkstemp(prefix=prefix, suffix=".tmp", dir=directory)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
    except BaseException:
        try:
            os.close(descriptor)
        except OSError:
            pass
        raise
    return Path(name)


def save_capture(record, out_dir):
    """Publish a record and then its ready proof in an exclusive directory."""
    capture_id = record.get("capture_id") if type(record) is dict else None
    if type(capture_id) is not str or not CAPTURE_ID_PATTERN.fullmatch(capture_id):
        raise CaptureError("Invalid capture ID before save")
    directory = Path(out_dir) / capture_id
    record_temp = None
    ready_temp = None
    stage = "create capture directory"
    try:
        Path(out_dir).mkdir(parents=True, exist_ok=True)
        directory.mkdir()
        record_path = directory / "record.json"
        stage = "write record candidate"
        content = _serialized(record)
        record_temp = _write_synced_temp(directory, ".record-", content)
        stage = "verify record candidate"
        if record_temp.read_bytes() != content:
            raise CaptureError("Candidate bytes differ")
        validate_capture_record(_parse_json(record_temp.read_bytes()))
        stage = "publish record"
        os.replace(record_temp, record_path)
        record_temp = None
        stage = "verify published record"
        published = record_path.read_bytes()
        if published != content:
            raise CaptureError("Published record bytes differ")
        validate_capture_record(_parse_json(published))
        certificate = {
            "schema_version": VERSION, "capture_id": capture_id,
            "record_sha256": hashlib.sha256(published).hexdigest(),
            "publication_status": "ready",
        }
        stage = "write ready candidate"
        ready_content = _serialized(certificate)
        ready_temp = _write_synced_temp(directory, ".ready-", ready_content)
        if ready_temp.read_bytes() != ready_content:
            raise CaptureError("Ready candidate bytes differ")
        stage = "publish ready certificate"
        os.replace(ready_temp, directory / "ready.json")
        ready_temp = None
        return record_path
    except (OSError, ValueError, TypeError, RecursionError, CaptureError) as exc:
        raise CaptureError(f"Save failed at {stage}") from exc
    finally:
        for temporary in (record_temp, ready_temp):
            if temporary is not None:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    pass


def read_capture(record_path):
    """Read only a ready, hash-matched record; never modify its files."""
    record_path = Path(record_path)
    if record_path.name != "record.json":
        raise CaptureError("Expected record.json")
    try:
        ready = _parse_json((record_path.parent / "ready.json").read_bytes())
        _require_mapping(ready, ("schema_version", "capture_id", "record_sha256", "publication_status"), "ready")
        if ready["schema_version"] != VERSION or ready["publication_status"] != "ready":
            raise CaptureError("Unsupported ready certificate")
        _require_sha256(ready["record_sha256"], "record")
        content = record_path.read_bytes()
        if hashlib.sha256(content).hexdigest() != ready["record_sha256"]:
            raise CaptureError("Record hash differs from ready certificate")
        record = _parse_json(content)
        if type(record) is not dict or ready["capture_id"] != record.get("capture_id") or record_path.parent.name != ready["capture_id"]:
            raise CaptureError("Capture IDs do not match")
        validate_capture_record(record)
        return record
    except (OSError, ValueError, InvalidOperation, RecursionError, UnicodeDecodeError) as exc:
        raise CaptureError("Cannot verify published capture") from exc


def capture_once(out_dir, connection_factory, *, now=None, monotonic=None, capture_id=None):
    """Artificial-transport capture used by local tests; always marked mock."""
    return _capture(out_dir, connection_factory, "mock", now=now, monotonic=monotonic, capture_id=capture_id)


def _capture(out_dir, connection_factory, source_mode, *, now=None, monotonic=None, capture_id=None):
    capture_id = capture_id or f"capture_{uuid.uuid4().hex}"
    fetch = fetch_market_data(connection_factory, now=now, monotonic=monotonic)
    record = create_capture_record(fetch, capture_id, source_mode, now=now)
    path = save_capture(record, out_dir)
    if fetch["capture_status"] == "failed":
        code = 1
    elif record["assessment"]["quality_status"] != "valid" or record["timing"]["clock_status"] == "invalid":
        code = 2
    else:
        code = 0
    return code, path, record


def _print_summary(label, path, record, code, *, saved_at=None):
    request = record["request"]
    timing = record["timing"]
    raw = record["raw"]
    assessment = record["assessment"]
    issues = assessment["issues"]
    counts = Counter(issue["code"] for issue in issues)
    errors = sum(issue["severity"] == "error" for issue in issues)
    warnings = sum(issue["severity"] == "warning" for issue in issues)
    print(f"{label}: {path} 取得={assessment['capture_status']} 品質={assessment['quality_status']} 件数={assessment['record_count']}")
    print(f"取得条件: {request['exchange']} {request['product_code']} {request['method']} {request['endpoint']} count={request['count']} 価格={request['price_currency']} 数量={request['size_unit']}")
    print(f"取得元={record['source_mode']} 原本完全={raw['body_complete']} 原本バイト数={raw['byte_count']}")
    print(f"時刻: 要求={timing['requested_at']} 完全受信={timing['received_at']} 取得終了={timing['fetch_ended_at']} 品質確認={timing['validated_at']}")
    print(f"取得時間: elapsed_ms={timing['elapsed_ms']} PC時計={timing['clock_status']} 市場時刻基準={assessment['market_time_basis']} 網羅性={assessment['coverage']}")
    print(f"異常・警告: エラー={errors} 警告={warnings} 種別={dict(sorted(counts.items()))}")
    if saved_at is not None:
        print(f"保存検証完了={saved_at}")
    print(f"終了コード={code}")


def main(argv=None):
    parser = argparse.ArgumentParser(description="One-shot market execution capture")
    commands = parser.add_subparsers(dest="command", required=True)
    capture_command = commands.add_parser("capture")
    capture_command.add_argument("--live", action="store_true")
    capture_command.add_argument("--out-dir", default="data/raw")
    read_command = commands.add_parser("read")
    read_command.add_argument("--record", required=True)
    args = parser.parse_args(argv)
    if args.command == "read":
        try:
            record = read_capture(args.record)
        except CaptureError:
            print("保存記録の検証に失敗しました。", file=sys.stderr)
            return 2
        _print_summary("保存記録確認", args.record, record, 0)
        return 0
    if not args.live:
        print("実市場取得には --live の明示が必要です。", file=sys.stderr)
        return 2
    try:
        code, path, record = _capture(args.out_dir, _live_connection, "live")
    except CaptureError as exc:
        print(f"保存失敗: {exc}", file=sys.stderr)
        return 3
    _print_summary("取得記録", path, record, code, saved_at=_utc_stamp(lambda: datetime.now(timezone.utc)))
    return code


if __name__ == "__main__":
    raise SystemExit(main())

