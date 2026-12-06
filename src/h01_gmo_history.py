"""H01-S2-W1: fixed GMO history acquisition and conservative artificial validation."""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import http.client
import json
import math
import os
from pathlib import Path
import platform
import re
import ssl
import sys
import tempfile
import time


class W1Error(Exception):
    def __init__(self, message: str, code: str = "INVALID_RESPONSE", stage: str = "response", request_date: str | None = None):
        super().__init__(message)
        self.code, self.stage, self.request_date = code, stage, request_date


ROOT = Path(__file__).resolve().parents[1]
OUTPUT_ROOT = ROOT / "outputs" / "h01" / "s2w1"
FIXTURE_PATH = ROOT / "tests" / "fixtures" / "h01_gmo_mock.json"
ENDPOINT = "https://api.coin.z.com/public/v1/klines"
HOST = "api.coin.z.com"
PLAN_KEYS = {"schema_version", "research_id", "work_id", "run_id", "mode", "requested_symbol", "instrument_kind", "quote_currency", "interval", "endpoint", "research_start_at", "research_end_at", "required_start_at", "request_dates", "max_requests", "purpose"}
APPROVAL_KEYS = {"schema_version", "plan_sha256", "approved_at", "approval_ref", "usage_decision", "checked_at", "sources", "usage_scope", "decision_basis", "limitations", "holdout_excluded"}
FIXTURE_KEYS = {"schema_version", "research_start_at", "request_dates", "simulated_received_at", "ohlcv", "confirmed"}
META_KEYS = {"schema_version", "run_id", "plan_sha256", "request_index", "request_date", "request_method", "request_url", "origin", "request_started_at", "acquired_at", "simulated_received_at", "http_status", "content_encoding", "body_bytes", "body_sha256"}
MANIFEST_KEYS = {"schema_version", "research_id", "work_id", "spec_version", "dataset_id", "source_kind", "plan_sha256", "code_sha256", "fixture_sha256", "python_version", "normalized_at", "recorded_at", "status", "files"}
NORMALIZED_KEYS = {"schema_version", "source_kind", "source_id", "identity_basis", "dataset_id", "plan_sha256", "requested_symbol", "instrument_kind", "quote_currency", "timeframe_minutes", "research_start_at", "research_end_at", "required_start_at", "realtime_availability_verified", "bars"}
BAR_KEYS = {"start_at", "end_at", "ohlcv", "interval_closed", "provider_finality", "confirmed", "quality_status", "research_eligible", "available_at", "reasons", "raw_refs"}
QUALITY_KEYS = {"schema_version", "dataset_id", "plan_sha256", "requests", "issues", "summary"}
OHLCV_KEYS = {"open", "high", "low", "close", "volume"}
RUN_ID_RE = re.compile(r"w1-[a-z0-9][a-z0-9-]{0,60}\Z")
UTC_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z\Z")
DECIMAL_RE = re.compile(r"[0-9]+(?:\.[0-9]+)?\Z")
MILLIS_RE = re.compile(r"[0-9]{13}\Z")
HEX_RE = re.compile(r"[0-9a-f]{64}\Z")
ONE = timedelta(minutes=1)


def sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def json_bytes(value: object) -> bytes:
    try:
        return (json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")
    except (TypeError, ValueError, UnicodeError) as exc:
        raise W1Error("invalid JSON value") from exc


def _pairs(items):
    result = {}
    for key, value in items:
        if key in result:
            raise W1Error("duplicate JSON key")
        result[key] = value
    return result


def _constant(_):
    raise W1Error("nonstandard JSON number")


def load_json(raw: bytes):
    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=_pairs, parse_float=Decimal, parse_constant=_constant)
    except (UnicodeError, json.JSONDecodeError, RecursionError, ValueError, OverflowError, InvalidOperation) as exc:
        raise W1Error("invalid UTF-8 or JSON") from exc


def _keys(value, expected, stage="response"):
    if type(value) is not dict or set(value) != expected:
        raise W1Error("invalid object fields", "INVALID_RESPONSE", stage)


def _integer(value, *, minimum=0, maximum=None):
    return type(value) is int and value >= minimum and (maximum is None or value <= maximum)


def utc(value: str) -> datetime:
    if type(value) is not str or UTC_RE.fullmatch(value) is None:
        raise W1Error("invalid UTC timestamp", "INVALID_TIMESTAMP")
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise W1Error("invalid UTC timestamp", "INVALID_TIMESTAMP") from exc


