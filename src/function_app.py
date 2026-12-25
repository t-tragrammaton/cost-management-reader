"""Daily Azure Cost Management collector for Application Insights.

Queries yesterday's subscription cost with a managed identity, then publishes
DailyTotalCost and CostByService as Application Insights custom metrics.
"""

from __future__ import annotations

import logging
import os
import time
from datetime import datetime, timedelta, timezone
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

app = func.FunctionApp()
logger = logging.getLogger(__name__)

METRIC_DAILY_TOTAL = "DailyTotalCost"
METRIC_COST_BY_SERVICE = "CostByService"
COST_QUERY_MAX_ATTEMPTS = 4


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


def query_yesterday_costs(credential: DefaultAzureCredential) -> tuple[float, dict[str, float], str, str]:
    """Return (total_cost, cost_by_service, currency, usage_date)."""
    yesterday_start, today_start, usage_date = _utc_yesterday_window()
    scope = _subscription_scope()
    client = CostManagementClient(credential)

    time_period = QueryTimePeriod(from_property=yesterday_start, to=today_start)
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

    total_result = _query_usage(client, scope, total_query)
    service_result = _query_usage(client, scope, by_service_query)

    total_cost = 0.0
    currency = ""
    if total_result.rows:
        cost_idx = _column_index(total_result.columns, "Cost", "PreTaxCost", "totalCost") or 0
        currency_idx = _column_index(total_result.columns, "Currency")
        total_cost = float(total_result.rows[0][cost_idx] or 0)
        if currency_idx is not None:
            currency = str(total_result.rows[0][currency_idx] or "")

    cost_by_service: dict[str, float] = {}
    if service_result.rows:
        cost_idx = _column_index(service_result.columns, "Cost", "PreTaxCost", "totalCost") or 0
        service_idx = _column_index(service_result.columns, "ServiceName")
        currency_idx = _column_index(service_result.columns, "Currency")
        if service_idx is None:
            raise RuntimeError("Cost Management response did not include a ServiceName column.")
        for row in service_result.rows:
            service_name = str(row[service_idx] or "Unknown")
            amount = float(row[cost_idx] or 0)
            cost_by_service[service_name] = cost_by_service.get(service_name, 0.0) + amount
            if not currency and currency_idx is not None:
                currency = str(row[currency_idx] or "")

    if not cost_by_service and total_cost:
        cost_by_service["Unknown"] = total_cost

    return total_cost, cost_by_service, currency, usage_date


def publish_cost_metrics(
    credential: DefaultAzureCredential,
    total_cost: float,
    cost_by_service: dict[str, float],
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
    daily_gauge.set(total_cost, common_attrs)
    for service_name, amount in sorted(cost_by_service.items()):
        service_gauge.set(amount, {**common_attrs, "ServiceName": service_name})

    flushed = provider.force_flush(timeout_millis=30000)
    provider.shutdown()
    if not flushed:
        raise RuntimeError("Timed out flushing cost metrics to Application Insights.")


@app.timer_trigger(schedule="0 0 8 * * *", arg_name="timer", run_on_startup=False, use_monitor=True)
def collect_daily_cost(timer: func.TimerRequest) -> None:
    if timer.past_due:
        logger.warning("Daily cost timer is past due; collecting yesterday's cost anyway.")

    credential = DefaultAzureCredential()
    total_cost, cost_by_service, currency, usage_date = query_yesterday_costs(credential)
    publish_cost_metrics(credential, total_cost, cost_by_service, currency, usage_date)

    logger.info(
        "Published %s=%s %s and %s service rows for %s",
        METRIC_DAILY_TOTAL,
        f"{total_cost:.4f}",
        currency or "currency-unknown",
        len(cost_by_service),
        usage_date,
    )
