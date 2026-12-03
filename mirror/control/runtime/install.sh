#!/usr/bin/env bash
set -euo pipefail
# Supply a verified Google Chrome .deb; never silently follow the stable channel.
apply=0
version=''
deb=''
sha256=''
novnc_archive=''
novnc_sha256=''
while (($#)); do
  case "$1" in
    --apply) apply=1; shift ;;
    --version) version="$2"; shift 2 ;;
    --deb) deb="$2"; shift 2 ;;
    --sha256) sha256="$2"; shift 2 ;;
    --novnc-archive) novnc_archive="$2"; shift 2 ;;
    --novnc-sha256) novnc_sha256="$2"; shift 2 ;;
    *) printf '%s\n' 'Unknown argument' >&2; exit 2 ;;
  esac
done
if (( ! apply )); then
  printf '%s\n' 'dry-run: install pinned Google Chrome, Xvfb, x11vnc, noVNC/websockify; hold Chrome package. No services started.'
  exit 0
fi
[[ $EUID -eq 0 && "$version" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+-1$ && -f "$deb" && "$sha256" =~ ^[0-9a-f]{64}$ ]] || exit 2
case "${version%%.*}" in 99|100|101|104|107|110|116|119|120|123|124|131|136|142|145|146|150) ;; *) exit 2;; esac
actual=$(sha256sum -- "$deb")
[[ "${actual%% *}" == "$sha256" ]] || exit 3
[[ "$(dpkg-deb -f "$deb" Package)" == google-chrome-stable && "$(dpkg-deb -f "$deb" Version)" == "$version" ]] || exit 3
[[ -f "$novnc_archive" && "$novnc_sha256" =~ ^[0-9a-f]{64}$ ]] || exit 2
actual=$(sha256sum -- "$novnc_archive")
[[ "${actual%% *}" == "$novnc_sha256" ]] || exit 3
# Use the reviewed noVNC source release: distro packages may lack raw WebSocket
# support, which is required to send the single-use gate token before RFB bytes.
tar -tzf "$novnc_archive" | awk '$0 !~ /^noVNC-1\.6\.0\// || $0 ~ /(^|\/)\.\.(\/|$)/ {bad=1} END {exit bad}'
apt-get update
apt-get install -y xvfb x11vnc novnc websockify python3-venv fonts-noto-cjk "$deb"
install -d -m 0755 /opt/chatshare-novnc
tar -xzf "$novnc_archive" --no-same-owner --strip-components=1 -C /opt/chatshare-novnc
test -f /opt/chatshare-novnc/core/rfb.js
printf '%s\n' '1.6.0' > /opt/chatshare-novnc/VERSION
install -d -m 0755 /opt/chatshare-linux-chrome
printf '%s\n' "$version" > /opt/chatshare-linux-chrome/chrome-version
apt-mark hold google-chrome-stable
printf 'Package: google-chrome-stable\nPin: version %s\nPin-Priority: 1001\n' "$version" > /etc/apt/preferences.d/chatshare-chrome
printf '%s\n' 'Installed and pinned. Configure a 0600 runtime JSON and TLS/internal routing before starting the service.'
