# Dynamic research sandbox ingress

The Flawless edge (`155.103.118.155`) terminates TLS before proxying to OVH
(`15.204.47.100:443`). Research creates a distinct
`mcp-app-<connection-id>.chat.chatshare.tv` origin. The edge's enumerated main
vhost did not match those names and its default server rejected their TLS SNI.

`nginx-research-edge.conf` adds a separate vhost for valid single-label
`mcp-app-*` names. It relies on the existing `cs_ovh` upstream and
`cs_connection_upgrade` map in `chatshare-edge`. It preserves each iframe's
origin, verifies upstream TLS against the incoming hostname and leaves the
default unknown-SNI rejection untouched. The mirror's sandbox connection
remains public and credential-free.

## Installed paths

- `/etc/nginx/sites-available/chatshare-research`, enabled by a same-name symlink.
- `/etc/letsencrypt/live/chatshare-research/`: independently issued wildcard
  certificate on the edge, valid through 2027-01-16.
- `/etc/letsencrypt/cloudflare-research.ini`: root-owned mode 0600 credential
  file, populated by an authorized private transfer, never tracked in Git.
- `/etc/letsencrypt/renewal-hooks/deploy/50-chatshare-research`: installed from
  `research-cert-renewed.sh`, mode 0755. Validates nginx before reloading.
- `/etc/letsencrypt/renewal/chatshare-research.conf`: uses `dns-cloudflare`, the
  private credential path and a 30-second DNS propagation wait.
- `certbot.timer`: active and enabled.

The existing Cloudflare token expires **2027-01-16 12:14:55 UTC**. Replace it
before expiry to preserve later renewal cycles. Luna verified its current
Zone.DNS Edit permission covers all zones; it is not scoped only to this zone.
No additional token was created for this repair.

## Verification and rollback

On the edge, run:

```sh
nginx -t
certbot renew --cert-name chatshare-research --dry-run --run-deploy-hooks
```

Both passed on 2026-10-18, including the deploy hook. Existing unrelated
`metar.uk` http2 deprecation warnings do not fail validation.

From a public client, a valid `mcp-app-*` host returns HTTP 200 with verified
TLS. A name such as `unknown-research.chat.chatshare.tv` or
`mcp-app-x.evil.chatshare.tv`, resolved explicitly to the edge, must still fail
the TLS handshake. The fixed connector hosts continue returning HTTP 200.

To roll back this ingress change, remove only the enabled symlink
`/etc/nginx/sites-enabled/chatshare-research`, then run `nginx -t` and reload
nginx. This intentionally restores rejection of dynamic research hosts; it
does not alter the existing main/connector vhosts or application containers.
Retain the certificate and renewal configuration unless separately retiring
the feature. Before this edge obtained its own certificate, an authorized
temporary copy of the OVH certificate was used; that task-created copy is no
longer required.

Local mock validation, from `mirror-mvp/`:

```sh
.venv/bin/python -m pytest tests/test_final_research.py tests/test_rewrite.py tests/test_screen.py -q
.venv/bin/python -m pytest tests/test_final_responses.py -q -k 'sandbox or foreign_host'
```

Results: 52 passed, then 2 passed. These verify research relationship checks,
rewrite behavior and sandbox requests without account credentials. Real
browser evidence and remaining generation/quota checks are recorded under the
ignored `work/research-edge/` task directory, not inferred from these mocks.
