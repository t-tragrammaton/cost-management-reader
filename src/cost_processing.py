"""Strict cost JSON validation, Decimal billing math, and HTML reporting.

Incoming payloads are validated with pydantic. Billing math uses
``decimal.Decimal`` only. Invalid input maps to exit code 3.
"""

from __future__ import annotations

import json
import math
import sys
from decimal import Decimal, InvalidOperation
from enum import Enum
from html import escape
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

ALERT_THRESHOLD = Decimal("50")
ZERO = Decimal("0")
HUNDRED = Decimal("100")

EXIT_OK = 0
EXIT_WARNING = 1
EXIT_CRITICAL = 2
EXIT_INVALID_INPUT = 3

_NAN_OR_INF = {
    "nan",
    "+nan",
    "-nan",
    "inf",
    "+inf",
    "-inf",
    "infinity",
    "+infinity",
    "-infinity",
}


class CostState(str, Enum):
    OK = "OK"
    WARNING = "WARNING"
    CRITICAL = "CRITICAL"
    NEW_SPEND = "NEW_SPEND"
    INVALID_INPUT = "INVALID_INPUT"


class InvalidCostInput(ValueError):
    """Raised when incoming cost JSON fails strict validation."""


def parse_cost_amount(value: Any) -> Decimal:
    """Parse a billing amount as Decimal. Reject NaN, infinities, and negatives."""
    if value is None:
        raise ValueError("cost is required")
    if isinstance(value, bool):
        raise ValueError("cost must be a number")
    if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
        raise ValueError("cost must be a finite number")
    if isinstance(value, Decimal) and (value.is_nan() or value.is_infinite()):
        raise ValueError("cost must be a finite number")

    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            raise ValueError("cost is required")
        if stripped.lower() in _NAN_OR_INF:
            raise ValueError("cost must be a finite number")
        try:
            parsed = Decimal(stripped)
        except InvalidOperation as exc:
            raise ValueError("cost must be a number") from exc
    elif isinstance(value, Decimal):
        parsed = value
    elif isinstance(value, int):
        parsed = Decimal(value)
    elif isinstance(value, float):
        parsed = Decimal(str(value))
    else:
        raise ValueError("cost must be a number")

    if parsed.is_nan() or parsed.is_infinite():
        raise ValueError("cost must be a finite number")
    if parsed < ZERO:
        raise ValueError("cost must not be negative")
    return parsed


def normalize_currency(value: Any) -> str:
    if value is None:
        raise ValueError("currency is required")
    if not isinstance(value, str):
        raise ValueError("currency must be a string")
    currency = value.strip().upper()
    if not currency:
        raise ValueError("currency is required")
    return currency


