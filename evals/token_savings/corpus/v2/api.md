# API Reference

The HTTP API accepts JSON request bodies and returns JSON responses. Every request must include a bearer token and a client correlation identifier. Responses include a `traceId` field that matches the server request log.

## Authentication

Create an `ApiKeyCredential` and pass it to `signRequest` to attach the authorization header. The signer computes a digest over the method, path, body and timestamp. Requests whose timestamp is older than five minutes are rejected by the gateway.

## Timeouts

The API client uses a 15 second read timeout and retries no more than three times. A request that receives HTTP 503 is retried only when the caller marked it as idempotent.

## Errors

API errors return an `ApiProblem` object with `traceId` and a `detail` message. Rate limited responses include a `Retry-After` header measured in seconds.

## Endpoints

The primary payment authorization endpoint is `POST /v2/payments/intents`. Refund lookup uses `GET /v2/refunds/{id}`. Settlement exports are served from `GET /v2/settlements/{date}`.

```bash
curl -X POST "https://api.payments.example/v2/payments/intents" \
  -H "Authorization: Bearer $PAYMENTS_TOKEN" \
  -H "X-Correlation-Id: corr-2001" \
  -H "Idempotency-Key: order-2042" \
  -d '{"amount": 1990, "currency": "USD", "capture_method": "automatic"}'
```

The `PaymentIntent` resource is the primary object in this release; callers confirm an intent to create a `PaymentReceipt`.
