"""H01-S1: synthetic minute prices to independently verifiable market experiences.

This module does not fetch live data, infer availability, or make trading decisions.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import json
import math
import os
from pathlib import Path
import platform
import re
import sys
import tempfile


class H01Error(Exception):
    """Input, quality-contract, storage, or verification failure."""


INPUT_KEYS = frozenset({"schema_version", "source_kind", "source_id", "dataset_id",
                        "symbol", "instrument_kind", "quote_currency", "timeframe_minutes",
                        "research_start_at", "research_end_at", "bars"})
BAR_KEYS = frozenset({"start_at", "close", "confirmed"})
PRICE_CODES = ("MISSING_BAR", "INVALID_CLOSE", "INVALID_CONFIRMED",
               "UNCONFIRMED_BAR", "CONFLICTING_DUPLICATE")
PARAMETERS = {
    "sampling_minutes": 5, "observation_minutes": 60, "evaluation_minutes": 60,
    "stride_minutes": 120, "timezone": "UTC", "anchor_at": "00:00:00Z",
    "metric": "realized_volatility", "calculation_version": "h01-rv-v0.1",
    "annualized": False,
}
UTC_PATTERN = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z\Z")
FIVE = timedelta(minutes=5)
ONE = timedelta(minutes=1)


def _unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise H01Error("duplicate JSON key")
        result[key] = value
    return result


def _reject_constant(value):
    raise H01Error("nonstandard JSON number")


def _load_json(raw: bytes):
    try:
        return json.loads(raw.decode("utf-8"), parse_float=Decimal, parse_int=int,
                          parse_constant=_reject_constant, object_pairs_hook=_unique_pairs)
    except (UnicodeError, json.JSONDecodeError, InvalidOperation, RecursionError,
            ValueError, OverflowError) as exc:
        raise H01Error("invalid JSON or UTF-8") from exc


def _utc(value) -> datetime:
    if not isinstance(value, str) or UTC_PATTERN.fullmatch(value) is None:
        raise H01Error("invalid UTC timestamp")
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise H01Error("nonexistent UTC timestamp") from exc


def _stamp(value: datetime) -> str:
    return value.isoformat(timespec="seconds").replace("+00:00", "Z")


def _input(raw: bytes):
    value = _load_json(raw)
    if not isinstance(value, dict) or set(value) != INPUT_KEYS:
        raise H01Error("invalid input structure")
    if value["schema_version"] != "h01-input-v0.1" or value["source_kind"] != "synthetic":
        raise H01Error("unsupported input profile")
    for key in ("source_id", "dataset_id", "symbol", "instrument_kind", "quote_currency"):
        if not isinstance(value[key], str) or not value[key].strip():
            raise H01Error("invalid input metadata")
    if type(value["timeframe_minutes"]) is not int or value["timeframe_minutes"] != 1:
        raise H01Error("invalid timeframe")
    start, end = _utc(value["research_start_at"]), _utc(value["research_end_at"])
    for boundary in (start, end):
        if boundary.hour % 2 or boundary.minute or boundary.second:
            raise H01Error("research boundary must be even UTC hour")
    duration = end - start
    if duration <= timedelta(0) or duration.total_seconds() % 7200:
        raise H01Error("invalid research duration")
    if not isinstance(value["bars"], list):
        raise H01Error("bars must be an array")
    try:
        required_start = start - FIVE
    except OverflowError as exc:
        raise H01Error("required minute range outside UTC datetime") from exc
    grouped = {}
    for item in value["bars"]:
        if not isinstance(item, dict) or not BAR_KEYS.issuperset(item) or "start_at" not in item:
            raise H01Error("invalid minute bar structure")
        when = _utc(item["start_at"])
        if when.second or when < required_start or when >= end:
            raise H01Error("minute bar outside required range")
        grouped.setdefault(when, []).append(item)
    return value, start, end, grouped


def _close(value):
    if isinstance(value, bool) or not isinstance(value, (int, Decimal)):
        return None
    try:
        exact = Decimal(value)
        if not exact.is_finite() or exact <= 0:
            return None
        number = float(exact)
        if not math.isfinite(number) or number < sys.float_info.min:
            return None
        if Decimal(str(number)) != exact:
            return None
        return exact, number
    except (InvalidOperation, OverflowError, ValueError):
        return None


def _bar_quality(item):
    issues = []
    close = _close(item.get("close"))
    if close is None:
        issues.append("INVALID_CLOSE")
    confirmed = item.get("confirmed")
    if type(confirmed) is not bool:
        issues.append("INVALID_CONFIRMED")
    elif not confirmed:
        issues.append("UNCONFIRMED_BAR")
    return close, confirmed, issues


def _minute_states(start: datetime, end: datetime, grouped):
    states = {}
    warnings = []
    minute_count = int((end - (start - FIVE)).total_seconds() // 60)
    for offset in range(minute_count):
        when = start - FIVE + offset * ONE
        rows = grouped.get(when, [])
        if not rows:
            states[when] = (None, ["MISSING_BAR"])
            continue
        checked = [_bar_quality(item) for item in rows]
        issues = set(code for _, _, codes in checked for code in codes)
        if len(rows) > 1:
            first_close, first_confirmed, _ = checked[0]
            identical = (all(close is not None and type(confirmed) is bool for close, confirmed, _ in checked)
                         and all(close[0] == first_close[0] and confirmed is first_confirmed
                                 for close, confirmed, _ in checked))
            if identical:
                warnings.append({"code": "IDENTICAL_DUPLICATE", "bar_start_at": _stamp(when),
                                 "extra_rows": len(rows) - 1})
            else:
                issues.add("CONFLICTING_DUPLICATE")
        number = checked[0][0][1] if not issues else None
        states[when] = (number, sorted(issues))
    return states, warnings


def _prices(start: datetime, end: datetime, states):
    result = []
    count = int((end - start).total_seconds() // 300) + 1
    for index in range(count):
        at = start + index * FIVE
        reasons = []
        for minutes_before in range(5, 0, -1):
            when = at - minutes_before * ONE
            for code in states[when][1]:
                reasons.append({"code": code, "bar_start_at": _stamp(when)})
        reasons.sort(key=lambda reason: (reason["bar_start_at"], reason["code"]))
        value = states[at - ONE][0] if not reasons else None
        result.append({"end_at": _stamp(at), "status": "valid" if value is not None else "invalid",
                       "price": value, "reasons": reasons})
    return result


def realized_volatility(values) -> float:
    """sqrt(sum(log-return squared)) for exactly 13 adjacent prices."""
    if len(values) != 13:
        raise ValueError("13 prices required")
    returns = []
    for previous, current in zip(values, values[1:]):
        if previous == current:
            change = 0.0
        elif abs(current - previous) <= 0.5 * previous:
            change = math.log1p((current - previous) / previous)
        else:
            change = math.log(current) - math.log(previous)
        returns.append(change * change)
    result = math.sqrt(math.fsum(returns))
    if not math.isfinite(result) or result < 0:
        raise ArithmeticError("nonfinite volatility")
    return result


def _side(prices):
    reasons = []
    for price in prices:
        for item in price["reasons"]:
            reasons.append({"code": item["code"], "price_end_at": price["end_at"],
                            "bar_start_at": item["bar_start_at"]})
    if reasons:
        unique = {(r["code"], r["price_end_at"], r["bar_start_at"]): r for r in reasons}
        ordered = sorted(unique.values(), key=lambda r: (r["price_end_at"], r["bar_start_at"], r["code"]))
        return "invalid", None, ordered
    try:
        value = realized_volatility([p["price"] for p in prices])
    except (ArithmeticError, ValueError, OverflowError, ZeroDivisionError):
        return "invalid", None, [{"code": "CALCULATION_ERROR", "price_end_at": None, "bar_start_at": None}]
    return "valid", value, []


def _experiences(start: datetime, end: datetime, prices):
    result = []
    count = int((end - start).total_seconds() // 7200)
    for index in range(count):
        center = 12 + 24 * index
        observation = start + timedelta(minutes=60 + 120 * index)
        x_status, x, x_reasons = _side(prices[center - 12:center + 1])
        y_status, y, y_reasons = _side(prices[center:center + 13])
        result.append({
            "observation_start_at": _stamp(observation - timedelta(minutes=60)),
            "observation_at": _stamp(observation),
            "evaluation_end_at": _stamp(observation + timedelta(minutes=60)),
            "x_status": x_status, "x": x, "x_reasons": x_reasons,
            "y_status": y_status, "y": y, "y_reasons": y_reasons,
            "pair_valid": x_status == "valid" and y_status == "valid",
        })
    return result


def _summary(input_bar_count, prices, experiences, warnings):
    pair_count = sum(item["pair_valid"] for item in experiences)
    x_only = sum(item["x_status"] == "valid" and item["y_status"] == "invalid" for item in experiences)
    y_only = sum(item["x_status"] == "invalid" and item["y_status"] == "valid" for item in experiences)
    counts = {code: 0 for code in PRICE_CODES}
    for price in prices:
        for reason in price["reasons"]:
            counts[reason["code"]] += 1
    return {
        "input_bar_count": input_bar_count, "price_count": len(prices),
        "price_valid_count": sum(p["status"] == "valid" for p in prices),
        "candidate_count": len(experiences),
        "x_valid_count": pair_count + x_only, "y_valid_count": pair_count + y_only,
        "pair_valid_count": pair_count, "x_only_count": x_only, "y_only_count": y_only,
        "both_invalid_count": len(experiences) - pair_count - x_only - y_only,
        "identical_duplicate_extra_rows": sum(w["extra_rows"] for w in warnings),
        "price_reason_counts": counts,
        "calculation_error_count": sum(reason["code"] == "CALCULATION_ERROR"
                                       for item in experiences
                                       for reason in item["x_reasons"] + item["y_reasons"]),
    }


def build_record(input_bytes: bytes, *, recorded_at: str | None = None) -> dict:
    """Recompute from the exact original bytes; never repair or reorder input."""
    data, start, end, grouped = _input(input_bytes)
    if recorded_at is None:
        recorded_at = _stamp(datetime.now(timezone.utc))
    _utc(recorded_at)
    states, warnings = _minute_states(start, end, grouped)
    prices = _prices(start, end, states)
    experiences = _experiences(start, end, prices)
    return {
        "schema_version": "h01-record-v0.1", "research_id": "H01", "work_id": "H01-S1",
        "spec_version": "0.1", "input": {key: value for key, value in data.items() if key != "bars"},
        "input_sha256": hashlib.sha256(input_bytes).hexdigest(),
        "code_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "python_version": platform.python_version(), "recorded_at": recorded_at,
        "acquired_at": None, "available_at": None, "realtime_availability_verified": False,
        "parameters": dict(PARAMETERS), "warnings": warnings, "prices": prices,
        "experiences": experiences, "summary": _summary(len(data["bars"]), prices, experiences, warnings),
    }


def _same(actual, expected, path="record", *, tolerant=True):
    """Strict recursive contract comparison, with tolerance only for computed X/Y."""
    if isinstance(expected, dict):
        if not isinstance(actual, dict) or set(actual) != set(expected):
            raise H01Error("record structure mismatch at " + path)
        for key, value in expected.items():
            _same(actual[key], value, path + "." + key, tolerant=tolerant)
    elif isinstance(expected, list):
        if not isinstance(actual, list) or len(actual) != len(expected):
            raise H01Error("record array mismatch at " + path)
        for index, value in enumerate(expected):
            _same(actual[index], value, f"{path}[{index}]", tolerant=tolerant)
    elif type(expected) is bool:
        if type(actual) is not bool or actual is not expected:
            raise H01Error("record boolean mismatch at " + path)
    elif type(expected) is int:
        if type(actual) is not int or actual != expected:
            raise H01Error("record integer mismatch at " + path)
    elif type(expected) is float:
        if isinstance(actual, bool) or not isinstance(actual, (int, Decimal)):
            raise H01Error("record number type mismatch at " + path)
        precise = Decimal(actual)
        if not precise.is_finite():
            raise H01Error("nonfinite record number at " + path)
        if tolerant and (path.endswith(".x") or path.endswith(".y")):
            if precise < 0 or precise.is_zero() != (expected == 0):
                raise H01Error("invalid calculated number at " + path)
            number = float(precise)
            if not math.isfinite(number):
                raise H01Error("invalid calculated number at " + path)
            if not math.isclose(number, expected, rel_tol=1e-9, abs_tol=1e-12):
                raise H01Error("calculated number mismatch at " + path)
        elif precise != Decimal(str(expected)):
            raise H01Error("price mismatch at " + path)
    elif type(actual) is not type(expected) or actual != expected:
        raise H01Error("record value mismatch at " + path)


def _verify_bytes(input_bytes: bytes, record_bytes: bytes) -> None:
    saved = _load_json(record_bytes)
    if not isinstance(saved, dict) or "recorded_at" not in saved:
        raise H01Error("invalid record structure")
    _utc(saved["recorded_at"])
    expected = build_record(input_bytes, recorded_at=saved["recorded_at"])
    _same(saved, expected)


def _readback_candidate(path: Path, input_bytes: bytes, planned: dict) -> None:
    raw = path.read_bytes()
    saved = _load_json(raw)
    _same(saved, planned, tolerant=False)
    _verify_bytes(input_bytes, raw)


def _write_candidate(candidate: Path, payload: bytes) -> None:
    candidate.write_bytes(payload)


def _publish_candidate(candidate: Path, final: Path) -> None:
    os.link(candidate, final)  # exclusive, atomic publication; never replace an existing record


def run(input_path: Path | str, output_dir: Path | str) -> Path:
    """Reserve a new run directory, verify the candidate, then publish once."""
    try:
        input_bytes = Path(input_path).read_bytes()
        planned = build_record(input_bytes)
        payload = (json.dumps(planned, ensure_ascii=False, allow_nan=False,
                              sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")
        output = Path(output_dir)
        output.parent.mkdir(parents=True, exist_ok=True)
        output.mkdir(exist_ok=False)
        fd, name = tempfile.mkstemp(prefix=".record-", suffix=".tmp", dir=output)
        os.close(fd)
        candidate = Path(name)
        try:
            _write_candidate(candidate, payload)
            _readback_candidate(candidate, input_bytes, planned)
            final = output / "record.json"
            _publish_candidate(candidate, final)
        finally:
            try:
                candidate.unlink(missing_ok=True)
            except OSError:
                # Publication may already have succeeded; cleanup must not reverse success.
                pass
        return final
    except (OSError, TypeError, ValueError, OverflowError) as exc:
        raise H01Error("unable to save verified record") from exc


def verify(input_path: Path | str, record_path: Path | str) -> None:
    """Read both originals anew and independently recalculate from input."""
    try:
        input_bytes = Path(input_path).read_bytes()
        record_bytes = Path(record_path).read_bytes()
    except OSError as exc:
        raise H01Error("unable to read verification input") from exc
    _verify_bytes(input_bytes, record_bytes)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="H01-S1 synthetic market experience research")
    sub = parser.add_subparsers(dest="command", required=True)
    run_parser = sub.add_parser("run", help="build and save a new record")
    run_parser.add_argument("--input", required=True)
    run_parser.add_argument("--output-dir", required=True)
    verify_parser = sub.add_parser("verify", help="recompute from original input")
    verify_parser.add_argument("--input", required=True)
    verify_parser.add_argument("--record", required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "run":
            path = run(args.input, args.output_dir)
            print("H01-S1 record saved and verified: " + str(path))
        else:
            verify(args.input, args.record)
            print("H01-S1 independent recalculation: PASS")
        return 0
    except H01Error as exc:
        print("H01-S1 failed: " + str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
