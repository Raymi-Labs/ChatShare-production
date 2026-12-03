#!/bin/bash
# Drill install_m2.py against a throwaway copy of the LIVE files (OVH tree from prepare.sh), never /etc/nginx.
# The throwaway tree's sites/ files are the env-rewritten copies, so the drill manifest maps
# each throwaway file to (its own sha, a patched counterpart built the same way).
set -u
W=$1; S=$2
D=$W/drill; mkdir -p $D
for h in ovh entry; do
  cp -R $W/$h-live $D/$h; cp -R $W/$h-patched/sites $D/$h-patched-sites
  : > $D/$h.manifest
  for f in $D/$h/sites/*; do n=$(basename $f); echo "$f $(sha256sum < $f | cut -d' ' -f1) $D/$h-patched-sites/$n" >> $D/$h.manifest; done
  T="sudo -n docker run --rm --network none --cpus 0.5 --memory 128m -v $D/$h:/ngx nginx:stable-alpine nginx -q -t -c /ngx/nginx.conf"
  sha_before=$(cat $D/$h/sites/* | sha256sum | cut -c1-16)
  echo "### $h: install"; python3 -I $S/install_m2.py install --manifest $D/$h.manifest --backup-dir $D/$h-backup --nginx-t "$T"; echo "exit=$?"
  echo "### $h: verify"; python3 -I $S/install_m2.py verify --manifest $D/$h.manifest; echo "exit=$?"
  echo "### $h: rollback"; python3 -I $S/install_m2.py rollback --manifest $D/$h.manifest --backup-dir $D/$h-backup --nginx-t "$T"; echo "exit=$?"
  sha_after=$(cat $D/$h/sites/* | sha256sum | cut -c1-16)
  echo "### $h: byte-identical after rollback: $([ "$sha_before" = "$sha_after" ] && echo yes || echo NO) ($sha_before / $sha_after)"
done
echo "### ovh: forced nginx -t failure -> auto-restore"
printf 'this is not nginx;\n' >> $D/ovh-patched-sites/chatshare-tv
sha_before=$(cat $D/ovh/sites/* | sha256sum | cut -c1-16)
T="sudo -n docker run --rm --network none --cpus 0.5 --memory 128m -v $D/ovh:/ngx nginx:stable-alpine nginx -q -t -c /ngx/nginx.conf"
python3 -I $S/install_m2.py install --manifest $D/ovh.manifest --backup-dir $D/ovh-backup-fail --nginx-t "$T"; echo "exit=$?"
sha_after=$(cat $D/ovh/sites/* | sha256sum | cut -c1-16)
echo "### ovh: files identical after failed install: $([ "$sha_before" = "$sha_after" ] && echo yes || echo NO)"
echo "### refusal when live drifted from baseline"
printf '# drift\n' >> $D/entry/sites/chatshare-edge
T="sudo -n docker run --rm --network none --cpus 0.5 --memory 128m -v $D/entry:/ngx nginx:stable-alpine nginx -q -t -c /ngx/nginx.conf"
python3 -I $S/install_m2.py install --manifest $D/entry.manifest --backup-dir $D/entry-backup-drift --nginx-t "$T"; echo "exit=$?"
echo "### real host files untouched: sha of /etc/nginx/sites-enabled targets"
for f in /etc/nginx/sites-enabled/chatshare-chat /etc/nginx/sites-enabled/chatshare-chat-wildcard /etc/nginx/sites-enabled/chatshare-tv; do echo "  $f $(sha256sum < $f | cut -c1-12)"; done
