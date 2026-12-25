"""Adversarial pytest suite for cost JSON validation, NEW_SPEND, and HTML escaping."""

from __future__ import annotations

import json
import sys
from decimal import Decimal
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from cost_processing import (  # noqa: E402
    EXIT_INVALID_INPUT,
    EXIT_OK,
    EXIT_WARNING,
    CostState,
    evaluate_cost_json,
    parse_cost_payload,
    percent_change,
    process_cost_payload,
)


def valid_payload(**overrides):
    payload = {
        "usage_date": "2026-12-24",
        "currency": "USD",
        "total_cost": "12.34",
        "previous_total": "10.00",
        "costs_by_service": [
            {"service_name": "Storage", "cost": "12.34", "currency": "USD"},
        ],
    }
    payload.update(overrides)
    return payload


MALFORMED_JSON = [
    "",
    "{",
    "}",
    "[",
    "not-json",
    "{'usage_date': '2026-12-24'}",
    '{"usage_date": "2026-12-24",}',
    '{"usage_date": "2026-12-24"',
    "<script>alert(1)</script>",
    '{"total_cost": NaN}',
    '{"total_cost": Infinity}',
    "null extra",
]


@pytest.mark.parametrize("raw", MALFORMED_JSON)
def test_malformed_json_returns_exit_code_3(raw):
    exit_code, html, result = evaluate_cost_json(raw)
    assert exit_code == EXIT_INVALID_INPUT
    assert result is None
    assert "INVALID_INPUT" in html


@pytest.mark.parametrize(
    "field",
    ["usage_date", "currency", "total_cost", "previous_total", "costs_by_service"],
)
def test_missing_top_level_fields_return_exit_code_3(field):
    payload = valid_payload()
    del payload[field]
    exit_code, html, result = evaluate_cost_json(payload)
    assert exit_code == EXIT_INVALID_INPUT
    assert result is None
    assert "INVALID_INPUT" in html

    exit_code, html, result = evaluate_cost_json(json.dumps(payload))
    assert exit_code == EXIT_INVALID_INPUT
    assert result is None
    assert "INVALID_INPUT" in html


@pytest.mark.parametrize("field", ["service_name", "cost", "currency"])
def test_missing_service_fields_return_exit_code_3(field):
    row = {"service_name": "Storage", "cost": "1.00", "currency": "USD"}
    del row[field]
    exit_code, _html, result = evaluate_cost_json(valid_payload(costs_by_service=[row], total_cost="1.00"))
    assert exit_code == EXIT_INVALID_INPUT
    assert result is None


@pytest.mark.parametrize(
    "payload",
    [
        None,
        [],
        "[]",
        12,
        {"usage_date": "2026-12-24"},
    ],
)
def test_non_object_or_incomplete_payloads_return_exit_code_3(payload):
    if payload is None:
        exit_code, _html, result = evaluate_cost_json("null")
    else:
        exit_code, _html, result = evaluate_cost_json(payload)
    assert exit_code == EXIT_INVALID_INPUT
    assert result is None


@pytest.mark.parametrize(
    "overrides",
    [
        {"total_cost": -0.01},
        {"total_cost": "-0.01"},
        {"total_cost": "-1"},
        {"previous_total": -5},
        {"previous_total": "-5.00"},
        {
            "costs_by_service": [
                {"service_name": "Storage", "cost": -3, "currency": "USD"},
            ]
        },
        {
            "costs_by_service": [
                {"service_name": "Storage", "cost": "-3.00", "currency": "USD"},
            ]
        },
    ],
)
def test_negative_costs_are_rejected(overrides):
    exit_code, html, result = evaluate_cost_json(valid_payload(**overrides))
    assert exit_code == EXIT_INVALID_INPUT
    assert result is None
    assert "INVALID_INPUT" in html