def stamp(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def now() -> str:
    return stamp(datetime.now(timezone.utc))


def api_date(value: datetime) -> str:
    try:
        return (value + timedelta(hours=3)).strftime("%Y%m%d")
    except (OverflowError, ValueError) as exc:
        raise W1Error("API date overflow", "INVALID_TIMESTAMP", "plan") from exc


def source_window(day: str):
    if type(day) is not str or re.fullmatch(r"[0-9]{8}", day) is None:
        raise W1Error("invalid request date")
    try:
        end = datetime.strptime(day, "%Y%m%d").replace(tzinfo=timezone.utc) + timedelta(hours=21)
        return end - timedelta(days=1), end
    except (ValueError, OverflowError) as exc:
        raise W1Error("invalid request date") from exc


def millis_to_utc(value: str) -> str:
    if type(value) is not str or MILLIS_RE.fullmatch(value) is None or int(value) % 60000:
        raise W1Error("invalid openTime", "INVALID_TIMESTAMP")
    try:
        return stamp(datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(milliseconds=int(value)))
    except (ValueError, OverflowError) as exc:
        raise W1Error("invalid openTime", "INVALID_TIMESTAMP") from exc


def make_plan(mode: str, run_id: str, start: str) -> dict:
    beginning = utc(start)
    try:
        required = beginning - timedelta(minutes=5)
        end = beginning + timedelta(days=1)
        last = end - ONE
    except OverflowError as exc:
        raise W1Error("research period overflow", "INVALID_TIMESTAMP", "plan") from exc
    plan = {"schema_version": "h01-s2w1-plan-v0.1", "research_id": "H01", "work_id": "H01-S2-W1", "run_id": run_id, "mode": mode, "requested_symbol": "BTC_JPY", "instrument_kind": "leverage", "quote_currency": "JPY", "interval": "1min", "endpoint": ENDPOINT, "research_start_at": start, "research_end_at": stamp(end), "required_start_at": stamp(required), "request_dates": [api_date(required), api_date(last)], "max_requests": 2, "purpose": "technical_pilot"}
    validate_plan(plan)
    return plan


def validate_plan(plan: dict, fixture=None) -> None:
    _keys(plan, PLAN_KEYS, "plan")
    if type(plan["run_id"]) is not str or RUN_ID_RE.fullmatch(plan["run_id"]) is None:
        raise W1Error("invalid run ID", "INVALID_RESPONSE", "plan")
    if plan["mode"] not in ("mock", "live") or type(plan["mode"]) is not str:
        raise W1Error("invalid mode", "INVALID_RESPONSE", "plan")
    beginning = utc(plan["research_start_at"])
    if beginning.hour != 0 or beginning.minute != 0 or beginning.second != 0:
        raise W1Error("research start must be UTC midnight", "INVALID_TIMESTAMP", "plan")
    try:
        required = beginning - timedelta(minutes=5)
    except OverflowError as exc:
        raise W1Error("research period overflow", "INVALID_TIMESTAMP", "plan") from exc
    if api_date(required) < "20210415":
        raise W1Error("API date before lower bound", "INVALID_TIMESTAMP", "plan")
    expected = make_plan_fields(plan["mode"], plan["run_id"], beginning)
    if type(plan["max_requests"]) is not int or plan != expected:
        raise W1Error("plan does not match fixed contract", "INVALID_RESPONSE", "plan")
    if plan["mode"] == "mock":
        fixed = fixture if fixture is not None else load_fixture()
        if plan["research_start_at"] != fixed["research_start_at"] or plan["request_dates"] != fixed["request_dates"]:
            raise W1Error("mock plan does not match fixture", "INVALID_RESPONSE", "plan")


def make_plan_fields(mode, run_id, beginning):
    try:
        required = beginning - timedelta(minutes=5)
        end = beginning + timedelta(days=1)
        last = end - ONE
    except OverflowError as exc:
        raise W1Error("research period overflow", "INVALID_TIMESTAMP", "plan") from exc
    return {"schema_version": "h01-s2w1-plan-v0.1", "research_id": "H01", "work_id": "H01-S2-W1", "run_id": run_id, "mode": mode, "requested_symbol": "BTC_JPY", "instrument_kind": "leverage", "quote_currency": "JPY", "interval": "1min", "endpoint": ENDPOINT, "research_start_at": stamp(beginning), "research_end_at": stamp(end), "required_start_at": stamp(required), "request_dates": [api_date(required), api_date(last)], "max_requests": 2, "purpose": "technical_pilot"}


def load_fixture():
    value = load_json(FIXTURE_PATH.read_bytes())
    _keys(value, FIXTURE_KEYS)
    expected = {"schema_version": "h01-gmo-mock-v0.1", "research_start_at": "2024-01-10T00:00:00Z", "request_dates": ["20240110", "20240111"], "simulated_received_at": "2024-01-12T00:00:00Z", "ohlcv": {"open": "100", "high": "100", "low": "100", "close": "100", "volume": "1"}, "confirmed": True}
    if value != expected or type(value["confirmed"]) is not bool:
        raise W1Error("invalid fixed fixture")
    return value


def mock_bodies(fixture=None):
    fixture = load_fixture() if fixture is None else fixture
    result = {}
    for day in fixture["request_dates"]:
        first, _ = source_window(day)
        rows = []
        for index in range(1440):
            start = first + index * ONE
            delta = start - datetime(1970, 1, 1, tzinfo=timezone.utc)
            milliseconds = (delta.days * 86400 + delta.seconds) * 1000
            rows.append({"openTime": str(milliseconds), **fixture["ohlcv"]})
        result[day] = json_bytes({"status": 0, "data": rows, "responsetime": fixture["simulated_received_at"]})
    return result


def _provider_time(value):
    if type(value) is not str or re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]+)?(?:Z|[+-][0-9]{2}:[0-9]{2})", value) is None:
        raise W1Error("invalid provider response time")
    if not value.endswith("Z") and (int(value[-5:-3]) >= 24 or int(value[-2:]) >= 60):
        raise W1Error("invalid provider response time")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.utcoffset() is None:
            raise ValueError("timezone missing")
    except ValueError as exc:
        raise W1Error("invalid provider response time") from exc


def _decimal_field(value: str, *, positive: bool):
    if type(value) is not str or not 1 <= len(value) <= 64 or DECIMAL_RE.fullmatch(value) is None:
        raise W1Error("invalid OHLCV", "INVALID_OHLCV", "normalize")
    number = Decimal(value)
    if not number.is_finite() or (number <= 0 if positive else number < 0):
        raise W1Error("invalid OHLCV", "INVALID_OHLCV", "normalize")
    integer, dot, fraction = value.partition(".")
    integer = integer.lstrip("0") or "0"
    fraction = fraction.rstrip("0") if dot else ""
    return number, integer + (("." + fraction) if fraction else "")


