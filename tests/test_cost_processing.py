"""Tests for strict cost validation, Decimal math, states, exit codes, and HTML escaping."""

from __future__ import annotations

import json
import math
import sys
import unittest
from decimal import Decimal
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

from cost_processing import (  # noqa: E402
    EXIT_CRITICAL,
    EXIT_INVALID_INPUT,
    EXIT_OK,
    EXIT_WARNING,
    CostState,
    evaluate_cost_json,
    parse_cost_payload,
    percent_change,
    process_cost_payload,
    render_html_report,
    sum_costs,
)


def valid_payload(**overrides):
    payload = {
        "usage_date": "2026-12-24",
        "currency": "USD",
        "total_cost": "12.34",
        "previous_total": "10.00",
        "costs_by_service": [
            {"service_name": "Storage", "cost": "5.00", "currency": "USD"},
            {"service_name": "Functions", "cost": "7.34", "currency": "USD"},
        ],
    }
    payload.update(overrides)
    return payload


class RejectionTests(unittest.TestCase):
    def test_rejects_negative_total(self):
        with self.assertRaises(Exception):
            parse_cost_payload(valid_payload(total_cost="-0.01"))
        exit_code, html, result = evaluate_cost_json(valid_payload(total_cost="-1"))
        self.assertEqual(exit_code, EXIT_INVALID_INPUT)
        self.assertIsNone(result)
        self.assertIn("INVALID_INPUT", html)

    def test_rejects_negative_service_cost(self):
        payload = valid_payload(
            costs_by_service=[{"service_name": "Storage", "cost": "-3", "currency": "USD"}]
        )
        exit_code, _html, result = evaluate_cost_json(payload)
        self.assertEqual(exit_code, EXIT_INVALID_INPUT)
        self.assertIsNone(result)

    def test_rejects_nan_string_and_float(self):
        for nan_value in ("NaN", "nan", float("nan"), Decimal("NaN")):
            with self.subTest(nan_value=nan_value):
                exit_code, _html, result = evaluate_cost_json(valid_payload(total_cost=nan_value))
                self.assertEqual(exit_code, EXIT_INVALID_INPUT)
                self.assertIsNone(result)

    def test_rejects_json_nan_constant(self):
        raw = '{"usage_date":"2026-12-24","currency":"USD","total_cost":NaN,"previous_total":"1","costs_by_service":[]}'
        exit_code, _html, result = evaluate_cost_json(raw)
        self.assertEqual(exit_code, EXIT_INVALID_INPUT)
        self.assertIsNone(result)

    def test_rejects_missing_fields(self):
        for field in ("usage_date", "currency", "total_cost", "previous_total", "costs_by_service"):
            payload = valid_payload()
            del payload[field]
            with self.subTest(field=field):
                exit_code, _html, result = evaluate_cost_json(payload)
                self.assertEqual(exit_code, EXIT_INVALID_INPUT)
                self.assertIsNone(result)

    def test_rejects_missing_service_fields(self):
        payload = valid_payload(costs_by_service=[{"service_name": "Storage", "cost": "1.00"}])
        exit_code, _html, result = evaluate_cost_json(payload)
        self.assertEqual(exit_code, EXIT_INVALID_INPUT)
        self.assertIsNone(result)

    def test_rejects_mixed_currencies(self):
        payload = valid_payload(
            costs_by_service=[
                {"service_name": "Storage", "cost": "5.00", "currency": "USD"},
                {"service_name": "Functions", "cost": "7.34", "currency": "EUR"},
            ]
        )
        exit_code, html, result = evaluate_cost_json(payload)
        self.assertEqual(exit_code, EXIT_INVALID_INPUT)
        self.assertIsNone(result)
        self.assertIn("INVALID_INPUT", html)


class DecimalMathTests(unittest.TestCase):
    def test_sum_avoids_float_drift(self):
        self.assertEqual(0.1 + 0.2 == 0.3, False)
        self.assertEqual(sum_costs([Decimal("0.1"), Decimal("0.2")]), Decimal("0.3"))

    def test_percent_change_uses_decimal(self):
        change = percent_change(Decimal("12.34"), Decimal("10.00"))
        self.assertIsInstance(change, Decimal)
        self.assertEqual(change, Decimal("23.4"))

    def test_processed_totals_are_decimal(self):
        result = process_cost_payload(parse_cost_payload(valid_payload()))
        self.assertIsInstance(result.total_cost, Decimal)
        self.assertIsInstance(result.service_sum, Decimal)
        self.assertEqual(result.service_sum, Decimal("12.34"))
        self.assertEqual(result.percent_change, Decimal("23.4"))


