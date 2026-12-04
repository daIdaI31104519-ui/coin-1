"""H01-S1 acceptance tests against formal specification v0.1 (A01-A20)."""
from __future__ import annotations

import copy
import hashlib
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from datetime import datetime, timedelta, timezone

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))
import h01_stage1 as h01

START = datetime(2026, 1, 1, tzinfo=timezone.utc)
FIXTURE = Path(__file__).parent / "fixtures" / "h01_synthetic_1m.json"


def stamp(minutes: int) -> str:
    return (START + timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")


def sample(hours: int = 2, close: int | float = 100) -> dict:
    end = hours * 60
    return {
        "schema_version": "h01-input-v0.1", "source_kind": "synthetic",
        "source_id": "h01-artificial-fixture", "dataset_id": "h01-generated",
        "symbol": "SYNTH-BTC", "instrument_kind": "synthetic-spot",
        "quote_currency": "USDT", "timeframe_minutes": 1,
        "research_start_at": stamp(0), "research_end_at": stamp(end),
        "bars": [{"start_at": stamp(m), "close": close, "confirmed": True}
                 for m in range(-5, end)],
    }


def encode(value: dict) -> bytes:
    return (json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")) + "\n").encode("utf-8")


def record(value: dict) -> dict:
    return h01.build_record(encode(value), recorded_at="2026-01-02T00:00:00Z")


def bar(data: dict, minute: int) -> dict:
    return next(b for b in data["bars"] if b["start_at"] == stamp(minute))


def remove_bar(data: dict, minute: int) -> None:
    data["bars"] = [b for b in data["bars"] if b["start_at"] != stamp(minute)]


def price_at(result: dict, minute: int) -> dict:
    return next(p for p in result["prices"] if p["end_at"] == stamp(minute))


class H01AcceptanceTests(unittest.TestCase):
    def test_a01_constant_prices_are_exact_zero(self):
        r = record(sample())
        e = r["experiences"][0]
        self.assertEqual((e["x"], e["y"]), (0.0, 0.0))
        self.assertTrue(e["pair_valid"])
        self.assertEqual(h01.realized_volatility([100] * 13), 0.0)

    def test_a02_independent_numerical_expectations(self):
        cases = [
            ([100 * 2**i for i in range(13)], 2.4011322677058873),
            ([100, 200, 100] + [100] * 10, 0.9802581434685472),
            ([1e-300, 1e300] + [1e300] * 11, 1381.5510557964276),
        ]
        for values, expected in cases:
            with self.subTest(expected=expected):
                self.assertTrue(math.isclose(h01.realized_volatility(values), expected, rel_tol=1e-9, abs_tol=1e-12))
        near = h01.realized_volatility([100, 100.000000000001] + [100.000000000001] * 11)
        self.assertGreater(near, 0)
        self.assertTrue(math.isclose(near, (100.000000000001 - 100) / 100, rel_tol=1e-9))

    def test_a03_five_bars_and_final_close_not_average(self):
        d = sample()
        bar(d, 4)["close"] = 200
        self.assertEqual(price_at(record(d), 5)["price"], 200)
        remove_bar(d, 2)
        p = price_at(record(d), 5)
        self.assertEqual((p["status"], p["price"]), ("invalid", None))
        self.assertIn({"code": "MISSING_BAR", "bar_start_at": stamp(2)}, p["reasons"])

    def test_a04_125_bars_25_prices_one_experience(self):
        r = h01.build_record(FIXTURE.read_bytes(), recorded_at="2026-01-02T00:00:00Z")
        s = r["summary"]
        self.assertEqual((s["input_bar_count"], s["price_count"], s["candidate_count"]), (125, 25, 1))
        self.assertEqual((r["prices"][0]["end_at"], r["prices"][-1]["end_at"]), (stamp(0), stamp(120)))
        self.assertEqual(r["experiences"][0]["observation_at"], stamp(60))

    def test_a05_245_bars_49_prices_and_adjacent_boundary(self):
        d = sample(4)
        r = record(d)
        self.assertEqual((len(r["prices"]), len(r["experiences"])), (49, 2))
        self.assertEqual([e["observation_at"] for e in r["experiences"]], [stamp(60), stamp(180)])
        remove_bar(d, 119)
        e0, e1 = record(d)["experiences"]
        self.assertEqual([e0["x_status"], e0["y_status"], e1["x_status"], e1["y_status"]],
                         ["valid", "invalid", "invalid", "valid"])

    def test_a06_future_changes_do_not_change_x_and_boundary(self):
        d = sample()
        bar(d, 29)["close"] = 110
        base_x = {k: record(d)["experiences"][0][k] for k in ("x", "x_status", "x_reasons")}
        changes = []
        changed = copy.deepcopy(d); bar(changed, 61)["close"] = 900; changes.append(changed)
        changed = copy.deepcopy(d); remove_bar(changed, 61); changes.append(changed)
        changed = copy.deepcopy(d); bar(changed, 61)["confirmed"] = False; changes.append(changed)
        changed = copy.deepcopy(d); bar(changed, 61)["close"] = -5; changes.append(changed)
        changed = copy.deepcopy(d); changed["bars"].append({"start_at": stamp(61), "close": 900, "confirmed": True}); changes.append(changed)
        for i, changed in enumerate(changes):
            with self.subTest(future_case=i):
                e = record(changed)["experiences"][0]
                self.assertEqual({k: e[k] for k in base_x}, base_x)
        changed = copy.deepcopy(d); bar(changed, 60)["close"] = 900
        self.assertEqual({k: record(changed)["experiences"][0][k] for k in base_x}, base_x)
        changed = copy.deepcopy(d); bar(changed, 59)["close"] = 900
        self.assertNotEqual(record(changed)["experiences"][0]["x"], base_x["x"])

    def test_a07_x_missing_keeps_y(self):
        d = sample(); remove_bar(d, 10)
        e = record(d)["experiences"][0]
        self.assertEqual((e["x_status"], e["x"], e["y_status"], e["y"]), ("invalid", None, "valid", 0.0))
        self.assertEqual(e["x_reasons"][0]["code"], "MISSING_BAR")

    def test_a08_y_missing_keeps_x(self):
        d = sample(); remove_bar(d, 70)
        e = record(d)["experiences"][0]
        self.assertEqual((e["x_status"], e["x"], e["y_status"], e["y"]), ("valid", 0.0, "invalid", None))

    def test_a09_shared_observation_price_invalidates_both(self):
        d = sample(); remove_bar(d, 59)
        e = record(d)["experiences"][0]
        self.assertEqual((e["x_status"], e["y_status"], e["pair_valid"]), ("invalid", "invalid", False))
        self.assertEqual(e["x_reasons"], e["y_reasons"])
        self.assertEqual(e["x_reasons"][0]["price_end_at"], stamp(60))

    def test_a10_missing_bar_is_not_filled(self):
        d = sample(); remove_bar(d, -2)
        p = price_at(record(d), 0)
        self.assertEqual((p["status"], p["price"]), ("invalid", None))
        self.assertEqual(p["reasons"], [{"code": "MISSING_BAR", "bar_start_at": stamp(-2)}])

    def test_a11_identical_and_conflicting_duplicates(self):
        d = sample(); d["bars"].append(copy.deepcopy(bar(d, 9)))
        r = record(d)
        self.assertEqual(r["warnings"], [{"code": "IDENTICAL_DUPLICATE", "bar_start_at": stamp(9), "extra_rows": 1}])
        self.assertEqual(price_at(r, 10)["status"], "valid")
        d["bars"][-1]["close"] = 101
        r = record(d)
        self.assertEqual(price_at(r, 10)["status"], "invalid")
        self.assertIn("CONFLICTING_DUPLICATE", [x["code"] for x in price_at(r, 10)["reasons"]])
        self.assertEqual(r["warnings"], [])
        d["bars"].reverse()
        self.assertEqual(record(d)["prices"], r["prices"])
        d = sample(); bar(d, 9)["confirmed"] = False; d["bars"].append(copy.deepcopy(bar(d, 9)))
        r = record(d)
        self.assertEqual(price_at(r, 10)["status"], "invalid")
        self.assertEqual(r["warnings"][0]["code"], "IDENTICAL_DUPLICATE")
        d = sample(); d["bars"].append({"start_at": stamp(9), "close": "bad", "confirmed": True})
        self.assertIn("CONFLICTING_DUPLICATE", [x["code"] for x in price_at(record(d), 10)["reasons"]])

    def test_a12_local_price_and_confirmed_errors(self):
        cases = [
            ("missing_close", lambda b: b.pop("close"), "INVALID_CLOSE"),
            ("zero", lambda b: b.update(close=0), "INVALID_CLOSE"),
            ("negative", lambda b: b.update(close=-1), "INVALID_CLOSE"),
            ("boolean", lambda b: b.update(close=True), "INVALID_CLOSE"),
            ("string", lambda b: b.update(close="100"), "INVALID_CLOSE"),
            ("overflow", lambda b: b.update(close=1e300 * 1e300), "INVALID_CLOSE"),
            ("underflow", lambda b: b.update(close=1e-320), "INVALID_CLOSE"),
            ("missing_confirmed", lambda b: b.pop("confirmed"), "INVALID_CONFIRMED"),
            ("bad_confirmed", lambda b: b.update(confirmed=1), "INVALID_CONFIRMED"),
            ("unconfirmed", lambda b: b.update(confirmed=False), "UNCONFIRMED_BAR"),
        ]
        for name, mutate, code in cases:
            with self.subTest(name=name):
                d = sample(); mutate(bar(d, 9))
                # Infinity cannot be emitted by standards-compliant json.dumps; test large raw literal separately.
                if name == "overflow":
                    raw = encode(sample()).replace(b'"close":100,"confirmed":true}', b'"close":1e500,"confirmed":true}', 1)
                    r = h01.build_record(raw, recorded_at="2026-01-02T00:00:00Z")
                    p = r["prices"][0]
                else:
                    p = price_at(record(d), 10)
                self.assertEqual(p["status"], "invalid")
                self.assertIn(code, [item["code"] for item in p["reasons"]])
        raw = encode(sample()).replace(b'"close":100,"confirmed":true}', b'"close":10000000000000001,"confirmed":true}', 1)
        self.assertIn("INVALID_CLOSE", [x["code"] for x in h01.build_record(raw)["prices"][0]["reasons"]])

    def test_a13_structural_invalidity_stops_entire_run(self):
        bad_values = []
        d = sample(); d.pop("source_id"); bad_values.append(d)
        d = sample(); d["schema_version"] = "unknown"; bad_values.append(d)
        d = sample(); d["source_kind"] = "live"; bad_values.append(d)
        d = sample(); d["timeframe_minutes"] = True; bad_values.append(d)
        d = sample(); d["research_end_at"] = stamp(121); bad_values.append(d)
        d = sample(); d["bars"] = {}; bad_values.append(d)
        d = sample(); bar(d, 1)["start_at"] = "bad"; bad_values.append(d)
        d = sample(); bar(d, 1)["start_at"] = stamp(120); bad_values.append(d)
        d = sample(); bar(d, 1)["extra"] = 1; bad_values.append(d)
        d = sample(); d["extra"] = 1; bad_values.append(d)
        for i, d in enumerate(bad_values):
            with self.subTest(case=i), self.assertRaises(h01.H01Error):
                record(d)
        for raw in (b'{', b'\xff', b'{"a":1,"a":2}', b'{"a":{"x":1,"x":2}}',
                    encode(sample()).replace(b'"close":100', b'"close":NaN', 1),
                    encode(sample()).replace(b'"close":100', b'"close":Infinity', 1)):
            with self.subTest(raw=raw[:30]), self.assertRaises(h01.H01Error):
                h01.build_record(raw)

    def test_a14_valid_price_jump_is_preserved(self):
        d = sample(); bar(d, 9)["close"] = 1e300
        r = record(d)
        self.assertEqual(price_at(r, 10)["price"], 1e300)
        self.assertEqual(price_at(r, 10)["status"], "valid")

    def test_a15_input_order_independent_but_hash_tracks_bytes(self):
        d = sample(); r1 = record(d)
        d["bars"].reverse(); r2 = record(d)
        for key in ("prices", "experiences", "warnings", "summary"):
            self.assertEqual(r1[key], r2[key])
        self.assertNotEqual(r1["input_sha256"], r2["input_sha256"])
        self.assertEqual(r2["input_sha256"], hashlib.sha256(encode(d)).hexdigest())

    def test_a16_empty_and_local_invalid_summary(self):
        d = sample(); d["bars"] = []
        r = record(d)
        self.assertEqual((len(r["prices"]), len(r["experiences"])), (25, 1))
        self.assertEqual(r["summary"]["price_reason_counts"]["MISSING_BAR"], 125)
        self.assertEqual(r["summary"]["both_invalid_count"], 1)
        d = sample(); remove_bar(d, 10)
        s = record(d)["summary"]
        self.assertEqual((s["x_only_count"], s["y_only_count"], s["both_invalid_count"]), (0, 1, 0))

    def test_a17_run_then_separate_process_verify_and_preserve_files(self):
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "new-run"
            cmd = [sys.executable, "-B", str(SRC / "h01_stage1.py")]
            run = subprocess.run(cmd + ["run", "--input", str(FIXTURE), "--output-dir", str(out)], capture_output=True, text=True)
            self.assertEqual(run.returncode, 0, run.stderr)
            saved = out / "record.json"
            self.assertTrue(saved.is_file())
            before = (FIXTURE.read_bytes(), saved.read_bytes())
            verify = subprocess.run(cmd + ["verify", "--input", str(FIXTURE), "--record", str(saved)], capture_output=True, text=True)
            self.assertEqual(verify.returncode, 0, verify.stderr)
            self.assertEqual(before, (FIXTURE.read_bytes(), saved.read_bytes()))

    def test_a18_verify_rejects_changed_values_types_hashes_and_versions(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td); inp = root / "input.json"; inp.write_bytes(encode(sample()))
            base = h01.build_record(inp.read_bytes())
            target = root / "record.json"
            cases = [
                ("bool_count", lambda r: r["summary"].update(price_count=True)),
                ("wrong_price", lambda r: r["prices"][0].update(price=101)),
                ("wrong_x", lambda r: r["experiences"][0].update(x=10)),
                ("zero_to_tiny", lambda r: r["experiences"][0].update(x=1e-14)),
                ("wrong_reason", lambda r: r["prices"][0].update(reasons=[{"code":"MISSING_BAR","bar_start_at":stamp(-5)}])),
                ("wrong_hash", lambda r: r.update(input_sha256="0"*64)),
                ("wrong_code", lambda r: r.update(code_sha256="0"*64)),
                ("wrong_python", lambda r: r.update(python_version="0.0")),
                ("wrong_version", lambda r: r.update(schema_version="other")),
                ("wrong_time", lambda r: r.update(recorded_at="2026-01-01T00:00:00+09:00")),
                ("extra_key", lambda r: r.update(extra=1)),
                ("missing_key", lambda r: r.pop("summary")),
                ("bad_status", lambda r: r["prices"][0].update(status="valid-ish")),
            ]
            for name, mutate in cases:
                with self.subTest(name=name):
                    changed = copy.deepcopy(base); mutate(changed)
                    target.write_bytes(encode(changed))
                    with self.assertRaises(h01.H01Error): h01.verify(inp, target)
            target.write_bytes(encode(base)); inp.write_bytes(encode(sample(close=101)))
            with self.assertRaises(h01.H01Error): h01.verify(inp, target)

    def test_a19_no_overwrite_or_publication_on_precommit_failure(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td); inp = root / "input.json"; inp.write_bytes(encode(sample()))
            out = root / "run"; out.mkdir(); (out / "record.json").write_text("OLD", encoding="utf-8")
            with self.assertRaises(h01.H01Error): h01.run(inp, out)
            self.assertEqual((out / "record.json").read_text(encoding="utf-8"), "OLD")
            for name, patch_target in (("readback", "_readback_candidate"), ("publish", "_publish_candidate")):
                with self.subTest(case=name):
                    new_out = root / name
                    with mock.patch.object(h01, patch_target, side_effect=OSError("injected")):
                        with self.assertRaises(h01.H01Error): h01.run(inp, new_out)
                    self.assertFalse((new_out / "record.json").exists())

    def test_a20_output_contract_and_synthetic_availability(self):
        r = record(sample())
        self.assertEqual(set(r), {"schema_version","research_id","work_id","spec_version","input","input_sha256","code_sha256","python_version","recorded_at","acquired_at","available_at","realtime_availability_verified","parameters","warnings","prices","experiences","summary"})
        self.assertEqual((r["research_id"],r["work_id"],r["spec_version"]), ("H01","H01-S1","0.1"))
        self.assertEqual(r["input"]["source_kind"], "synthetic")
        self.assertIsNone(r["acquired_at"]); self.assertIsNone(r["available_at"])
        self.assertIs(r["realtime_availability_verified"], False)
        self.assertEqual(r["parameters"]["annualized"], False)
        self.assertNotIn("bars", r["input"])
        self.assertEqual(r["code_sha256"], hashlib.sha256((SRC / "h01_stage1.py").read_bytes()).hexdigest())


    def test_a02_integrated_price_series_matches_independent_formula(self):
        d = sample()
        # P(0)..P(60): 100, 200, ..., 409600; each comes from the final minute.
        for i in range(13):
            bar(d, 5 * i - 1)["close"] = 100 * 2**i
        e = record(d)["experiences"][0]
        self.assertTrue(math.isclose(e["x"], 2.4011322677058873, rel_tol=1e-9, abs_tol=1e-12))
        self.assertEqual(e["y_status"], "valid")

    def test_a04_365_bars_73_prices_three_experiences(self):
        r = record(sample(6))
        self.assertEqual((r["summary"]["input_bar_count"], r["summary"]["price_count"],
                          r["summary"]["candidate_count"]), (365, 73, 3))
        self.assertEqual([e["observation_at"] for e in r["experiences"]],
                         [stamp(60), stamp(180), stamp(300)])

    def test_a11_duplicate_numeric_equality_and_precision_failure(self):
        d = sample(); d["bars"].append({"start_at": stamp(9), "close": 100.0, "confirmed": True})
        r = record(d)
        self.assertEqual(price_at(r, 10)["status"], "valid")
        self.assertEqual(r["warnings"][0]["extra_rows"], 1)
        d = sample(close=10000000000000000)
        d["bars"].append({"start_at": stamp(9), "close": 10000000000000001, "confirmed": True})
        r = record(d)
        self.assertEqual(price_at(r, 10)["status"], "invalid")
        self.assertEqual(r["warnings"], [])
        self.assertIn("CONFLICTING_DUPLICATE", [x["code"] for x in price_at(r, 10)["reasons"]])

    def test_a12_multiple_reasons_order_and_counts(self):
        d = sample()
        bar(d, 8).pop("close")
        bar(d, 8).pop("confirmed")
        bar(d, 9)["confirmed"] = False
        p = price_at(record(d), 10)
        self.assertEqual(p["reasons"], [
            {"code": "INVALID_CLOSE", "bar_start_at": stamp(8)},
            {"code": "INVALID_CONFIRMED", "bar_start_at": stamp(8)},
            {"code": "UNCONFIRMED_BAR", "bar_start_at": stamp(9)},
        ])
        counts = record(d)["summary"]["price_reason_counts"]
        self.assertEqual((counts["INVALID_CLOSE"], counts["INVALID_CONFIRMED"], counts["UNCONFIRMED_BAR"]), (1, 1, 1))

    def test_a13_global_invalidity_never_publishes_record(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td); inp = root / "bad.json"
            d = sample(); bar(d, 10)["start_at"] = "2026-01-01T00:10:00+09:00"
            inp.write_bytes(encode(d))
            out = root / "result"
            cmd = [sys.executable, "-B", str(SRC / "h01_stage1.py"), "run",
                   "--input", str(inp), "--output-dir", str(out)]
            result = subprocess.run(cmd, capture_output=True, text=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse((out / "record.json").exists())

    def test_a16_calculation_failure_is_side_specific(self):
        d = sample(); bar(d, 29)["close"] = 200
        with mock.patch.object(h01.math, "log", side_effect=ValueError("injected calculation failure")):
            r = record(d)
        e = r["experiences"][0]
        self.assertEqual((e["x_status"], e["y_status"]), ("invalid", "valid"))
        self.assertEqual(e["x_reasons"], [{"code": "CALCULATION_ERROR", "price_end_at": None, "bar_start_at": None}])
        self.assertEqual(r["summary"]["calculation_error_count"], 1)

    def test_a18_candidate_readback_must_match_planned_exactly(self):
        d = sample(); bar(d, 29)["close"] = 200
        raw = encode(d); planned = h01.build_record(raw)
        changed = copy.deepcopy(planned)
        changed["experiences"][0]["x"] *= (1 + 1e-10)
        self.assertNotEqual(changed["experiences"][0]["x"], planned["experiences"][0]["x"])
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "candidate.tmp"; path.write_bytes(encode(changed))
            with self.assertRaises(h01.H01Error):
                h01._readback_candidate(path, raw, planned)

    def test_a19_write_failure_never_publishes(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td); inp = root / "input.json"; inp.write_bytes(encode(sample()))
            output = root / "run"
            with mock.patch.object(h01, "_write_candidate", side_effect=OSError("injected write failure")):
                with self.assertRaises(h01.H01Error): h01.run(inp, output)
            self.assertFalse((output / "record.json").exists())

    def test_a20_record_rejects_json_duplicate_keys_and_nonstandard_numbers(self):
        raw = encode(sample()); expected = h01.build_record(raw)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td); inp = root / "input.json"; target = root / "record.json"
            inp.write_bytes(raw)
            target.write_bytes(encode(expected).replace(b'"summary":', b'"schema_version":"h01-record-v0.1","summary":', 1))
            with self.assertRaises(h01.H01Error): h01.verify(inp, target)
            target.write_bytes(encode(expected).replace(b'"price":100.0', b'"price":NaN', 1))
            with self.assertRaises(h01.H01Error): h01.verify(inp, target)


    def test_a13_utc_datetime_underflow_is_structural_error(self):
        d = sample(); d["research_start_at"] = "0001-01-01T00:00:00Z"
        d["research_end_at"] = "0001-01-01T02:00:00Z"
        d["bars"] = []
        with self.assertRaises(h01.H01Error): record(d)

    def test_a18_metadata_warning_and_summary_tampering(self):
        d = sample(); d["bars"].append(copy.deepcopy(bar(d, 9)))
        raw = encode(d); base = h01.build_record(raw)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td); inp = root / "input.json"; target = root / "record.json"
            inp.write_bytes(raw)
            cases = [
                lambda r: r["input"].update(dataset_id="forged"),
                lambda r: r["warnings"][0].update(extra_rows=2),
                lambda r: r["summary"].update(identical_duplicate_extra_rows=2),
                lambda r: r["summary"]["price_reason_counts"].update(MISSING_BAR=1),
                lambda r: r["parameters"].update(annualized=0),
                lambda r: r["prices"][0].update(price=True),
            ]
            for mutate in cases:
                with self.subTest(mutation=cases.index(mutate)):
                    changed = copy.deepcopy(base); mutate(changed)
                    target.write_bytes(encode(changed))
                    with self.assertRaises(h01.H01Error): h01.verify(inp, target)

    def test_a19_cleanup_failure_after_publication_is_not_false_failure(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td); inp = root / "input.json"; inp.write_bytes(encode(sample()))
            output = root / "run"
            original = Path.unlink
            def unlink(path, *args, **kwargs):
                if path.name.startswith(".record-"):
                    raise OSError("injected cleanup failure")
                return original(path, *args, **kwargs)
            with mock.patch.object(Path, "unlink", unlink):
                final = h01.run(inp, output)
            self.assertTrue(final.is_file())
            h01.verify(inp, final)
            for leftover in output.glob(".record-*.tmp"):
                leftover.unlink()

    def test_a20_even_hour_boundary_crosses_utc_midnight(self):
        d = sample()
        shift = timedelta(hours=22)
        def shifted(value):
            return (datetime.fromisoformat(value.replace("Z", "+00:00")) + shift).strftime("%Y-%m-%dT%H:%M:%SZ")
        d["research_start_at"] = shifted(d["research_start_at"])
        d["research_end_at"] = shifted(d["research_end_at"])
        for item in d["bars"]: item["start_at"] = shifted(item["start_at"])
        r = record(d)
        self.assertEqual((r["prices"][0]["end_at"], r["prices"][-1]["end_at"]),
                         ("2026-01-01T22:00:00Z", "2026-01-02T00:00:00Z"))
        self.assertEqual(r["experiences"][0]["observation_at"], "2026-01-01T23:00:00Z")


    def test_a18_f01_nonzero_x_y_reject_zero_and_negative_underflow_cli(self):
        d = sample()
        bar(d, 29)["close"] = 100.000000000001
        bar(d, 89)["close"] = 100.000000000001
        raw = encode(d)
        base = h01.build_record(raw)
        for side in ("x", "y"):
            self.assertTrue(math.isclose(base["experiences"][0][side],
                                         1.4068028429806554e-14, rel_tol=1e-9))
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            inp = root / "input.json"
            target = root / "record.json"
            inp.write_bytes(raw)
            original = encode(base)
            cmd = [sys.executable, "-B", str(SRC / "h01_stage1.py"), "verify",
                   "--input", str(inp), "--record", str(target)]
            for side in ("x", "y"):
                for replacement in ("0", "-1e-400"):
                    with self.subTest(side=side, replacement=replacement):
                        old = f'"{side}":{base["experiences"][0][side]}'.encode("ascii")
                        self.assertIn(old, original)
                        target.write_bytes(original.replace(old, f'"{side}":{replacement}'.encode("ascii"), 1))
                        result = subprocess.run(cmd, capture_output=True, text=True)
                        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                        self.assertEqual(result.stdout, "")
                        self.assertIn("failed", result.stderr)
            self.assertEqual(inp.read_bytes(), raw)

    def test_a20_f02_year_0002_prices_experiences_reasons_and_verify(self):
        d = sample()
        d["research_start_at"] = "0002-01-01T00:00:00Z"
        d["research_end_at"] = "0002-01-01T02:00:00Z"
        d["bars"] = []
        raw = encode(d)
        result = h01.build_record(raw)
        self.assertEqual(result["prices"][0]["end_at"], "0002-01-01T00:00:00Z")
        self.assertEqual(result["prices"][-1]["end_at"], "0002-01-01T02:00:00Z")
        self.assertEqual(result["prices"][0]["reasons"][0]["bar_start_at"],
                         "0001-12-31T23:55:00Z")
        experience = result["experiences"][0]
        self.assertEqual((experience["observation_start_at"], experience["observation_at"],
                          experience["evaluation_end_at"]),
                         ("0002-01-01T00:00:00Z", "0002-01-01T01:00:00Z",
                          "0002-01-01T02:00:00Z"))
        self.assertEqual(experience["x_reasons"][0]["price_end_at"],
                         "0002-01-01T00:00:00Z")
        with tempfile.TemporaryDirectory() as td:
            root = Path(td); inp = root / "input.json"; inp.write_bytes(raw)
            saved = h01.run(inp, root / "new")
            before = (inp.read_bytes(), saved.read_bytes())
            cli = subprocess.run([sys.executable, "-B", str(SRC / "h01_stage1.py"),
                                  "verify", "--input", str(inp), "--record", str(saved)],
                                 capture_output=True, text=True)
            self.assertEqual(cli.returncode, 0, cli.stderr)
            self.assertEqual(before, (inp.read_bytes(), saved.read_bytes()))
            tampered = json.loads(saved.read_text(encoding="utf-8"))
            tampered["prices"][0]["end_at"] = "2-01-01T00:00:00Z"
            saved.write_bytes(encode(tampered))
            with self.assertRaises(h01.H01Error): h01.verify(inp, saved)

    def test_a20_f02_year_padding_does_not_depend_on_strftime(self):
        class UnpaddedStrftime(datetime):
            def strftime(self, _format):
                return "2-01-01T00:00:00Z"
        value = UnpaddedStrftime(2, 1, 1, tzinfo=timezone.utc)
        self.assertEqual(h01._stamp(value), "0002-01-01T00:00:00Z")


if __name__ == "__main__":
    unittest.main()