def _row_ohlcv(row):
    values, normalized = {}, {}
    for field in ("open", "high", "low", "close", "volume"):
        values[field], normalized[field] = _decimal_field(row.get(field), positive=field != "volume")
    if values["high"] < max(values["open"], values["close"], values["low"]) or values["low"] > min(values["open"], values["close"], values["high"]):
        raise W1Error("inconsistent OHLCV", "INVALID_OHLCV", "normalize")
    try:
        floating = float(values["close"])
        supported = math.isfinite(floating) and abs(floating) >= sys.float_info.min and Decimal(str(floating)) == values["close"]
    except (ValueError, OverflowError):
        supported = False
    return values, normalized, supported


def _parse_body(body: bytes, day: str):
    value = load_json(body)
    if type(value) is not dict or "status" not in value or type(value["status"]) is not int:
        raise W1Error("invalid API status")
    if value["status"] != 0:
        raise W1Error("API reported an error", "API_ERROR", "response", day)
    _keys(value, {"status", "data", "responsetime"})
    if type(value["data"]) is not list:
        raise W1Error("invalid API data")
    _provider_time(value["responsetime"])
    first, end = source_window(day)
    rows = []
    previous = None
    out_of_order = False
    for index, row in enumerate(value["data"]):
        if type(row) is not dict or "openTime" not in row or not set(row) <= (OHLCV_KEYS | {"openTime"}):
            raise W1Error("invalid response row structure", "INVALID_RESPONSE", "response", day)
        try:
            at = utc(millis_to_utc(row["openTime"]))
        except W1Error as exc:
            exc.request_date = day
            raise
        if at < first or at >= end:
            raise W1Error("row outside API date", "OUT_OF_SOURCE_RANGE", "response", day)
        if previous is not None and at < previous:
            out_of_order = True
        previous = at
        rows.append((at, index, row))
    return rows, value["responsetime"], out_of_order


def _evaluate_group(rows):
    refs = sorted(({"request_date": day, "row_index": index} for day, index, _ in rows), key=lambda r: (r["request_date"], r["row_index"]))
    parsed = []
    codes = set()
    for _, _, row in rows:
        try:
            parsed.append(_row_ohlcv(row))
        except W1Error:
            parsed.append(None)
            codes.add("INVALID_OHLCV")
    identical = len(rows) > 1 and all(p is not None for p in parsed) and all(p[0] == parsed[0][0] for p in parsed[1:])
    conflicting = len(rows) > 1 and not identical
    if identical:
        codes.add("IDENTICAL_DUPLICATE")
    if conflicting:
        codes.add("CONFLICTING_DUPLICATE")
    if any(p is not None and not p[2] for p in parsed):
        codes.add("CLOSE_PRECISION_UNSUPPORTED")
    normalized = parsed[0][1] if parsed and parsed[0] is not None and "INVALID_OHLCV" not in codes and not conflicting else None
    return normalized, codes, refs, identical, conflicting


def transform(plan: dict, bodies: dict, plan_sha256: str, *, mode: str, metas: dict | None = None):
    validate_plan(plan)
    if mode != plan["mode"] or type(bodies) is not dict or set(bodies) != set(plan["request_dates"]):
        raise W1Error("response dates do not match plan")
    if type(plan_sha256) is not str or HEX_RE.fullmatch(plan_sha256) is None:
        raise W1Error("invalid plan hash")
    fixture = load_fixture() if mode == "mock" else None
    required = utc(plan["required_start_at"])
    end = utc(plan["research_end_at"])
    grouped = {}
    requests = []
    request_targets = 0
    for day in plan["request_dates"]:
        body = bodies[day]
        if type(body) is not bytes or len(body) > 4194304:
            raise W1Error("response too large", "RESPONSE_TOO_LARGE", "response", day)
        rows, provider_time, out_of_order = _parse_body(body, day)
        target_count = 0
        for at, index, row in rows:
            grouped.setdefault(at, []).append((day, index, row))
            if required <= at < end:
                target_count += 1
        request_targets += target_count
        requests.append({"request_date": day, "provider_response_time": provider_time, "raw_row_count": len(rows), "target_raw_row_count": target_count, "surplus_raw_row_count": len(rows) - target_count, "out_of_order": out_of_order})
    issues = []
    bars = []
    identical_extras = conflicting_groups = 0
    for at in sorted(grouped):
        if required <= at < end:
            continue
        _, codes, refs, _, _ = _evaluate_group(grouped[at])
        if codes:
            issues.append({"start_at": stamp(at), "scope": "surplus", "codes": sorted(codes), "raw_refs": refs})
    for index in range(1445):
        at = required + index * ONE
        rows = grouped.get(at, [])
        if rows:
            ohlcv, codes, refs, identical, conflicting = _evaluate_group(rows)
            if identical:
                identical_extras += len(rows) - 1
            if conflicting:
                conflicting_groups += 1
            status = "invalid" if codes & {"INVALID_OHLCV", "CLOSE_PRECISION_UNSUPPORTED", "CONFLICTING_DUPLICATE"} else "valid"
        else:
            ohlcv, codes, refs = None, {"MISSING_BAR"}, []
            status = "missing"
        if mode == "live" and rows:
            codes.add("FINALITY_UNKNOWN")
        if codes:
            issues.append({"start_at": stamp(at), "scope": "target", "codes": sorted(codes), "raw_refs": refs})
        if metas is not None:
            day = api_date(at)
            meta = metas[day]
            received = meta["simulated_received_at"] if mode == "mock" else meta["acquired_at"]
        else:
            received = fixture["simulated_received_at"] if mode == "mock" else None
        if received is None:
            raise W1Error("missing receive timestamp")
        closed = at + ONE <= utc(received)
        bars.append({"start_at": stamp(at), "end_at": stamp(at + ONE), "ohlcv": ohlcv, "interval_closed": closed, "provider_finality": "unknown" if mode == "live" and rows else "not_applicable", "confirmed": True if mode == "mock" and rows else None, "quality_status": status, "research_eligible": status == "valid" and mode == "mock", "available_at": None, "reasons": sorted(codes - {"IDENTICAL_DUPLICATE"}), "raw_refs": refs})
    issues.sort(key=lambda x: x["start_at"])
    counts = {state: sum(b["quality_status"] == state for b in bars) for state in ("valid", "invalid", "missing")}
    summary = {"expected_minute_count": 1445, "raw_row_count": sum(r["raw_row_count"] for r in requests), "target_raw_row_count": request_targets, "surplus_raw_row_count": sum(r["surplus_raw_row_count"] for r in requests), "valid_count": counts["valid"], "invalid_count": counts["invalid"], "missing_count": counts["missing"], "research_eligible_count": sum(b["research_eligible"] for b in bars), "identical_duplicate_extra_rows": identical_extras, "conflicting_duplicate_group_count": conflicting_groups, "finality_unknown_count": sum(b["provider_finality"] == "unknown" for b in bars)}
    normalized = {"schema_version": "h01-market-input-v0.1", "source_kind": "synthetic" if mode == "mock" else "market_history", "source_id": "gmo_mock" if mode == "mock" else "gmo_coin", "identity_basis": "simulated_request" if mode == "mock" else "request_parameters", "dataset_id": plan["run_id"], "plan_sha256": plan_sha256, "requested_symbol": "BTC_JPY", "instrument_kind": "leverage", "quote_currency": "JPY", "timeframe_minutes": 1, "research_start_at": plan["research_start_at"], "research_end_at": plan["research_end_at"], "required_start_at": plan["required_start_at"], "realtime_availability_verified": False, "bars": bars}
    quality = {"schema_version": "h01-s2w1-quality-v0.1", "dataset_id": plan["run_id"], "plan_sha256": plan_sha256, "requests": requests, "issues": issues, "summary": summary}
    return normalized, quality


