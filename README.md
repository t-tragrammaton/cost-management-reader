# Azure Cost Visibility Dashboard

Daily subscription cost is collected by a Python Azure Function, stored as Application Insights custom metrics, visualized in an Azure Workbook, and alerted through a log alert, Action Group, and Logic App email.

This repository is interview source. It is not deployed to Azure. The Bicep and Function App are here to read, review, and run locally. Do not deploy this project.

Trust boundaries, failure modes, security controls, and the choice of deterministic alert thresholds are in [ARCHITECTURE_AND_THREAT_MODEL.md](ARCHITECTURE_AND_THREAT_MODEL.md).

## Architecture

```mermaid
flowchart LR
  Timer["Timer trigger\n08:00 daily"] --> Func["Python 3.11 Function App\nConsumption Y1, v2 model"]
  UAMI["User-assigned\nmanaged identity"] --> Func
  Func -->|"DefaultAzureCredential"| CostAPI["Cost Management Query API\nyesterday ActualCost"]
  Func -->|"DailyTotalCost\nCostByService"| AI["Application Insights\nworkspace-based"]
  AI --> LAW["Log Analytics workspace"]
  AI --> Workbook["Azure Workbook\ntimechart + pie chart"]
  AI --> Alert["Scheduled Query Rule\nDailyTotalCost > 50"]
  Alert --> AG["Action Group\nHTTP webhook"]
  AG --> Logic["Logic App Consumption\nparse JSON + email"]
  Logic --> Mail["Office 365 connection\nplaceholder until authorized"]
```

1. A Consumption-plan Function App runs `collect_daily_cost` every day at 08:00.
2. The function authenticates with `DefaultAzureCredential` and the user-assigned managed identity (`AZURE_CLIENT_ID`).
3. `azure-mgmt-costmanagement` queries yesterday's total ActualCost and cost grouped by `ServiceName` for `AZURE_SUBSCRIPTION_ID`, plus the previous day's total as the spend baseline.
4. Query results are validated with pydantic and processed with `decimal.Decimal`. Values are then exported as Application Insights custom metrics `DailyTotalCost` and `CostByService` (the service name is a `ServiceName` dimension).
5. A scheduled query rule fires when `DailyTotalCost` is greater than 50.
6. The Action Group POSTs the common alert schema to the Logic App HTTP trigger. The Logic App parses the JSON and sends email through a placeholder Office 365 connection.
7. The workbook queries App Insights for a `DailyTotalCost` timechart and a `CostByService` pie chart.

## How metrics reach Application Insights

The Functions host already sends traces when `APPLICATIONINSIGHTS_CONNECTION_STRING` is set. Custom cost metrics are published separately:

1. Bicep sets `APPLICATIONINSIGHTS_CONNECTION_STRING` and `APPLICATIONINSIGHTS_AUTHENTICATION_STRING=Authorization=AAD;ClientId=<user-assigned-client-id>`.
2. Application Insights local authentication is disabled (`DisableLocalAuth: true`), so ingestion requires Microsoft Entra ID.
3. The identity has **Monitoring Metrics Publisher** on the App Insights resource. Despite the role name, that role publishes all telemetry types, including custom metrics.
4. `function_app.py` builds an OpenTelemetry `MeterProvider` with `AzureMonitorMetricExporter`, passing `DefaultAzureCredential`.
5. Two gauges are recorded: `DailyTotalCost` once, and `CostByService` once per service with `ServiceName`, `UsageDate`, and `Currency` attributes.
6. The provider is force-flushed before the invocation ends so Consumption freeze does not drop the points.
7. Workspace-based App Insights stores the points in the `customMetrics` table. The workbook and log alert query that table.

## IAM assignments

Least-privilege roles granted to the user-assigned managed identity:

| Role | Scope | Why |
| --- | --- | --- |
| Cost Management Reader | Subscription | Query yesterday's cost |
| Monitoring Metrics Publisher | Application Insights | AAD ingestion of traces and custom metrics |
| Storage Blob Data Owner | Function storage account | Identity-based `AzureWebJobsStorage`, including timer lease blobs |
| Storage Queue Data Contributor | Function storage account | Functions host queues |
| Storage Table Data Contributor | Function storage account | Functions host tables |

The storage account has shared key access disabled. The Function App uses `AzureWebJobsStorage__accountName`, `AzureWebJobsStorage__credential=managedidentity`, and `AzureWebJobsStorage__clientId`. No storage account keys or connection strings are written to app settings.

