# Price notes (PUBLIC LIST PRICE, NOT A CONTRACT RATE)

Retrieved 2026-12-23 from the public, unauthenticated Azure Retail Prices API
(`https://prices.azure.com/api/retail/prices`, `armRegionName eq 'uksouth'`,
`priceType eq 'Consumption'`). Nothing here is an EA/CSP/negotiated rate, an
invoice, or a quote. Prices change; re-run before use.

`price_table.template.json` is the calculation table. It is **USD** because the
API rounds GBP to 4 decimal places: every Flex Consumption GB-second and
per-execution meter returns £0.0000 in GBP, and token rates lose about 1-4%.
GBP values that are usable are kept for reference only, under
`gbp_reference_not_for_calculation`. Convert at your own contracted rate.

## Model in use

GPT-4o **2024-11-20**, deployment `gpt-4o`, Standard (regional) deployment,
UK South (README / Project Notes / `sharepoint-settings.example.json`).

## What each number covers

| Field | Value (USD) | Meter | Covers |
|---|---|---|---|
| `ai_input_price_per_million_tokens` | 3.025 | gpt 4o 1120 Inp regnl | All input tokens, text and image, Standard regional. Matches the POC's 4 Dec rate. |
| `ai_output_price_per_million_tokens` | 12.10 | gpt 4o 1120 Outp regnl | Output tokens. |
| cached input (informational) | 1.513 | gpt 4o 1120 cached Inp regnl | Not a report field. The report prices all input at the uncached rate, so it overstates when caching occurs; `estimate_ai_cost.py` does use it. |
| `queue_price_per_10k_operations` | 0.004 | Queues v2, Class 1/Class 2 | Any queue operation; LRS and ZRS identical. |
| Table operations | 0.00036 / 10K | Tables, Standard LRS/ZRS | Read, write, batch write, delete, list, scan - all the same price. |
| Blob Hot operations (LRS) | read 0.0047, write 0.059, other 0.0047 / 10K | General Block Blob v2 Hot | Flat namespace. ZRS write is 0.07375. |
| Flex on-demand | 0.000037 / GB-s (first 100,000 GB-s/month free); 0.000004 per 10 executions (first 250,000 executions free) | Flex Consumption | Execution memory-time. |
| Flex always-ready | baseline 0.000005 + execution 0.000019 / GB-s; 0.000004 per 10 executions | Flex Consumption | Pre-provisioned instances. |
| Premium | 0.185 / vCPU-hour; 0.0132 / GiB-hour | Premium Functions | Allocated vCPU and memory. |
| Log Analytics ingestion | 2.88 / GB (5 GB tier free) | Analytics Logs Data Ingestion | Workspace-based Application Insights telemetry and Log Analytics. |
| Log Analytics retention | 0.13 / GB-month | Analytics Logs Data Retention | Data kept beyond the included period. |

Storage redundancy: the project does not record the account's SKU. **LRS is the
template default**; ZRS values are alongside and only the blob write price
differs for operations (0.059 vs 0.07375 USD per 10K). Confirm the real SKU.

Data-stored (capacity) prices per GB-month are in the template for information
(Table LRS 0.0462 / ZRS 0.0578; Queue LRS 0.045 / ZRS 0.0562; Blob Hot first
tier LRS 0.0192 / ZRS 0.024). The cost report has no capacity field.

## Deliberately null (fail closed)

- `storage_price_per_10k_transactions` - a single blended rate needs the real
  Table/Blob read/write mix. Blob writes cost about 164x Table writes, so any
  guessed mix can be wrong by an order of magnitude. Supply the mix.
- `hosting_cost_per_worker_hour` - depends on plan and instance size (and what a
  "worker" is). Supply plan, memory (and vCPU for Premium).

`enterprise_cost_report.validate_price_table` rejects the raw template. Derive a
usable table with the loader:

```python
import enterprise_price_table_loader as l
t = l.build_price_table(l.load_template(),
        storage_mix={"table_read": .5, "table_write": .3, "blob_write": .1, "blob_read": .1},
        hosting={"plan": "flex_on_demand", "instance_memory_gb": 2},
        redundancy="LRS")
```
The mix above is only a syntax example, not a measurement.

## Missing, ambiguous or excluded

- **Flex instance memory sizes** and the Function App's real configuration: not
  in the pricing API; read from the app. Free grants are ignored (conservative);
  per-execution charges, idle always-ready instances, and Premium minimum
  always-warm instances are not included in the per-worker-hour figure.
- **Premium plan SKU shapes** (vCPU/GiB per EP1/EP2/EP3): not retrieved.
- **Tables "Account Encrypted" family** is far dearer (write 0.0312, batch write
  0.0938, read 0.00625 USD/10K). The "Standard" family was used; confirm which
  applies to the real account.
- **Blob delete/metadata operations** and flat-namespace delete pricing: no
  separate meter returned; confirm on the pricing page.
- **Monitoring volume**: price per GB is known but GB ingested is not, so
  `monitoring_cost_total` remains a caller assumption. Commitment tiers are not
  included. Application Insights has no separate ingestion meter here; it bills
  through Log Analytics ingestion.
- **Not priced at all**: Azure OpenAI Global/Data Zone/Provisioned deployments,
  Batch (cheaper but different deployment), Foundry resource overheads,
  networking/egress, Key Vault, SharePoint/Graph metered APIs, Apryse licence,
  Sensitivity-label metered API, Azurite (local, free).
- GBP for Flex Consumption: unavailable at usable precision.

## Needs your contract / EA rate

Every figure. Priority items: GPT-4o tokens (largest cost driver), Function
hosting, Log Analytics commitment tier, and any Azure discounts or reservations
(Azure OpenAI Provisioned Throughput). Replace the template values, keep
`source` describing the new origin, and set `currency` to your billing currency.