def to_h01_s1(normalized: dict):
    _keys(normalized, NORMALIZED_KEYS)
    if normalized["source_kind"] != "synthetic" or normalized["source_id"] != "gmo_mock" or normalized["identity_basis"] != "simulated_request":
        raise W1Error("market history cannot enter artificial H01-S1", "INVALID_RESPONSE", "normalize")
    bars = []
    for item in normalized["bars"]:
        _keys(item, BAR_KEYS)
        if item["quality_status"] == "missing":
            continue
        if item["quality_status"] == "valid":
            if item["research_eligible"] is not True or item["confirmed"] is not True or type(item["ohlcv"]) is not dict:
                raise W1Error("invalid artificial eligibility", "INVALID_RESPONSE", "normalize")
            exact = Decimal(item["ohlcv"]["close"])
            price = float(exact)
            if not math.isfinite(price) or price < sys.float_info.min or Decimal(str(price)) != exact:
                raise W1Error("unsupported close precision", "CLOSE_PRECISION_UNSUPPORTED", "normalize")
            bars.append({"start_at": item["start_at"], "close": price, "confirmed": True})
        elif item["quality_status"] == "invalid":
            bars.append({"start_at": item["start_at"], "close": None, "confirmed": True})
        else:
            raise W1Error("invalid artificial quality", "INVALID_RESPONSE", "normalize")
    return {"schema_version": "h01-input-v0.1", "source_kind": "synthetic", "source_id": "gmo_mock", "dataset_id": normalized["dataset_id"], "symbol": "MOCK_BTC_JPY", "instrument_kind": "leverage", "quote_currency": "JPY", "timeframe_minutes": 1, "research_start_at": normalized["research_start_at"], "research_end_at": normalized["research_end_at"], "bars": bars}


def validate_approval(approval, plan_raw: bytes, start_at: str):
    from urllib.parse import urlsplit
    _keys(approval, APPROVAL_KEYS, "authorization")
    if approval["schema_version"] != "h01-s2w1-approval-v0.1" or approval["plan_sha256"] != sha(plan_raw) or approval["usage_decision"] != "allowed" or approval["holdout_excluded"] is not True:
        raise W1Error("approval does not match plan", "AUTHORIZATION_INVALID", "authorization")
    if approval["usage_scope"] != ["acquire", "local_store", "process", "research_reuse"] or type(approval["usage_scope"]) is not list:
        raise W1Error("invalid approval scope", "AUTHORIZATION_INVALID", "authorization")
    for field in ("approval_ref", "decision_basis"):
        if type(approval[field]) is not str or not approval[field].strip():
            raise W1Error("invalid approval field", "AUTHORIZATION_INVALID", "authorization")
    if type(approval["limitations"]) is not list or any(type(x) is not str or not x.strip() for x in approval["limitations"]):
        raise W1Error("invalid limitations", "AUTHORIZATION_INVALID", "authorization")
    if type(approval["sources"]) is not list or not approval["sources"]:
        raise W1Error("missing official sources", "AUTHORIZATION_INVALID", "authorization")
    for source in approval["sources"]:
        if type(source) is not str:
            raise W1Error("invalid source", "AUTHORIZATION_INVALID", "authorization")
        try:
            parsed = urlsplit(source)
            valid = (parsed.scheme == "https" and parsed.hostname in ("coin.z.com", "api.coin.z.com")
                     and parsed.username is None and parsed.password is None
                     and parsed.port in (None, 443) and not parsed.fragment)
        except ValueError:
            valid = False
        if not valid:
            raise W1Error("invalid official source", "AUTHORIZATION_INVALID", "authorization")
    checked, approved, started = utc(approval["checked_at"]), utc(approval["approved_at"]), utc(start_at)
    if not checked <= approved <= started:
        raise W1Error("approval timing invalid", "AUTHORIZATION_INVALID", "authorization")


