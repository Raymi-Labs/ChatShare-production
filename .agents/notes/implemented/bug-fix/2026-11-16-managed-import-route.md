# Agent Note: Managed slot import route consistency

Status: implemented

## Problem

Managed slot sync checks runtime process liveness but omits route identity. An empty snapshot proxy ID can disagree with the configured runtime proxy ID while chrome_ready remains true. ST import then fails at open before token injection and loses the useful validation cause behind import_open_failed. Search of active notes, mirror/notes and design-v2 notes found no owner for this contract.

## Decision

Compare runtime route timezone and explicitly configured nonempty proxy ID against the snapshot during managed readiness and before reading an import bundle. Preserve legacy static-upstream routes without a required proxy ID. Persist only allowlisted error codes. Do not auto-reconcile identity or change account serving status. Correct existing metadata separately only after operator verification of the same egress, with a transaction and audit.

## Alternatives considered

Silently substitute the route ID at import time hides drift and bypasses snapshot validation. Automatically approve a new egress invalidates serving bindings. Retrying ST cannot fix a pre-injection route mismatch. None are selected.

## Testing

Synthetic regression tests prove conflicting routes are not ready and fail before credential parsing or import requests, preserve account/task state, recover when configuration agrees, and retain legacy static-upstream compatibility. Control: 272 passed. Commercial integration: 46 passed, one browser test skipped. Production verification must distinguish route repair from a real credential import; do not replay failed imports.

## Consequences

No schema or credential changes. Roll back the worker image independently of mirror/control releases. Route mismatch prevents new imports, not existing commercial serving. Metadata correction requires its own before/after record and compare-and-set conditions.