The deploying principal needs permission to create role assignments (Owner or User Access Administrator) at subscription scope because Cost Management Reader is assigned on the subscription.

## Repository layout

```
.github/workflows/ci.yml      GitHub Actions: install deps and run pytest
ARCHITECTURE_AND_THREAT_MODEL.md  Trust boundaries, failure modes, controls, trade-offs
bicep/main.bicep              All infrastructure in one resource group
bicep/main.bicepparam         Demo parameters; no subscription ID
bicep/modules/subscription-cost-reader.bicep  Subscription-scoped Cost Management Reader assignment
src/function_app.py           Python v2 timer function
src/cost_processing.py        Pydantic validation, Decimal math, states, HTML report
src/host.json                 Functions host config
src/requirements.txt          Runtime packages, including pydantic
src/local.settings.json.example  Local settings template with empty values
src/.funcignore               Files excluded from publish
tests/requirements.txt        Test dependency: pytest
tests/conftest.py             Pytest path setup for src/
tests/test_cost_processing.py Validation, Decimal, NEW_SPEND, exit code, and escaping tests
tests/test_adversarial_cost.py  Adversarial pytest suite for malformed input, costs, NEW_SPEND, and XSS
```

## Cost processing refactor

`src/cost_processing.py` validates incoming cost JSON with pydantic and does billing math with `decimal.Decimal`. The Function App queries yesterday and the previous day, builds that JSON, and publishes metrics only after validation succeeds.

Incoming cost JSON must include `usage_date`, `currency`, `total_cost`, `previous_total`, and `costs_by_service`. Each service row needs `service_name`, `cost`, and `currency`. Validation rejects missing fields, negative costs, NaN or infinite amounts, and mixed currencies.

If `previous_total` is 0, the processor does not divide and emits state `NEW_SPEND`. HTML reports escape every interpolated value. Run the processor with `python src/cost_processing.py cost.json`.

| Exit code | Name | When |
| --- | --- | --- |
| 0 | OK | Valid input, previous spend is not zero, and `DailyTotalCost` is not above 50 |
| 1 | WARNING | Valid input in `NEW_SPEND` (previous spend is 0) and total is not above 50 |
| 2 | CRITICAL | Valid input and `DailyTotalCost` is greater than 50, matching the log alert threshold |
| 3 | INVALID_INPUT | JSON or field validation failed |

## Tests

Install runtime packages and the pytest dependency from the repository root:

```bash
python3 -m pip install -r src/requirements.txt -r tests/requirements.txt
python3 -m pytest tests -v
python3 -m unittest discover -s tests -v
```

`tests/test_cost_processing.py` is the original unittest module. `tests/test_adversarial_cost.py` is the adversarial pytest suite: malformed JSON and missing fields expect exit code 3; negative costs are rejected; numeric string costs are accepted and non-numeric string costs are rejected; a zero previous baseline must emit `NEW_SPEND` without `ZeroDivisionError`; a service name of `<script>alert(1)</script>` must be escaped in HTML.

## Deploy

This interview repository is not deployed to Azure. The steps below describe the source templates only. Do not run them for this project.

Prerequisites if the source were deployed: Azure CLI, Azure Functions Core Tools, Python 3.11, and a signed-in account that can create the resource group and role assignments.

1. Sign in and select the demo subscription:

```bash
az login
az account set --subscription "<subscription-id-or-name>"
```

2. Edit `bicep/main.bicepparam` and set `alertEmail` to a mailbox you control. Leave subscription IDs out of the file; the template reads `subscription().subscriptionId`.

3. Create the resource group and deploy infrastructure:

```bash
az group create --name rg-cost-visibility --location eastus
az deployment group create \
  --resource-group rg-cost-visibility \
  --name cost-visibility \
  --template-file bicep/main.bicep \
  --parameters bicep/main.bicepparam
```

4. Authorize the Office 365 API connection:

   - Open the resource group in the Azure portal.
   - Open the `*-office365` API connection.
   - Select **Edit API connection**, sign in with the mailbox that should send alerts, and save.

   Until that connection is authorized, the Logic App deploys but email actions fail.

5. Publish the Function App. Replace the app name with the `functionAppName` output:

```bash
cd src
func azure functionapp publish <functionAppName> --python
```

