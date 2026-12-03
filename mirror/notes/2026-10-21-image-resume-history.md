# Generated images: reconnect and current history schema

The 2026-10-21 client report is not established as a universal PC/Android failure.
The main Agent's current real desktop Chrome probe generated and rendered an
image (naturalWidth 1254), with Chinese UI and the requested Chinese image text.
Those are separate observations: UI locale and text inside generated imagery
must not be conflated.

Two deterministic ownership gaps were found at integration 744fc873:

1. Successful `POST backend-api/f/conversation/resume` passed completed tool image
   events through without registering image ownership. Only initial send had the
   observer. An already-owned conversation with a root-add tool image reproduced
   this in real ASGI routing: response 200 but file ownership absent.
2. History image ownership only visited `mapping`. Current real history captured
   by the main Agent is `conversation_id` plus a top-level `messages` array;
   `sectioned_conversation` is null. Completed tool messages contain the same
   multimodal image_asset_pointer/sediment schema as the initial send. A separate
   ASGI history test was RED for the current messages shape.

The patch observes successful POST resume before the existing stream screener,
without claiming conversations, replaying or registering a new task. It also
visits top-level history messages using the same completed-tool image validator.
Foreign conversation/file ownership, failed responses, user text and incomplete
messages remain denied. It adds no speculative nested section parser, language
rewrite, broad image-route allowlist or quota change.

The two fixes explain concrete replay/read gaps, not the original user's device
symptoms without their failing request evidence. Real desktop generation already
passed before this patch; Android/iOS reproduction and post-patch public tests
remain main-Agent acceptance work.

Focused validation: from `mirror-mvp`, project Python with `PYTHONPATH=.`,
`pytest tests/test_generated_images.py tests/test_resume_stream_codec.py tests/test_generated_download.py tests/test_signed_download_isolation.py tests/test_tab_binding.py -q`:
**51 passed**. Initial resume and messages-history tests independently failed
on missing ownership, then passed. No credential or live service changes.

UI English triage remains separate. Source sets Accept-Language from account
client.locale, falling back to MIRROR_LOCALE; identity headers and navigator use
that same client locale. Translations loaded after HTML use
backend-api/client/strings, an already-admitted route. Inspect actual HTML lang,
navigator.language, translation response status and non-sensitive account locale
before changing policy or identity. No locale fix is asserted by this patch.

## Independent Chinese UI preference (verified upstream)

Current public JS provides an official `oai-locale` Cookie with registry purpose
`Remember the selected browser UI language` (204542.e6b9e521ce.js, modules NG/Zh).
Module KX in 418851.a9347e6c65.js admits the canonical value `zh-CN`.
The main Agent's isolated real Gate comparison retained identity locale en-US:
original cookies returned HTTP 200 / HTML lang en-US; a temporary
Jar.header override of only oai-locale=zh-CN returned HTTP 200 / HTML lang zh-CN.
Probe evidence: `work/images-feedback-20261021/locale-probe.py` in integration.

The fix adds that UI preference only to credentialed requests for the configured
main upstream origin. It uses per-request Jar.header overrides, without changing
the persisted jar, account profile, navigator language, Accept-Language or
OAI-language. Credential-free sandbox/resource requests still have no Cookie.
No text replacement or speculative route/locale query is introduced.

RED: the new en-US identity/UI cookie test failed with original oai-locale=en-US.
GREEN: locale, identity, runtime identity, public cookie and checkpoint suites:
47 passed. Real hydrated Chinese menu validation remains main-Agent acceptance.

## Main integration and production acceptance

Released v3.4.14 at d11fe6eb8c60c0722540befbb7a4928eb6c8c5c6. Full mirror suite: 1378 passed (`PYTHON_DOTENV_DISABLED=1 PYTHONPATH=. /Users/Zhuanz/chat-mirror/mirror-mvp/.venv/bin/python -m pytest tests -q`, mirror-mvp cwd). Initial exact-Cookie expectation failed after intentional UI-cookie addition; updated to assert auth plus UI cookie, retained smuggling negatives, then all tests passed.
Candidate real en-US identity kept navigator/profile en-US while hydrated UI became zh-CN. Generated image and reload displayed1254px. Production existing personal Chrome generated a new actual image, refreshed successfully, and displayed at412x915 without horizontal overflow. See canonical RELEASE_PLAN v3.4.14 for SHA, images and screenshot paths. No Android/iOS physical-device acceptance claimed. Existing PRO429 deferred; ClientDisconnect logs remain.
