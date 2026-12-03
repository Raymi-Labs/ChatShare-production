#!/usr/bin/env python3
"""Build a throwaway nginx test tree for one host and one variant (live or patched).

The vhost files are copied verbatim. Only environment-specific paths are rewritten:
certificates point at a throwaway self-signed cert, upstream addresses point at a
local echo backend, and logs and cache live under the tree. The proxy_set_header
lines and the location structure are not modified, so the header behaviour that
gets tested is the behaviour of the real files.

    build_tree.py HOST VARIANT OUTDIR      HOST in {ovh, entry}; VARIANT in {live, patched}
"""
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
FILES = {"ovh": ["chatshare-chat", "chatshare-chat-wildcard", "chatshare-tv"],
         "entry": ["chatshare-edge", "chatshare-research"]}
ECHO = ('default_type text/plain; return 200 "port=$server_port trusted=[$http_x_cs_edge_trusted] '
        'context=[$http_x_cs_edge_context] rid=[$http_x_request_id] host=[$host] '
        'xfp=[$http_x_forwarded_proto] xfh=[$http_x_forwarded_host] upgrade=[$http_upgrade] '
        'connection=[$http_connection]\\n";')


def rewrite(text, root):
    text = re.sub(r"(ssl_certificate\s+)\S+;", rf"\1{root}/t/cert.pem;", text)
    text = re.sub(r"(ssl_certificate_key\s+)\S+;", rf"\1{root}/t/key.pem;", text)
    text = text.replace("/etc/letsencrypt/options-ssl-nginx.conf", root + "/t/options-ssl-nginx.conf")
    text = text.replace("/etc/nginx/snippets/cs-static.inc", root + "/t/cs-static.inc")
    text = text.replace("/etc/ssl/certs/ca-certificates.crt", root + "/t/cert.pem")
    text = re.sub(r"(access_log|error_log)\s+/var/log/nginx/(\S+);", rf"\1 {root}/logs/\2;", text)
    text = re.sub(r"root\s+/var/www/\S+;", f"root {root}/www;", text)
    # entry: the real upstream is the OVH public address; the echo backend stands in for it.
    text = re.sub(r"(upstream cs_ovh \{\s*server )\S+:443;", r"\g<1>127.0.0.1:9443;", text)
    return text


def main():
    host, variant, out = sys.argv[1], sys.argv[2], Path(sys.argv[3])
    root = "/ngx"  # path inside the throwaway container
    (out / "sites").mkdir(parents=True, exist_ok=True)
    (out / "logs").mkdir(exist_ok=True)
    (out / "www").mkdir(exist_ok=True)
    for name in FILES[host]:
        src = (HERE.parent / variant / name).read_text()
        (out / "sites" / name).write_text(rewrite(src, root))
    (out / "nginx.conf").write_text(f"""worker_processes 1;
pid {root}/nginx.pid;
error_log {root}/logs/error.log warn;
events {{ worker_connections 256; }}
http {{
    # Same as production: both hosts set this in conf.d (OVH chatshare-hash.conf,
    # entry chatshare-cache.conf); without it the long connector names do not fit.
    server_names_hash_bucket_size 128;
    access_log {root}/logs/access.log;
    proxy_cache_path {root}/cache levels=1:2 keys_zone=cs:10m max_size=64m inactive=1h use_temp_path=off;
    include {root}/sites/*;
    # echo backend: stands in for the public mirror (60431), the public site (60432)
    # and, for the entry host, the OVH origin over TLS (9443).
    server {{ listen 127.0.0.1:60431; listen 127.0.0.1:60432; location / {{ {ECHO} }} }}
    server {{ listen 127.0.0.1:9443 ssl; server_name _;
             ssl_certificate {root}/t/cert.pem; ssl_certificate_key {root}/t/key.pem;
             location / {{ {ECHO} }} }}
}}
""")


if __name__ == "__main__":
    main()
