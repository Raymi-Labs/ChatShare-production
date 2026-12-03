F='-H X-CS-Edge-Trusted:1 -H X-CS-Edge-Context:forged -H X-Request-ID:ffffffffffffffffffffffffffffffff'
p() { printf '%-50s %-16s ' "$1" "$2"; curl -sk --max-time 5 --resolve "$1:443:127.0.0.1" $F $3 "https://$1$2" | tr -d '\n'; echo; }
p chat.chatshare.tv /cdn/assets/a1.js
p chat.chatshare.tv /static/a.css
p chat.chatshare.tv /p2/ws/x "-H Upgrade:websocket -H Connection:upgrade"
p chat.chatshare.tv /backend-api/me
p chat.chatshare.tv /
p dil.chatshare.tv /assets/dil/a.js
p next.chatshare.tv /
p connector-openai-browser.chat.chatshare.tv /
p mcp-app-abc123.chat.chatshare.tv /
p codex-inline-visualization-0123456789abcdef.chat.chatshare.tv /
