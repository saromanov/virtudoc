# Migration Guide

Upgrading from the previous release requires a staged rollout. The guide covers configuration flags, removed callbacks and verification steps for production deployments.

## Configuration

Set `MIGRATION_MODE=dual-write` and run the migration worker for two settlement cycles. The dual-write mode writes both the legacy and the new ledger tables until operators confirm parity.

## Removed Callbacks

The `legacyCallback` hook is removed in this release. New integrations subscribe to the `payment.captured` event and read the `intent_id` field from the event payload.

## Verification

Run `MigrationVerifier.check_batch()` after the rollout. The verifier compares ledger totals for the previous day and reports missing settlement rows. A clean run prints the total number of verified rows.
