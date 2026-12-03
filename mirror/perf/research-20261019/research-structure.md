# Opt-in raw research structure observation

Companion to standalone raw-order fix45548bae. Does not alter invocation or
authorization. `MIRROR_RESEARCH_STRUCTURE=1` enables diagnostics for NEW send
scanners only. Default/unset/any other value is off. Main configures this explicitly
when deploying diagnostics; remove/unset to disable. No worker production changes.

Logger `mirror.research.structure`, INFO: maximum4 records per send, only a full
candidate with exact research resource URI. JSON contains ONLY fixed keys and
types/enums/booleans: shape root/v; m/sdk/r/t structural types;
ct text/code/other; sid/cid identifier-valid flags; match TRUE only
when BOTH valid and equal; owned/recorded; why role/status/message_id/
session_metadata/content_session/session_mismatch/ownership/record_rejected/recorded.
No message text, ID, token, cookie, arbitrary key name, URL, peer or patch path.
No payload is logged via generic observability context (which includes identities).

Production interpretation: session_metadata=false-equivalent `sid:false` and
why=session_metadata identifies absent/invalid metadata before browser screening.
`sid:true,cid:false` isolates content decoding; both valid but match:false is a
real mismatch, not missing==missing. `owned:false` fails binding/parent ownership;
valid fields with record_rejected require conflict inspection, not a bypass.

Absent logs are NOT proof of no tool: diagnostics may be disabled or full resource
snapshots may be absent/patch-only. This intentionally does not recursively inspect
patches or extend the parser. No generic delta support. More than4 full candidates
may be omitted; never treat incomplete diagnostics as complete wire evidence.

Verification: RED2failed1passed0.05s; GREEN structure/raw/final/recovery35passed0.19s.
Tests verify default off, cap4, unrelated resource silence, no payload/unknown keys
or IDs, and missing sessions NEVER match. Complete mirror regression:
1043passed70.47s. Command from mirror-mvp: `PYTHONPATH=. /Users/Zhuanz/chat-mirror/mirror-mvp/.venv/bin/python -B -m pytest tests -v --tb=short -p no:cacheprovider -o addopts= -o faulthandler_timeout=40`.
