# Exact optional research MCP metadata

Production beta9 raw creation recorded=true and scoped ledger relation matched
actual request conversation/tool/session, current binding true, but poll403.
Main's read-only actual browser probe confirmed params contains name, arguments,
_meta. _meta is an object with exactly openai/action_name and openai/connector_id,
both strings. Safe boolean checks confirmed action equals params.name and
connector equals connector_openai_deep_research. No raw identifiers/values stored.

Root cause: strict params key set rejected the observed _meta before relation
lookup. policy.resources_in does not extract session_id/message_id; no generic
ownership exception is justified or added. Full-v parser already verified by
actual raw SSE; no delta extension.

Minimal fix accepts absent _meta (legacy) OR the exact confirmed metadata schema.
Unknown/missing keys, nonobject/string-encoded metadata, nonstring fields, wrong
action/connector remain denied. Metadata never establishes authority: original
tool allowlist, argument equality, scoped relation, parent/tool/session binding,
report and export checks unchanged. subscribe remains denied even with matching
metadata. No history recovery or new flag. Companion denied-control diagnostics
use the same params validator, under existing temporary structure flag only.

RED test_research_meta_schema:2failed16passed0.25s, including real handler403.
Initial GREEN research/launcher/raw/recovery/structure/diagnostic86passed0.30s;
expanded real-handler negative cases before final targeted rerun. Main owns full
integrated suite (including fresh WS fixes) and beta10 deployment/public poll200
and visible widget acceptance. Worker does not deploy or operate browser/SSH.
