# Architecture and Threat Model

Azure Cost Visibility Dashboard. Source only; this repository does not deploy. A Consumption Function App runs `collect_daily_cost` at 08:00, queries Cost Management for yesterday and the previous day, validates the snapshot, and publishes `DailyTotalCost` and `CostByService` to Application Insights. A workbook charts those metrics. A scheduled query fires when `DailyTotalCost` > 50; an Action Group calls a Logic App that emails a mailbox. `src/cost_processing.py` also reads a cost JSON file, writes an HTML report, and exits 0=OK, 1=WARNING, 2=CRITICAL, 3=INVALID_INPUT.

## Trust boundaries

- **Cost Management Query API — trusted Azure source.** The Function reaches it only with its managed identity. Rows are still re-validated before publish.
- **Exported / CLI cost JSON — untrusted input.** Required fields are `usage_date`, `currency`, `total_cost`, `previous_total`, and `costs_by_service`. Malformed JSON, missing fields, NaN, negatives, and mixed currencies exit 3.
- **Application Insights — trusted after AAD ingestion.** Local auth is disabled; publish needs Monitoring Metrics Publisher.
- **Action Group → Logic App — semi-trusted Azure alert JSON.** The Logic App parses `essentials` and interpolates those fields into email HTML.
- **HTML report consumer — untrusted rendered output.** Service names, dates, currencies, and errors are written into HTML.
- **Office 365 mailbox — external.** The API connection stays a placeholder until a person completes OAuth.

The Cost API is inside the Azure trust boundary. A JSON export of the same numbers is not: a CLI file can carry hostile strings.

## Failure modes

- **Zero previous spend.** New or empty accounts have `previous_total` 0. Percent change does not divide; the processor emits `NEW_SPEND`. Total ≤ 50 is WARNING / exit 1. Total > 50 is CRITICAL / exit 2.
- **Float drift.** Sums and percent change use `decimal.Decimal`. Values become `float` only at the OpenTelemetry gauge boundary.
- **Invalid or mixed data.** Negatives, NaN, infinities, missing fields, and mixed currencies fail validation. The Function logs the rejection and does not publish that run.
- **Lag, throttle, empty days.** Yesterday’s ActualCost can rise after 08:00. HTTP 429/503 retries four times, then fails. No rows still publishes `DailyTotalCost=0`.
- **Alert currency and flush.** The rule compares the raw metric to 50 and does not convert currency. A metric flush over 30 seconds fails the invocation.
- **Logic App email HTML.** Alert mail interpolates Azure fields without `html.escape`. That path trusts the Action Group payload.

## Security controls

- **Managed identity.** User-assigned identity plus `DefaultAzureCredential`. Storage uses identity-based `AzureWebJobsStorage`; shared keys are disabled.
- **Least-privilege RBAC.** Cost Management Reader at subscription scope. The same identity has Monitoring Metrics Publisher on Application Insights and the storage data roles the Functions host needs.
- **Strict validation.** Pydantic forbids extra fields. Amounts must be finite and non-negative. Row currencies must match the payload.
- **HTML escaping.** Report renderers use `html.escape(..., quote=True)`. Pytest checks that service name `<script>alert(1)</script>` appears only escaped.
- **Fail closed.** Invalid input exits 3. The Function raises and skips metric publish.
- **Tests.** Unittest and adversarial pytest cover rejection, Decimal math, `NEW_SPEND`, exit codes, and escaping.

## Trade-offs

Alerting is a deterministic rule: `DailyTotalCost` > 50, plus the `NEW_SPEND` / WARNING / CRITICAL mapping. The project does not use ML anomaly detection. A fixed threshold is auditable, costs zero model or token spend, and is explainable to finance: the same number is in Bicep `costAlertThreshold`, the log alert, and `ALERT_THRESHOLD`. The cost is sensitivity. Spend that climbs slowly under 50 does not page; a one-day spike over 50 does, even if expected. That fits this dashboard: finance can read the rule, and the workbook still shows the series.

Other limits: Decimal until the OpenTelemetry float boundary; rejecting negatives, which also rejects credits; Logic App email stays on Azure’s alert schema rather than the Python HTML report.