def _required_paths(plan):
    names = ["plan.json", "normalized.json", "quality.json"]
    if plan["mode"] == "live":
        names.append("approval.json")
    for day in plan["request_dates"]:
        names.extend((f"raw/{day}.body", f"raw/{day}.meta.json"))
    return sorted(names)


def _reject_linked_path(path: Path, *, code: str, stage: str):
    try:
        resolved = path.resolve(strict=False)
        lexical = Path(os.path.abspath(path))
    except (OSError, RuntimeError, ValueError) as exc:
        raise W1Error("output path cannot be resolved", code, stage) from exc
    if resolved != lexical:
        raise W1Error("linked output path", code, stage)


def _check_destination(run_id: str, root: Path = OUTPUT_ROOT):
    if type(run_id) is not str or RUN_ID_RE.fullmatch(run_id) is None:
        raise W1Error("invalid run ID", "INVALID_RESPONSE", "storage")
    root = Path(root)
    destination = root / run_id
    _reject_linked_path(destination, code="STORAGE_FAILED", stage="storage")
    return destination


def _require_test_isolation(run_id: str, root: Path):
    try:
        destination = (root / run_id).resolve(strict=False)
        formal = OUTPUT_ROOT.resolve(strict=False)
    except (OSError, RuntimeError) as exc:
        raise W1Error("cannot resolve test output", "AUTHORIZATION_INVALID", "authorization") from exc
    if destination == formal or formal in destination.parents or destination in formal.parents:
        raise W1Error("artificial input requires isolated output", "AUTHORIZATION_INVALID", "authorization")


def _publish(path: Path, raw: bytes):
    _reject_linked_path(path, code="STORAGE_FAILED", stage="storage")
    path.parent.mkdir(parents=True, exist_ok=True)
    _reject_linked_path(path, code="STORAGE_FAILED", stage="storage")
    fd, name = tempfile.mkstemp(prefix=".w1-", suffix=".tmp", dir=path.parent)
    temporary = Path(name)
    published = False
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
        if temporary.read_bytes() != raw:
            raise W1Error("temporary file readback failed", "STORAGE_FAILED", "storage")
        os.link(temporary, path)
        published = True
        # The temporary inode was checked before publication. No fallible check
        # follows the final link, especially when publishing the manifest.
    except (OSError, W1Error) as exc:
        if isinstance(exc, W1Error):
            raise
        raise W1Error("file publication failed", "STORAGE_FAILED", "storage") from exc
    finally:
        try:
            temporary.unlink()
        except OSError:
            if not published:
                pass


def _read_exact(path: Path, expected: bytes):
    if path.read_bytes() != expected:
        raise W1Error("saved file differs", "VERIFY_FAILED", "verify")


def _meta(plan, plan_sha, day, index, body, *, mode, started=None, acquired=None, simulated=None, status=200):
    return {"schema_version": "h01-s2w1-response-v0.1", "run_id": plan["run_id"], "plan_sha256": plan_sha, "request_index": index, "request_date": day, "request_method": "GET", "request_url": f"{ENDPOINT}?symbol=BTC_JPY&interval=1min&date={day}", "origin": "mock" if mode == "mock" else "network", "request_started_at": started, "acquired_at": acquired, "simulated_received_at": simulated, "http_status": status, "content_encoding": "identity", "body_bytes": len(body), "body_sha256": sha(body)}


def _validate_meta(meta, plan, plan_sha, day, index, body):
    _keys(meta, META_KEYS, "verify")
    mode = plan["mode"]
    for key in ("request_started_at", "acquired_at", "simulated_received_at"):
        if meta[key] is not None:
            utc(meta[key])
    if mode == "mock":
        fixture = load_fixture()
        if meta["request_started_at"] is not None or meta["acquired_at"] is not None or meta["simulated_received_at"] != fixture["simulated_received_at"]:
            raise W1Error("invalid mock timestamps", "VERIFY_FAILED", "verify")
    elif meta["request_started_at"] is None or meta["acquired_at"] is None or meta["simulated_received_at"] is not None or utc(meta["request_started_at"]) > utc(meta["acquired_at"]):
        raise W1Error("invalid network timestamps", "VERIFY_FAILED", "verify")
    expected = _meta(plan, plan_sha, day, index, body, mode=mode, started=meta["request_started_at"], acquired=meta["acquired_at"], simulated=meta["simulated_received_at"], status=200)
    if meta != expected or type(meta["request_index"]) is not int or type(meta["http_status"]) is not int or type(meta["body_bytes"]) is not int:
        raise W1Error("response metadata differs", "VERIFY_FAILED", "verify")
    if mode == "live" and index == 0 and utc(meta["request_started_at"]) < source_window(plan["request_dates"][-1])[1]:
        raise W1Error("API date not finished", "VERIFY_FAILED", "verify")


def _safe_read(path: Path):
    try:
        _reject_linked_path(path, code="VERIFY_FAILED", stage="verify")
        if not path.is_file():
            raise W1Error("missing or linked required file", "VERIFY_FAILED", "verify")
        return path.read_bytes()
    except OSError as exc:
        raise W1Error("required file unreadable", "VERIFY_FAILED", "verify") from exc


def _failure(run_dir, plan, exc, attempts, *, owned=False):
    if not owned or run_dir is None or not run_dir.is_dir() or (run_dir / "manifest.json").exists():
        return
    failure = {"schema_version": "h01-s2w1-failure-v0.1", "run_id": plan["run_id"], "code": exc.code if isinstance(exc, W1Error) else "STORAGE_FAILED", "stage": exc.stage if isinstance(exc, W1Error) else "storage", "request_date": exc.request_date if isinstance(exc, W1Error) else None, "attempted_requests": attempts, "recorded_at": now()}
    try:
        _publish(run_dir / "failure.json", json_bytes(failure))
    except (OSError, W1Error):
        pass


