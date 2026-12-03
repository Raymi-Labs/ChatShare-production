#!/bin/bash
# Build the four trees + a throwaway self-signed cert (SANs for the tested names) under $1.
set -eu
W=$1; S=$2   # S = uploaded source dir with production-nginx/
mkdir -p $W/t
openssl req -x509 -newkey rsa:2048 -nodes -days 2 -subj /CN=lv2prod-test -keyout $W/t/key.pem -out $W/t/cert.pem \
  -addext 'subjectAltName=DNS:chat.chatshare.tv,DNS:*.chat.chatshare.tv,DNS:dil.chatshare.tv,DNS:next.chatshare.tv,DNS:chatshare.tv,DNS:www.chatshare.tv' -addext 'basicConstraints=critical,CA:TRUE' 2>/dev/null
cp /etc/letsencrypt/options-ssl-nginx.conf $W/t/options-ssl-nginx.conf
cp $S/ngxtest/cs-static.inc $W/t/cs-static.inc
for h in ovh entry; do for v in live patched; do
  python3 -I $S/ngxtest/build_tree.py $h $v $W/$h-$v
  cp $S/ngxtest/probes-$h.sh $W/$h-$v/probes.sh
  cp -R $W/t $W/$h-$v/t
done; done
chmod -R a+rwX $W
