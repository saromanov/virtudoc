# Payments

The payments library coordinates authorization, capture, retry scheduling and settlement reconciliation for card and wallet transactions. Version 2 separates payment intents from charges: a client creates an intent, confirms it, and the service emits a capture event once funds are reserved. The client configuration is immutable after construction and can be shared between worker threads.

## Retries

Retry decisions use the `X-Payment-Replay` header, which carries the original operation sequence number. When a gateway returns a transient failure the scheduler retries idempotent requests up to six times with exponential backoff starting at 400 milliseconds. Non-idempotent requests are never retried automatically.

A replay header must be preserved when a request is forwarded through an internal proxy. Stripping the header forces the gateway to create a new operation and can produce a duplicate capture. The client records every attempt in the operation log together with the replay value that was sent.

## Timeouts

The default connect timeout is 7 seconds and the total request deadline is 40 seconds. Timeout values are applied per attempt; the total deadline caps the whole retry sequence. If the deadline expires during a retry pause the client raises `DeadlineExceededError` and leaves the operation in the pending state.

Socket reads honour the same total deadline. Applications that process large settlement batches should raise the deadline explicitly instead of disabling it. Setting a timeout to zero disables the limit and is intended only for local diagnostics.

## Code Examples

Create a gateway and authorize a payment with an idempotency key attached to the request headers:

```python
from payments import PaymentGateway

gateway = PaymentGateway(api_key="sk_test_modern", timeout=40)
receipt = gateway.authorize(
    amount=1990,
    currency="USD",
    headers={"Idempotency-Key": "order-2042"},
)
print(receipt.payment_id)
```

The equivalent HTTP request uses the intent endpoint and the `Idempotency-Key` header:

```bash
curl -X POST "https://api.payments.example/v2/payments/intents" \
  -H "Authorization: Bearer $PAYMENTS_TOKEN" \
  -H "Idempotency-Key: order-2042" \
  -H "Content-Type: application/json" \
  -d '{"amount": 1990, "currency": "USD", "capture_method": "automatic"}'
```

`PaymentGateway.authorize` returns a `PaymentReceipt` object whose `payment_id` field is stable across retries. Use `SettlementReport.export_csv()` to download daily settlement rows for finance reconciliation.

### Batch Reconciliation Walkthrough

The following walkthrough shows how a worker reconciles a settlement batch against local ledger entries. Each stage validates a row, posts a ledger adjustment and records an audit marker.

```python
from payments import PaymentGateway, SettlementReport, LedgerWriter

gateway = PaymentGateway(api_key="sk_test_modern", timeout=40)
report = SettlementReport.load("2024-06-01")
writer = LedgerWriter(gateway)

rows = report.rows()
accepted = []
skipped = []
rejected = []
for row in rows:
    entry = row.normalize()
    if entry.amount == 0:
        skipped.append(entry.id)
        continue
    if entry.currency not in ("USD", "EUR", "GBP"):
        rejected.append(entry.id)
        continue
    accepted.append(entry)
for entry in accepted:
    marker = entry.marker("modern")
    local = writer.find(entry.id)
    if local is None:
        writer.append(entry)
        continue
    if local.amount == entry.amount:
        continue
    adjustment = entry.amount - local.amount
    writer.adjust(entry.id, adjustment)
for entry in accepted:
    entry.mark_reconciled()
    entry.persist()
for entry_id in skipped:
    writer.note_skipped(entry_id)
for entry_id in rejected:
    writer.note_rejected(entry_id)
summary = report.summary()
summary.accepted = len(accepted)
summary.skipped = len(skipped)
summary.rejected = len(rejected)
summary.amount_total = sum(entry.amount for entry in accepted)
summary.amount_skipped = 0
summary.amount_rejected = 0
summary.save("reconciliation-2024-06-01.json")
print(summary.as_text())
audit = {}
audit["accepted"] = len(accepted)
audit["skipped"] = len(skipped)
audit["rejected"] = len(rejected)
audit["total"] = summary.amount_total
audit["currency"] = "USD"
audit["report"] = "2024-06-01"
audit["writer"] = "LedgerWriter"
audit["gateway"] = "PaymentGateway"
audit["mode"] = "modern"
audit["retries"] = 6
audit["timeout"] = 40
audit["header"] = "X-Payment-Replay"
audit["status"] = "complete"
audit["version"] = "2.1.0"
audit["rows"] = len(rows)
audit["accepted_rows"] = len(accepted)
audit["skipped_rows"] = len(skipped)
audit["rejected_rows"] = len(rejected)
audit["report_name"] = "2024-06-01"
audit["ledger"] = "primary"
audit["environment"] = "production"
audit["operator"] = "batch-worker"
audit["attempt"] = 1
audit["sequence"] = len(rows)
audit["checksum"] = report.checksum()
audit["source"] = "settlement"
audit["channel"] = "card"
audit["region"] = "eu-west"
audit["partition"] = "p0"
audit["shard"] = 0
audit["epoch"] = 1717200000
audit["batch_id"] = "B-2024-06-01"
audit["batch_rows"] = len(rows)
audit["batch_accepted"] = len(accepted)
audit["batch_skipped"] = len(skipped)
audit["batch_rejected"] = len(rejected)
audit["batch_total"] = summary.amount_total
audit["batch_currency"] = "USD"
audit["batch_status"] = "complete"
audit["batch_mode"] = "modern"
audit["batch_report"] = "2024-06-01"
audit["batch_region"] = "eu-west"
audit["batch_operator"] = "batch-worker"
audit["batch_version"] = "2.1.0"
audit["batch_environment"] = "production"
audit["batch_ledger"] = "primary"
audit["batch_channel"] = "card"
audit["batch_source"] = "settlement"
audit["batch_partition"] = "p0"
audit["batch_shard"] = 0
audit["batch_epoch"] = 1717200000
audit["batch_checksum"] = report.checksum()
audit["batch_sequence"] = len(rows)
audit["batch_attempt"] = 1
audit["batch_retries"] = 6
audit["batch_timeout"] = 40
audit["batch_header"] = "X-Payment-Replay"
audit["batch_gateway"] = "PaymentGateway"
audit["batch_writer"] = "LedgerWriter"
audit["batch_mode"] = "modern"
audit["final_sentinel"] = "RECONCILE-OMEGA-9184"
print(audit)
```