6. Confirm the first run. The timer fires at 08:00 in the Function App time zone (UTC unless `WEBSITE_TIME_ZONE` is set). To collect immediately, use the portal **Test/Run** action on `collect_daily_cost`, or wait for the schedule. Then open Application Insights **Logs**:

```kusto
customMetrics
| where name in ("DailyTotalCost", "CostByService")
| order by timestamp desc
```

7. Open the **Azure Cost Visibility** workbook in the resource group.

## Local run

```bash
cd src
python3.11 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp local.settings.json.example local.settings.json
```

Fill `local.settings.json` with your development values. Do not commit that file. Local runs use your developer identity through `DefaultAzureCredential` (`az login`). Application Insights AAD ingestion still requires Monitoring Metrics Publisher on the target resource. This interview repository is not deployed to Azure.

```bash
func start
```

Run pytest as described in **Tests**.

## Gotchas

- **Cost data lag.** Cost Management ActualCost for "yesterday" is often incomplete at 08:00. Totals can rise later in the day. The 08:00 schedule matches the spec; it is not a guarantee that yesterday has settled.
- **Timer time zone.** `0 0 8 * * *` is 08:00 UTC on Consumption unless you set `WEBSITE_TIME_ZONE`.
- **Cost Management Reader is subscription-scoped.** `main.bicep` deploys into one resource group and uses a subscription-scoped module for that role assignment. The deploying principal needs permission to assign roles at subscription scope.
- **Role assignment delay.** Managed identity role assignments can take several minutes to apply. The first function run or first deploy can fail with 403 until propagation finishes.
- **Shared key disabled.** Storage account keys cannot be listed or used. Tools that still expect `AzureWebJobsStorage` as a connection string will fail. Use identity-based settings only.
- **Linux Consumption and package deploy.** Linux Consumption does not support `WEBSITE_RUN_FROM_PACKAGE=1`. Remote build (`SCM_DO_BUILD_DURING_DEPLOYMENT`) stores artifacts through `AzureWebJobsStorage`. If publish fails with identity storage, upload a zip to a private blob and set `WEBSITE_RUN_FROM_PACKAGE` to that blob URL plus `WEBSITE_RUN_FROM_PACKAGE_BLOB_MI_RESOURCE_ID` for the user-assigned identity.
- **Linux Consumption retirement.** Linux Consumption is retiring on 30 September 2028 and will not get Python versions after 3.12. This demo stays on Consumption and Python 3.11 because that is the requested hosting plan.
- **Windows Consumption / Azure Files.** If you recreate this app on Windows Consumption, Azure Files still needs a content connection string. Shared key disable then requires running without Azure Files or storing that one setting in Key Vault. This template uses Linux Consumption and does not set Azure Files settings.
- **App Insights local auth is disabled.** Instrumentation-key-only senders are rejected. The identity must keep Monitoring Metrics Publisher, and `APPLICATIONINSIGHTS_AUTHENTICATION_STRING` must stay set.
- **`customMetrics` may not exist at first deploy.** The log alert sets `skipQueryValidation: true` so the rule can be created before the first metric arrives.
- **Alert threshold currency.** The rule compares the raw `DailyTotalCost` value to 50. It does not convert currency. A non-USD subscription still alerts at 50 units of the billing currency.
- **Office 365 connection is a placeholder.** Bicep can create the API connection resource, but a person must complete OAuth consent. No mailbox password or client secret is stored in this repo.
- **Logic App callback URL.** `listCallbackUrl` embeds a shared access signature. Treat Action Group webhook configuration as sensitive. The URL is not written to source or README outputs.
- **Query API throttling.** Cost Management enforces query processing unit limits. The function retries HTTP 429/503 a few times, then fails the invocation so the timer monitor can retry.
- **Free-tier spend.** The template uses Consumption Function and Logic Apps, Standard_LRS storage, 30-day Log Analytics retention, and a 1 GB daily workspace cap. Application Insights and Log Analytics still bill for ingested data after free grants are exhausted.
- **Empty cost days.** If Cost Management returns no rows, the function publishes `DailyTotalCost=0` so the workbook still has a point. A previous-day total of 0 produces `NEW_SPEND` instead of a divide-by-zero percent change.
- **Invalid cost input.** Negative amounts, NaN, missing fields, or mixed currencies fail validation. The Function App does not publish metrics for that run.
- **Workbook pie chart window.** The pie chart sums the max daily `CostByService` value per service in the selected time range. Narrow the workbook time range to one day to see a single day's split.