def _rebuild(run_dir: Path, *, fixture_check=True):
    plan_raw = _safe_read(run_dir / "plan.json")
    plan = load_json(plan_raw)
    validate_plan(plan)
    if run_dir.name != plan["run_id"]:
        raise W1Error("run ID and directory differ", "VERIFY_FAILED", "verify")
    if (run_dir / "failure.json").exists():
        raise W1Error("failure record exists", "VERIFY_FAILED", "verify")
    plan_sha = sha(plan_raw)
    approval_raw = None
    if plan["mode"] == "live":
        approval_raw = _safe_read(run_dir / "approval.json")
    bodies, metas = {}, {}
    previous_acquired = None
    for index, day in enumerate(plan["request_dates"]):
        body = _safe_read(run_dir / "raw" / f"{day}.body")
        meta_raw = _safe_read(run_dir / "raw" / f"{day}.meta.json")
        meta = load_json(meta_raw)
        _validate_meta(meta, plan, plan_sha, day, index, body)
        if plan["mode"] == "live":
            if previous_acquired is not None and utc(meta["request_started_at"]) < previous_acquired:
                raise W1Error("request timestamps reversed", "VERIFY_FAILED", "verify", day)
            previous_acquired = utc(meta["acquired_at"])
        if meta_raw != json_bytes(meta):
            raise W1Error("noncanonical metadata", "VERIFY_FAILED", "verify")
        bodies[day], metas[day] = body, meta
    if plan["mode"] == "mock":
        if fixture_check and bodies != mock_bodies():
            raise W1Error("mock body differs from fixture", "VERIFY_FAILED", "verify")
    else:
        first_start = metas[plan["request_dates"][0]]["request_started_at"]
        validate_approval(load_json(approval_raw), plan_raw, first_start)
    normalized, quality = transform(plan, bodies, plan_sha, mode=plan["mode"], metas=metas)
    if _safe_read(run_dir / "normalized.json") != json_bytes(normalized) or _safe_read(run_dir / "quality.json") != json_bytes(quality):
        raise W1Error("reconversion differs", "VERIFY_FAILED", "verify")
    return plan, plan_raw, approval_raw, bodies, metas


def _manifest_candidate(run_dir, plan, plan_raw, bodies, *, normalized_at, recorded_at):
    paths = _required_paths(plan)
    files = []
    for name in paths:
        raw = _safe_read(run_dir / name)
        files.append({"path": name, "bytes": len(raw), "sha256": sha(raw)})
    return {"schema_version": "h01-s2w1-manifest-v0.1", "research_id": "H01", "work_id": "H01-S2-W1", "spec_version": "0.1", "dataset_id": plan["run_id"], "source_kind": "synthetic" if plan["mode"] == "mock" else "market_history", "plan_sha256": sha(plan_raw), "code_sha256": sha(Path(__file__).read_bytes()), "fixture_sha256": sha(FIXTURE_PATH.read_bytes()) if plan["mode"] == "mock" else None, "python_version": platform.python_version(), "normalized_at": normalized_at, "recorded_at": recorded_at, "status": "complete", "files": files}


def _verify_dir(run_dir: Path | str, *, root=OUTPUT_ROOT, fixture_check=True) -> dict:
    run_dir = Path(run_dir).absolute()
    _reject_linked_path(run_dir, code="VERIFY_FAILED", stage="verify")
    expected = _check_destination(run_dir.name, root).absolute()
    if run_dir != expected or not run_dir.is_dir():
        raise W1Error("run directory outside fixed output root", "VERIFY_FAILED", "verify")
    plan, plan_raw, _, bodies, metas = _rebuild(run_dir, fixture_check=fixture_check)
    manifest_raw = _safe_read(run_dir / "manifest.json")
    manifest = load_json(manifest_raw)
    _keys(manifest, MANIFEST_KEYS, "verify")
    for key in ("normalized_at", "recorded_at"):
        utc(manifest[key])
    if utc(manifest["normalized_at"]) > utc(manifest["recorded_at"]):
        raise W1Error("manifest timing reversed", "VERIFY_FAILED", "verify")
    if plan["mode"] == "live":
        for meta in metas.values():
            if utc(meta["acquired_at"]) > utc(manifest["normalized_at"]):
                raise W1Error("live timing reversed", "VERIFY_FAILED", "verify")
    expected_manifest = _manifest_candidate(run_dir, plan, plan_raw, bodies, normalized_at=manifest["normalized_at"], recorded_at=manifest["recorded_at"])
    if manifest_raw != json_bytes(manifest) or manifest != expected_manifest or manifest_raw != json_bytes(expected_manifest):
        raise W1Error("manifest differs", "VERIFY_FAILED", "verify")
    if type(manifest["files"]) is not list or [entry.get("path") if type(entry) is dict else None for entry in manifest["files"]] != _required_paths(plan):
        raise W1Error("manifest file list invalid", "VERIFY_FAILED", "verify")
    for entry in manifest["files"]:
        _keys(entry, {"path", "bytes", "sha256"}, "verify")
        if type(entry["bytes"]) is not int or type(entry["sha256"]) is not str:
            raise W1Error("manifest file entry type", "VERIFY_FAILED", "verify")
    return manifest


def verify(run_dir: Path | str) -> dict:
    return _verify_dir(run_dir)


