# Refunds

The refunds module issues full and partial refunds against captured payments. Every refund creates a ledger reversal and emits a refund event after the card network confirms the credit. Refund operations are idempotent when a caller supplies an idempotency key.

## Retries

Refund reversals retry up to 8 times and use `RefundBackoffPolicy` to decide the delay between attempts. A reversal that still fails after the final attempt is marked as requiring manual review.

Refund retries never reuse the original authorization attempt. Instead the module submits a new reversal request with the same idempotency key so the network can deduplicate it safely.

## Errors

A refund fails with `RefundWindowClosedError` when the settlement window has closed. The error carries the original payment id and the last known settlement date so support agents can explain the rejection to a merchant.

Other refund errors include `RefundAmountExceededError` when the requested amount is larger than the remaining captured balance. Callers should inspect the error type before retrying.

## Partial Refunds

Partial refunds track the remaining captured amount on the payment record. A merchant can issue several partial refunds until the remaining balance reaches zero. The sum of all partial refunds is checked before the reversal is submitted.
