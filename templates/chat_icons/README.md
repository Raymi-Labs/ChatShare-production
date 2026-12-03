# Composer artwork

`sprites-composer-ece24c50.svg` is the unmodified public upstream asset from
`https://cdn.oaistatic.com/assets/sprites-composer-ece24c50.svg`, verified through
`https://plus.chatshare.tv/cdn/assets/sprites-composer-ece24c50.svg` on 2026-09-26.
It contains only the official send and stop paths. The matching content-addressed
filename is required: a different upstream version retains its normal reference.

`gateway/chat_ui_policy.py` embeds these 498 bytes with the page. This avoids
Chrome delaying external SVG `use` rendering behind its module request queue.
No account state or API response is bundled. For an upstream update, verify the
new public artwork, explicitly update the registry, and run
`.venv/bin/python -m pytest tests/test_composer_icons.py` plus mirror browser QA.