class _StrictHTTPResponse(http.client.HTTPResponse):
    def _read_next_chunk_size(self):
        line = self.fp.readline(65537)
        token = rb"[!#$%&'*+.^_`|~0-9A-Za-z-]+"
        quoted = rb'"(?:[\x09\x20-\x21\x23-\x5b\x5d-\x7e\x80-\xff]|\\[\x09\x20-\x7e\x80-\xff])*"'
        pattern = rb"([0-9A-Fa-f]+)(?:[ \t]*;[ \t]*" + token + rb"(?:[ \t]*=[ \t]*(?:" + token + rb"|" + quoted + rb"))?)*[ \t]*"
        if len(line) > 65536 or not line.endswith(b"\r\n") or re.fullmatch(pattern, line[:-2]) is None:
            raise http.client.IncompleteRead(b"")
        return int(line[:-2].split(b";", 1)[0], 16)

    def _get_chunk_left(self):
        chunk_left = self.chunk_left
        if not chunk_left:
            if chunk_left is not None and self._safe_read(2) != b"\r\n":
                raise http.client.IncompleteRead(b"")
            chunk_left = self._read_next_chunk_size()
            if chunk_left == 0:
                self._read_and_discard_trailer()
                self._close_conn()
                chunk_left = None
            self.chunk_left = chunk_left
        return chunk_left

    def _read_and_discard_trailer(self):
        forbidden = {b"content-length", b"transfer-encoding", b"content-encoding", b"host"}
        while True:
            line = self.fp.readline(65537)
            if len(line) > 65536 or not line or not line.endswith(b"\r\n"):
                raise http.client.IncompleteRead(b"")
            if line == b"\r\n":
                return
            name, sep, value = line[:-2].partition(b":")
            if not sep or re.fullmatch(rb"[!#$%&'*+.^_`|~0-9A-Za-z-]+", name) is None or name.lower() in forbidden or re.fullmatch(rb"[\x09\x20-\x7e\x80-\xff]*", value) is None:
                raise http.client.IncompleteRead(b"")


def _https_get(day: str):
    connection = http.client.HTTPSConnection(HOST, timeout=15, context=ssl.create_default_context())
    connection.response_class = _StrictHTTPResponse
    try:
        connection.request("GET", f"/public/v1/klines?symbol=BTC_JPY&interval=1min&date={day}", headers={"Accept-Encoding": "identity"})
        response = connection.getresponse()
        if response.headers.defects:
            raise W1Error("malformed HTTP headers", "FETCH_FAILED", "fetch", day)
        headers = {}
        for key, value in response.getheaders():
            headers.setdefault(key.lower(), []).append(value)
        if len(headers.get("content-encoding", [])) > 1 or headers.get("content-encoding", ["identity"])[0].lower() != "identity":
            raise W1Error("compressed response", "FETCH_FAILED", "fetch", day)
        length_values = headers.get("content-length", [])
        transfer_values = headers.get("transfer-encoding", [])
        if len(length_values) > 1 or (length_values and re.fullmatch(r"[0-9]+", length_values[0]) is None) or len(transfer_values) > 1 or (transfer_values and transfer_values[0].lower() != "chunked") or (length_values and transfer_values):
            raise W1Error("invalid HTTP framing", "FETCH_FAILED", "fetch", day)
        if length_values and int(length_values[0]) > 4194304:
            raise W1Error("response too large", "RESPONSE_TOO_LARGE", "fetch", day)
        try:
            body = response.read(4194305)
        except (http.client.IncompleteRead, http.client.HTTPException, OSError) as exc:
            raise W1Error("incomplete HTTP response", "FETCH_FAILED", "fetch", day) from exc
        if len(body) > 4194304:
            raise W1Error("response too large", "RESPONSE_TOO_LARGE", "fetch", day)
        if length_values and len(body) != int(length_values[0]):
            raise W1Error("body length mismatch", "FETCH_FAILED", "fetch", day)
        return response.status, body, "identity"
    finally:
        connection.close()