class NewSpendTests(unittest.TestCase):
    def test_zero_previous_emits_new_spend_without_dividing(self):
        self.assertIsNone(percent_change(Decimal("8.50"), Decimal("0")))
        payload = valid_payload(total_cost="8.50", previous_total="0", costs_by_service=[])
        result = process_cost_payload(parse_cost_payload(payload))
        self.assertEqual(result.state, CostState.NEW_SPEND)
        self.assertIsNone(result.percent_change)
        self.assertEqual(result.exit_code, EXIT_WARNING)
        html = render_html_report(result)
        self.assertIn("NEW_SPEND", html)
        self.assertNotIn("Division", html)


class ExitCodeTests(unittest.TestCase):
    def test_ok_exit_code(self):
        exit_code, _html, result = evaluate_cost_json(valid_payload())
        self.assertEqual(exit_code, EXIT_OK)
        self.assertEqual(result.severity, CostState.OK)
        self.assertEqual(result.state, CostState.OK)

    def test_warning_exit_code_for_new_spend(self):
        exit_code, _html, result = evaluate_cost_json(
            valid_payload(total_cost="8.50", previous_total="0", costs_by_service=[])
        )
        self.assertEqual(exit_code, EXIT_WARNING)
        self.assertEqual(result.state, CostState.NEW_SPEND)
        self.assertEqual(result.severity, CostState.WARNING)

    def test_critical_exit_code_when_over_threshold(self):
        exit_code, _html, result = evaluate_cost_json(
            valid_payload(total_cost="50.01", previous_total="40.00", costs_by_service=[])
        )
        self.assertEqual(exit_code, EXIT_CRITICAL)
        self.assertEqual(result.severity, CostState.CRITICAL)

    def test_invalid_input_exit_code(self):
        exit_code, _html, result = evaluate_cost_json({"currency": "USD"})
        self.assertEqual(exit_code, EXIT_INVALID_INPUT)
        self.assertIsNone(result)

    def test_critical_outranks_new_spend(self):
        exit_code, _html, result = evaluate_cost_json(
            valid_payload(total_cost="75", previous_total="0", costs_by_service=[])
        )
        self.assertEqual(result.state, CostState.NEW_SPEND)
        self.assertEqual(result.severity, CostState.CRITICAL)
        self.assertEqual(exit_code, EXIT_CRITICAL)


class HtmlEscapingTests(unittest.TestCase):
    def test_escapes_service_name_and_currency_in_html(self):
        payload = valid_payload(
            currency="USD",
            costs_by_service=[
                {
                    "service_name": "<script>alert('xss')</script>",
                    "cost": "1.00",
                    "currency": "USD",
                }
            ],
            total_cost="1.00",
        )
        result = process_cost_payload(parse_cost_payload(payload))
        html = render_html_report(result)
        self.assertNotIn("<script>alert('xss')</script>", html)
        self.assertIn("&lt;script&gt;alert(&#x27;xss&#x27;)&lt;/script&gt;", html)

    def test_invalid_html_escapes_error_text(self):
        exit_code, html, _result = evaluate_cost_json(
            valid_payload(usage_date="<img src=x onerror=alert(1)>")
        )
        # usage_date is present, so this payload is valid; escaping is checked on render.
        self.assertEqual(exit_code, EXIT_OK)
        self.assertNotIn("<img src=x onerror=alert(1)>", html)
        self.assertIn("&lt;img src=x onerror=alert(1)&gt;", html)

        exit_code, html, result = evaluate_cost_json("not-json <script>alert(1)</script>")
        self.assertEqual(exit_code, EXIT_INVALID_INPUT)
        self.assertIsNone(result)
        self.assertNotIn("<script>alert(1)</script>", html)
        self.assertIn("INVALID_INPUT", html)


class JsonRoundTripTests(unittest.TestCase):
    def test_valid_json_string(self):
        exit_code, html, result = evaluate_cost_json(json.dumps(valid_payload()))
        self.assertEqual(exit_code, EXIT_OK)
        self.assertIsNotNone(result)
        self.assertIn("12.34", html)

    def test_math_nan_is_rejected_before_decimal(self):
        self.assertTrue(math.isnan(float("nan")))
        exit_code, _html, result = evaluate_cost_json(valid_payload(previous_total=float("nan")))
        self.assertEqual(exit_code, EXIT_INVALID_INPUT)
        self.assertIsNone(result)


if __name__ == "__main__":
    unittest.main()