@pytest.mark.parametrize(
    "total_cost, previous_total, service_cost",
    [
        ("12.34", "10.00", "12.34"),
        ("0", "1.00", "0"),
        (" 8.50 ", " 4.25 ", " 8.50 "),
        ("1e1", "5", "10"),
    ],
)
def test_numeric_string_costs_are_accepted(total_cost, previous_total, service_cost):
    payload = valid_payload(
        total_cost=total_cost,
        previous_total=previous_total,
        costs_by_service=[{"service_name": "Storage", "cost": service_cost, "currency": "USD"}],
    )
    parsed = parse_cost_payload(payload)
    assert isinstance(parsed.total_cost, Decimal)
    assert isinstance(parsed.previous_total, Decimal)
    assert isinstance(parsed.costs_by_service[0].cost, Decimal)

    exit_code, html, result = evaluate_cost_json(json.dumps(payload))
    assert result is not None
    assert exit_code in {EXIT_OK, EXIT_WARNING, 2}
    assert result.total_cost == parsed.total_cost
    assert str(result.total_cost) in html or format(result.total_cost, "f") in html


@pytest.mark.parametrize(
    "bad_cost",
    [
        "abc",
        "12.34.56",
        "12,34",
        "$12.34",
        "NaN",
        "nan",
        "Infinity",
        "-Infinity",
        "",
        "   ",
        "1; DROP TABLE costs",
        "<script>alert(1)</script>",
    ],
)
def test_non_numeric_string_costs_are_rejected(bad_cost):
    exit_code, _html, result = evaluate_cost_json(valid_payload(total_cost=bad_cost))
    assert exit_code == EXIT_INVALID_INPUT
    assert result is None

    exit_code, _html, result = evaluate_cost_json(
        valid_payload(
            costs_by_service=[{"service_name": "Storage", "cost": bad_cost, "currency": "USD"}]
        )
    )
    assert exit_code == EXIT_INVALID_INPUT
    assert result is None


def test_zero_previous_baseline_emits_new_spend_without_zero_division():
    try:
        change = percent_change(Decimal("8.50"), Decimal("0"))
    except ZeroDivisionError as exc:
        pytest.fail(f"zero previous baseline raised ZeroDivisionError: {exc}")

    assert change is None

    payload = valid_payload(
        total_cost="8.50",
        previous_total="0",
        costs_by_service=[{"service_name": "Storage", "cost": "8.50", "currency": "USD"}],
    )
    result = process_cost_payload(parse_cost_payload(payload))
    assert result.state == CostState.NEW_SPEND
    assert result.state.value == "NEW_SPEND"
    assert result.percent_change is None
    assert result.exit_code == EXIT_WARNING

    exit_code, html, evaluated = evaluate_cost_json(payload)
    assert evaluated is not None
    assert evaluated.state.value == "NEW_SPEND"
    assert exit_code == EXIT_WARNING
    assert "NEW_SPEND" in html


def test_zero_previous_and_zero_current_still_new_spend():
    payload = valid_payload(total_cost="0", previous_total="0.00", costs_by_service=[])
    exit_code, html, result = evaluate_cost_json(payload)
    assert result is not None
    assert result.state.value == "NEW_SPEND"
    assert result.percent_change is None
    assert exit_code == EXIT_WARNING
    assert "NEW_SPEND" in html


def test_xss_service_name_is_escaped_in_html():
    attack = "<script>alert(1)</script>"
    payload = valid_payload(
        total_cost="1.00",
        costs_by_service=[{"service_name": attack, "cost": "1.00", "currency": "USD"}],
    )
    exit_code, html, result = evaluate_cost_json(payload)
    assert result is not None
    assert exit_code == EXIT_OK
    assert attack not in html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html
    assert "<script>" not in html
    assert "</script>" not in html


@pytest.mark.parametrize(
    "attack",
    [
        "<script>alert(1)</script>",
        "\"><img src=x onerror=alert(1)>",
        "</td><script>alert(1)</script>",
        "Storage&svc",
    ],
)
def test_html_escapes_adversarial_service_names(attack):
    payload = valid_payload(
        total_cost="1.00",
        costs_by_service=[{"service_name": attack, "cost": "1.00", "currency": "USD"}],
    )
    _exit_code, html, result = evaluate_cost_json(payload)
    assert result is not None
    assert attack not in html
    assert "<script>alert(1)</script>" not in html