def execute(plan_raw: bytes, *, approval_raw: bytes | None = None, allow_network=False, transport=None, output_root: Path | None = None, mock_body_override=None, clock=now, monotonic=time.monotonic, sleeper=time.sleep) -> Path:
    plan = load_json(plan_raw)
    validate_plan(plan)
    mode = plan["mode"]
    root = OUTPUT_ROOT if output_root is None else Path(output_root)
    if transport is not None or mock_body_override is not None:
        _require_test_isolation(plan["run_id"], root)
    if mode == "live":
        if not allow_network or approval_raw is None:
            raise W1Error("network not authorized", "AUTHORIZATION_INVALID", "authorization")
        if mock_body_override is not None:
            raise W1Error("mock override is not a live transport", "AUTHORIZATION_INVALID", "authorization")
        start_at = clock()
        validate_approval(load_json(approval_raw), plan_raw, start_at)
        if utc(start_at) < source_window(plan["request_dates"][-1])[1]:
            raise W1Error("API date still open", "AUTHORIZATION_INVALID", "authorization")
    elif approval_raw is not None or allow_network or transport is not None:
        raise W1Error("invalid mock options", "AUTHORIZATION_INVALID", "authorization")
    run_dir = _check_destination(plan["run_id"], root)
    if run_dir.exists():
        raise W1Error("run ID already exists", "STORAGE_FAILED", "storage")
    attempts = 0
    owned = False
    try:
        root.mkdir(parents=True, exist_ok=True)
        run_dir.mkdir(exist_ok=False)
        owned = True
        _publish(run_dir / "plan.json", plan_raw)
        if mode == "live":
            _publish(run_dir / "approval.json", approval_raw)
        fixture = load_fixture() if mode == "mock" else None
        mock = mock_bodies(fixture) if mode == "mock" and mock_body_override is None else mock_body_override
        if mode == "mock" and (type(mock) is not dict or set(mock) != set(plan["request_dates"])):
            raise W1Error("invalid mock body override", "INVALID_RESPONSE", "response")
        bodies, metas = {}, {}
        prior_start = None
        previous_acquired = None
        for index, day in enumerate(plan["request_dates"]):
            if mode == "live":
                started = clock()
                if utc(started) < utc(start_at):
                    raise W1Error("PC clock reversed", "FETCH_FAILED", "fetch", day)
                if previous_acquired is not None and utc(started) < previous_acquired:
                    raise W1Error("request timestamps reversed", "FETCH_FAILED", "fetch", day)
                current = monotonic()
                if prior_start is not None and current - prior_start < 2:
                    sleeper(2 - (current - prior_start))
                    started = clock()
                    if utc(started) < utc(start_at):
                        raise W1Error("PC clock reversed", "FETCH_FAILED", "fetch", day)
                    if previous_acquired is not None and utc(started) < previous_acquired:
                        raise W1Error("request timestamps reversed", "FETCH_FAILED", "fetch", day)
                    current = monotonic()
                    if current - prior_start < 2:
                        raise W1Error("request interval too short", "FETCH_FAILED", "fetch", day)
                prior_start = current
                attempts += 1
                try:
                    status, body, encoding = (transport if transport is not None else _https_get)(day)
                except W1Error:
                    raise
                except Exception as exc:
                    raise W1Error("transport failed", "FETCH_FAILED", "fetch", day) from exc
                acquired = clock()
                if encoding != "identity":
                    raise W1Error("unsupported content encoding", "FETCH_FAILED", "fetch", day)
                simulated = None
            else:
                attempts += 1
                status, body, started, acquired, simulated = 200, mock[day], None, None, fixture["simulated_received_at"]
            if type(status) is not int or not 100 <= status <= 999 or type(body) is not bytes:
                raise W1Error("invalid transport result", "FETCH_FAILED", "fetch", day)
            if len(body) > 4194304:
                raise W1Error("response too large", "RESPONSE_TOO_LARGE", "fetch", day)
            meta = _meta(plan, sha(plan_raw), day, index, body, mode=mode, started=started, acquired=acquired, simulated=simulated, status=status)
            _publish(run_dir / "raw" / f"{day}.body", body)
            _publish(run_dir / "raw" / f"{day}.meta.json", json_bytes(meta))
            _read_exact(run_dir / "raw" / f"{day}.body", body)
            _read_exact(run_dir / "raw" / f"{day}.meta.json", json_bytes(meta))
            if mode == "live":
                if utc(started) > utc(acquired):
                    raise W1Error("PC clock reversed", "FETCH_FAILED", "fetch", day)
                previous_acquired = utc(acquired)
            bodies[day], metas[day] = body, meta
            if status != 200:
                raise W1Error("HTTP status not 200", "HTTP_ERROR", "response", day)
            try:
                _parse_body(body, day)
            except W1Error as exc:
                exc.request_date = day
                raise
        normalized, quality = transform(plan, bodies, sha(plan_raw), mode=mode, metas=metas)
        normalized_at = clock()
        _publish(run_dir / "normalized.json", json_bytes(normalized))
        _publish(run_dir / "quality.json", json_bytes(quality))
        _rebuild(run_dir, fixture_check=mock_body_override is None)
        recorded_at = clock()
        if utc(normalized_at) > utc(recorded_at) or (mode == "live" and any(utc(meta["acquired_at"]) > utc(normalized_at) for meta in metas.values())):
            raise W1Error("record timing reversed", "INVALID_TIMESTAMP", "publish")
        manifest = _manifest_candidate(run_dir, plan, plan_raw, bodies, normalized_at=normalized_at, recorded_at=recorded_at)
        _publish(run_dir / "manifest.json", json_bytes(manifest))
        return run_dir
    except Exception as exc:
        _failure(run_dir, plan, exc, attempts, owned=owned)
        if isinstance(exc, W1Error):
            raise
        raise W1Error("execution failed", "STORAGE_FAILED", "storage") from exc


def main(argv=None):
    parser = argparse.ArgumentParser(description="H01-S2-W1 GMO history technical pilot")
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("plan")
    p.add_argument("--mode", required=True, choices=("mock", "live"))
    p.add_argument("--run-id", required=True)
    p.add_argument("--start", required=True)
    p = sub.add_parser("run-mock")
    p.add_argument("--plan", required=True)
    p = sub.add_parser("fetch")
    p.add_argument("--plan", required=True)
    p.add_argument("--approval", required=True)
    p.add_argument("--allow-network", action="store_true")
    p = sub.add_parser("verify")
    p.add_argument("--run-dir", required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "plan":
            sys.stdout.buffer.write(json_bytes(make_plan(args.mode, args.run_id, args.start)))
        elif args.command == "run-mock":
            plan_raw = Path(args.plan).read_bytes()
            plan = load_json(plan_raw)
            if type(plan) is not dict or plan.get("mode") != "mock":
                raise W1Error("run-mock requires mock plan", "AUTHORIZATION_INVALID", "authorization")
            print(execute(plan_raw))
        elif args.command == "fetch":
            if not args.allow_network:
                raise W1Error("network flag absent", "AUTHORIZATION_INVALID", "authorization")
            plan_raw = Path(args.plan).read_bytes()
            plan = load_json(plan_raw)
            if type(plan) is not dict or plan.get("mode") != "live":
                raise W1Error("fetch requires live plan", "AUTHORIZATION_INVALID", "authorization")
            print(execute(plan_raw, approval_raw=Path(args.approval).read_bytes(), allow_network=True))
        else:
            verify(args.run_dir)
            print("verified")
        return 0
    except (OSError, W1Error) as exc:
        code = exc.code if isinstance(exc, W1Error) else "STORAGE_FAILED"
        print(f"H01-S2-W1 failed: {code}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
