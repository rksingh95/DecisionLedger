# Failure Modes Documentation

This document describes the failure modes supported by the Decision Authority Infrastructure (DAI) SDK.

## Overview
Failures in decision-making shouldn't just be logged and lost. DAI elevates failures to first-class decision events, enabling comprehensive Article 19 logging even when systems fail.

## Failure Mode Structure

A `FailureMode` consists of:
- **`code`**: A unique string identifying the error (e.g. `NETWORK_ERROR`).
- **`severity`**: Defined by `FailureSeverity` (`warning`, `error`, `critical`).
- **`description`**: Human-readable context about what went wrong.
- **`traceback`**: (Optional) The raw stack trace for debugging.

## Exception Handling Workflow
1. When an exception occurs anywhere within the `Decision` context block, DAI automatically records a conservative fallback, then re-raises the exception.
2. The outcome is recorded as `escalated`.
3. The exception is marked as applied (`exception_applied=True`), with the type `conservative_fallback`.
4. A `failure_mode` with code `UNHANDLED_EXCEPTION` names the exception's type. Its message is left out, because it may contain personal data and the ledger cannot be edited.
5. Details the agent had not supplied yet are recorded as `unspecified` (policy, authority) or `unavailable` (evidence, data sources). Missing evidence also sets `context_completeness` to `degraded`.
6. If an outcome had already been set, it is kept in the metadata as `outcome_before_failure`.

## Commit Failures
- **Server unreachable or timing out**: the SDK retries with the same `decision_id`, so a decision is never recorded twice. If every attempt fails, `commit()` returns `success=False` (or raises, with `on_error=raise_exception`) and can be called again. Unsent decisions are not saved locally.
- **Request rejected (HTTP 4xx)**: not retried. The error contains the server's reason.
- **`decision_id` reused for different content (HTTP 409)**: rejected and logged by the server. It means a client bug or an attempt to replace a record.

## Operator Responses
- **Warning**: Review logs. No immediate intervention required.
- **Error**: Investigate cause. Usually isolated to a single decision.
- **Critical**: Systemic issue. Agent might be paused.

## Common Codes
- `TIMEOUT`: System took too long to respond.
- `API_UNAVAILABLE`: External dependency is down.
- `DATA_MISSING`: Required context data could not be retrieved.
