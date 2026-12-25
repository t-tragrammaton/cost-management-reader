"""Daily Azure Cost Management collector for Application Insights.

Queries yesterday's subscription cost with a managed identity, then publishes
DailyTotalCost and CostByService as Application Insights custom metrics.
Incoming query results are validated with pydantic and processed with Decimal.
"""

from __future__ import annotations

import logging
import math
import os
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

import azure.functions as func
from azure.core.exceptions import HttpResponseError
from azure.identity import DefaultAzureCredential
from azure.mgmt.costmanagement import CostManagementClient
from azure.mgmt.costmanagement.models import (
    QueryAggregation,
    QueryDataset,
    QueryDefinition,
    QueryGrouping,
    QueryTimePeriod,
)
from azure.monitor.opentelemetry.exporter import AzureMonitorMetricExporter
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
from opentelemetry.sdk.resources import Resource

from cost_processing import (
    InvalidCostInput,
    parse_cost_amount,
    parse_cost_payload,
    payload_from_query,
    process_cost_payload,
)

app = func.FunctionApp()
logger = logging.getLogger(__name__)

METRIC_DAILY_TOTAL = "DailyTotalCost"
METRIC_COST_BY_SERVICE = "CostByService"
COST_QUERY_MAX_ATTEMPTS = 4
ZERO = Decimal("0")


def _utc_yesterday_window(now: datetime | None = None) -> tuple[datetime, datetime, str]:
    """Return [yesterday 00:00Z, today 00:00Z) and the yesterday date label."""
    current = now or datetime.now(timezone.utc)
    today_start = datetime(current.year, current.month, current.day, tzinfo=timezone.utc)
    yesterday_start = today_start - timedelta(days=1)
    return yesterday_start, today_start, yesterday_start.date().isoformat()


def _subscription_scope() -> str:
    subscription_id = os.environ.get("AZURE_SUBSCRIPTION_ID", "").strip()
    if not subscription_id:
        raise RuntimeError(
            "AZURE_SUBSCRIPTION_ID is not set. Wire it from the Bicep deployment "
            "or local.settings.json; do not hardcode a subscription ID in source."
        )
    return f"/subscriptions/{subscription_id}"


def _column_index(columns: list[Any], *names: str) -> int | None:
    lowered = {str(getattr(col, "name", "")).lower(): idx for idx, col in enumerate(columns)}
    for name in names:
        idx = lowered.get(name.lower())
        if idx is not None:
            return idx
    return None


def _decimal_from_api(value: Any) -> Decimal:
    """Convert a Cost Management cell to Decimal without binary float math."""
    if value is None or value == "":
        return ZERO
    if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
        raise InvalidCostInput("Cost Management returned a non-finite cost.")
    try:
        return parse_cost_amount(value if not isinstance(value, float) else str(value))
    except (ValueError, InvalidOperation) as exc:
        raise InvalidCostInput(f"Cost Management returned an invalid cost: {value!r}") from exc


def _query_usage(client: CostManagementClient, scope: str, query: QueryDefinition) -> Any:
    last_error: Exception | None = None
    for attempt in range(1, COST_QUERY_MAX_ATTEMPTS + 1):
        try:
            return client.query.usage(scope, query)
        except HttpResponseError as exc:
            last_error = exc
            status = getattr(exc, "status_code", None)
            if status not in (429, 503) or attempt == COST_QUERY_MAX_ATTEMPTS:
                raise
            retry_after = 15 * attempt
            headers = getattr(exc, "response", None)
            if headers is not None:
                raw = headers.headers.get("x-ms-ratelimit-microsoft.costmanagement-qpu-retry-after") or headers.headers.get(
                    "Retry-After"
                )
                if raw:
                    try:
                        retry_after = max(1, int(float(raw)))
                    except ValueError:
                        pass
            logger.warning(
                "Cost Management query throttled (HTTP %s) on attempt %s/%s; retrying in %ss",
                status,
                attempt,
                COST_QUERY_MAX_ATTEMPTS,
                retry_after,
            )
            time.sleep(retry_after)
    raise RuntimeError("Cost Management query failed") from last_error


def _cost_queries(start: datetime, end: datetime) -> tuple[QueryDefinition, QueryDefinition]:
    time_period = QueryTimePeriod(from_property=start, to=end)
    total_query = QueryDefinition(
        type="ActualCost",
        timeframe="Custom",
        time_period=time_period,
        dataset=QueryDataset(
            granularity="None",
            aggregation={"totalCost": QueryAggregation(name="Cost", function="Sum")},
        ),
    )
    by_service_query = QueryDefinition(
        type="ActualCost",
        timeframe="Custom",
        time_period=time_period,
        dataset=QueryDataset(
            granularity="None",
            aggregation={"totalCost": QueryAggregation(name="Cost", function="Sum")},
            grouping=[QueryGrouping(type="Dimension", name="ServiceName")],
        ),
    )
    return total_query, by_service_query


