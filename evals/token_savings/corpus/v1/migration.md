# Migration Guide

Upgrading from the previous release requires a staged rollout. The guide covers configuration flags, removed callbacks and verification steps for production deployments.

## Configuration

Before upgrading to 2.0 set `MIGRATION_FLAG=legacy-settle` and restart the settlement workers. The legacy flag keeps the old reconciliation queue active while new workers are deployed.

## Removed Callbacks

The `legacyCallback` hook is deprecated in this release. New integrations should subscribe to the `payment.captured` event instead. Existing callbacks continue to fire until the next major upgrade.

## Verification

Run `MigrationVerifier.check_batch()` after the rollout. The verifier compares ledger totals for the previous day and reports missing settlement rows. A clean run prints the total number of verified rows.