class ServiceCost(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    service_name: str = Field(min_length=1)
    cost: Decimal
    currency: str = Field(min_length=1)

    @field_validator("cost", mode="before")
    @classmethod
    def _validate_cost(cls, value: Any) -> Decimal:
        return parse_cost_amount(value)

    @field_validator("currency", mode="before")
    @classmethod
    def _validate_currency(cls, value: Any) -> str:
        return normalize_currency(value)


class CostPayload(BaseModel):
    """Strict schema for one day's cost snapshot plus the previous baseline."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    usage_date: str = Field(min_length=1)
    currency: str = Field(min_length=1)
    total_cost: Decimal
    previous_total: Decimal
    costs_by_service: list[ServiceCost]

    @field_validator("currency", mode="before")
    @classmethod
    def _validate_currency(cls, value: Any) -> str:
        return normalize_currency(value)

    @field_validator("total_cost", "previous_total", mode="before")
    @classmethod
    def _validate_totals(cls, value: Any) -> Decimal:
        return parse_cost_amount(value)

    @model_validator(mode="after")
    def _reject_mixed_currencies(self) -> CostPayload:
        for row in self.costs_by_service:
            if row.currency != self.currency:
                raise ValueError(
                    f"mixed currencies are not allowed: payload is {self.currency}, "
                    f"{row.service_name} is {row.currency}"
                )
        return self


class CostProcessResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    usage_date: str
    currency: str
    total_cost: Decimal
    previous_total: Decimal
    service_sum: Decimal
    percent_change: Decimal | None
    state: CostState
    severity: CostState
    exit_code: int
    costs_by_service: list[ServiceCost]


def sum_costs(amounts: list[Decimal]) -> Decimal:
    total = ZERO
    for amount in amounts:
        total += amount
    return total


def percent_change(current: Decimal, previous: Decimal) -> Decimal | None:
    """Return percent change, or None when previous spend is zero (NEW_SPEND)."""
    if previous == ZERO:
        return None
    return ((current - previous) / previous) * HUNDRED


def process_cost_payload(payload: CostPayload) -> CostProcessResult:
    service_sum = sum_costs([row.cost for row in payload.costs_by_service])
    change = percent_change(payload.total_cost, payload.previous_total)

    if payload.previous_total == ZERO:
        state = CostState.NEW_SPEND
    else:
        state = CostState.OK

    if payload.total_cost > ALERT_THRESHOLD:
        severity = CostState.CRITICAL
        exit_code = EXIT_CRITICAL
    elif state == CostState.NEW_SPEND:
        severity = CostState.WARNING
        exit_code = EXIT_WARNING
    else:
        severity = CostState.OK
        exit_code = EXIT_OK

    return CostProcessResult(
        usage_date=payload.usage_date,
        currency=payload.currency,
        total_cost=payload.total_cost,
        previous_total=payload.previous_total,
        service_sum=service_sum,
        percent_change=change,
        state=state,
        severity=severity,
        exit_code=exit_code,
        costs_by_service=list(payload.costs_by_service),
    )


def parse_cost_payload(data: Any) -> CostPayload:
    try:
        return CostPayload.model_validate(data)
    except ValidationError as exc:
        raise InvalidCostInput(str(exc)) from exc


def _reject_json_constant(name: str) -> None:
    raise InvalidCostInput(f"invalid JSON constant {name}")


def load_cost_json(raw: str | bytes) -> Any:
    try:
        return json.loads(raw, parse_constant=_reject_json_constant)
    except json.JSONDecodeError as exc:
        raise InvalidCostInput("invalid JSON") from exc


def payload_from_query(
    usage_date: str,
    currency: str,
    total_cost: Decimal,
    previous_total: Decimal,
    cost_by_service: dict[str, Decimal],
    service_currencies: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Build the strict JSON object the validator expects from query results."""
    payload_currency = currency.strip() or "Unknown"
    rows = []
    for service_name, amount in sorted(cost_by_service.items()):
        row_currency = payload_currency
        if service_currencies and service_name in service_currencies:
            row_currency = service_currencies[service_name] or payload_currency
        rows.append(
            {
                "service_name": service_name,
                "cost": format(amount, "f"),
                "currency": row_currency,
            }
        )
    return {
        "usage_date": usage_date,
        "currency": payload_currency,
        "total_cost": format(total_cost, "f"),
        "previous_total": format(previous_total, "f"),
        "costs_by_service": rows,
    }


def render_html_report(result: CostProcessResult) -> str:
    """Render an HTML summary. Every interpolated value is escaped."""
    change_text = "NEW_SPEND" if result.percent_change is None else f"{format(result.percent_change, 'f')}%"
    rows = []
    for row in result.costs_by_service:
        rows.append(
            "<tr>"
            f"<td>{escape(row.service_name, quote=True)}</td>"
            f"<td>{escape(format(row.cost, 'f'), quote=True)}</td>"
            f"<td>{escape(row.currency, quote=True)}</td>"
            "</tr>"
        )
    body_rows = "\n".join(rows) if rows else "<tr><td colspan=\"3\">None</td></tr>"
    return (
        "<!DOCTYPE html>\n"
        "<html lang=\"en\">\n"
        "<head><meta charset=\"utf-8\"><title>Cost report</title></head>\n"
        "<body>\n"
        f"<h1>Cost report for {escape(result.usage_date, quote=True)}</h1>\n"
        "<ul>\n"
        f"<li>State: {escape(result.state.value, quote=True)}</li>\n"
        f"<li>Severity: {escape(result.severity.value, quote=True)}</li>\n"
        f"<li>Exit code: {escape(str(result.exit_code), quote=True)}</li>\n"
        f"<li>Currency: {escape(result.currency, quote=True)}</li>\n"
        f"<li>Total cost: {escape(format(result.total_cost, 'f'), quote=True)}</li>\n"
        f"<li>Previous total: {escape(format(result.previous_total, 'f'), quote=True)}</li>\n"
        f"<li>Service sum: {escape(format(result.service_sum, 'f'), quote=True)}</li>\n"
        f"<li>Change: {escape(change_text, quote=True)}</li>\n"
        "</ul>\n"
        "<table>\n"
        "<thead><tr><th>Service</th><th>Cost</th><th>Currency</th></tr></thead>\n"
        f"<tbody>\n{body_rows}\n</tbody>\n"
        "</table>\n"
        "</body>\n"
        "</html>\n"
    )


def render_invalid_html(message: str) -> str:
    return (
        "<!DOCTYPE html>\n"
        "<html lang=\"en\">\n"
        "<head><meta charset=\"utf-8\"><title>Invalid cost input</title></head>\n"
        "<body>\n"
        "<h1>INVALID_INPUT</h1>\n"
        f"<p>{escape(message, quote=True)}</p>\n"
        "</body>\n"
        "</html>\n"
    )


def evaluate_cost_json(raw: str | bytes | dict[str, Any]) -> tuple[int, str, CostProcessResult | None]:
    try:
        data = load_cost_json(raw) if isinstance(raw, (str, bytes)) else raw
        payload = parse_cost_payload(data)
        result = process_cost_payload(payload)
        return result.exit_code, render_html_report(result), result
    except InvalidCostInput as exc:
        return EXIT_INVALID_INPUT, render_invalid_html(str(exc)), None


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 1:
        sys.stderr.write("usage: python cost_processing.py <cost.json>\n")
        return EXIT_INVALID_INPUT
    path = Path(args[0])
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        sys.stdout.write(render_invalid_html(str(exc)))
        return EXIT_INVALID_INPUT
    exit_code, html, _result = evaluate_cost_json(raw)
    sys.stdout.write(html)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