def _parse_cost_results(total_result: Any, service_result: Any) -> tuple[Decimal, dict[str, Decimal], str, dict[str, str]]:
    total_cost = ZERO
    currency = ""
    if total_result.rows:
        cost_idx = _column_index(total_result.columns, "Cost", "PreTaxCost", "totalCost") or 0
        currency_idx = _column_index(total_result.columns, "Currency")
        total_cost = _decimal_from_api(total_result.rows[0][cost_idx])
        if currency_idx is not None:
            currency = str(total_result.rows[0][currency_idx] or "")

    cost_by_service: dict[str, Decimal] = {}
    service_currencies: dict[str, str] = {}
    if service_result.rows:
        cost_idx = _column_index(service_result.columns, "Cost", "PreTaxCost", "totalCost") or 0
        service_idx = _column_index(service_result.columns, "ServiceName")
        currency_idx = _column_index(service_result.columns, "Currency")
        if service_idx is None:
            raise RuntimeError("Cost Management response did not include a ServiceName column.")
        for row in service_result.rows:
            service_name = str(row[service_idx] or "Unknown")
            amount = _decimal_from_api(row[cost_idx])
            cost_by_service[service_name] = cost_by_service.get(service_name, ZERO) + amount
            if currency_idx is not None:
                row_currency = str(row[currency_idx] or "")
                if row_currency:
                    existing = service_currencies.get(service_name)
                    if existing and existing != row_currency:
                        raise InvalidCostInput(
                            f"mixed currencies are not allowed for service {service_name}"
                        )
                    service_currencies[service_name] = row_currency
                    if not currency:
                        currency = row_currency

    if not cost_by_service and total_cost:
        cost_by_service["Unknown"] = total_cost

    return total_cost, cost_by_service, currency, service_currencies


def query_costs_for_window(
    client: CostManagementClient,
    scope: str,
    start: datetime,
    end: datetime,
) -> tuple[Decimal, dict[str, Decimal], str, dict[str, str]]:
    total_query, by_service_query = _cost_queries(start, end)
    total_result = _query_usage(client, scope, total_query)
    service_result = _query_usage(client, scope, by_service_query)
    return _parse_cost_results(total_result, service_result)


def query_yesterday_costs(
    credential: DefaultAzureCredential,
) -> tuple[Decimal, dict[str, Decimal], str, str, Decimal]:
    """Return (total_cost, cost_by_service, currency, usage_date, previous_total)."""
    yesterday_start, today_start, usage_date = _utc_yesterday_window()
    previous_start = yesterday_start - timedelta(days=1)
    scope = _subscription_scope()
    client = CostManagementClient(credential)

    total_cost, cost_by_service, currency, service_currencies = query_costs_for_window(
        client, scope, yesterday_start, today_start
    )
    previous_total, _previous_by_service, previous_currency, _previous_currencies = query_costs_for_window(
        client, scope, previous_start, yesterday_start
    )
    if currency and previous_currency and currency != previous_currency:
        raise InvalidCostInput(
            f"mixed currencies are not allowed: yesterday is {currency}, previous day is {previous_currency}"
        )

    payload = payload_from_query(
        usage_date=usage_date,
        currency=currency,
        total_cost=total_cost,
        previous_total=previous_total,
        cost_by_service=cost_by_service,
        service_currencies=service_currencies,
    )
    validated = parse_cost_payload(payload)
    return (
        validated.total_cost,
        {row.service_name: row.cost for row in validated.costs_by_service},
        validated.currency,
        validated.usage_date,
        validated.previous_total,
    )


def publish_cost_metrics(
    credential: DefaultAzureCredential,
    total_cost: Decimal,
    cost_by_service: dict[str, Decimal],
    currency: str,
    usage_date: str,
) -> None:
    connection_string = os.environ.get("APPLICATIONINSIGHTS_CONNECTION_STRING", "").strip()
    if not connection_string:
        raise RuntimeError(
            "APPLICATIONINSIGHTS_CONNECTION_STRING is not set. The Function App "
            "settings from Bicep supply this value; it is not a secret credential."
        )

    exporter = AzureMonitorMetricExporter(
        connection_string=connection_string,
        credential=credential,
    )
    reader = PeriodicExportingMetricReader(exporter, export_interval_millis=5000)
    provider = MeterProvider(
        metric_readers=[reader],
        resource=Resource.create({"service.name": "cost-visibility"}),
    )
    meter = provider.get_meter("cost-visibility")
    daily_gauge = meter.create_gauge(METRIC_DAILY_TOTAL, unit="currency", description="Yesterday total subscription cost")
    service_gauge = meter.create_gauge(
        METRIC_COST_BY_SERVICE,
        unit="currency",
        description="Yesterday subscription cost by Azure service",
    )

    common_attrs = {"UsageDate": usage_date, "Currency": currency or "Unknown"}
    # OpenTelemetry gauges accept float; billing math stays in Decimal until this boundary.
    daily_gauge.set(float(total_cost), common_attrs)
    for service_name, amount in sorted(cost_by_service.items()):
        service_gauge.set(float(amount), {**common_attrs, "ServiceName": service_name})

    flushed = provider.force_flush(timeout_millis=30000)
    provider.shutdown()
    if not flushed:
        raise RuntimeError("Timed out flushing cost metrics to Application Insights.")


@app.timer_trigger(schedule="0 0 8 * * *", arg_name="timer", run_on_startup=False, use_monitor=True)
def collect_daily_cost(timer: func.TimerRequest) -> None:
    if timer.past_due:
        logger.warning("Daily cost timer is past due; collecting yesterday's cost anyway.")

    credential = DefaultAzureCredential()
    try:
        total_cost, cost_by_service, currency, usage_date, previous_total = query_yesterday_costs(credential)
        payload = parse_cost_payload(
            payload_from_query(
                usage_date=usage_date,
                currency=currency,
                total_cost=total_cost,
                previous_total=previous_total,
                cost_by_service=cost_by_service,
            )
        )
        result = process_cost_payload(payload)
    except InvalidCostInput:
        logger.exception("Rejected invalid cost input; metrics were not published.")
        raise

    publish_cost_metrics(credential, result.total_cost, cost_by_service, currency, usage_date)

    logger.info(
        "Published %s=%s %s and %s service rows for %s state=%s severity=%s exit_code=%s",
        METRIC_DAILY_TOTAL,
        format(result.total_cost, "f"),
        currency or "currency-unknown",
        len(cost_by_service),
        usage_date,
        result.state.value,
        result.severity.value,
        result.exit_code,
    )
