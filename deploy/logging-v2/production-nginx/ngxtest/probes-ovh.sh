# Forged trust headers sent by a client; the echo backend prints what reaches the app.
F='-H X-CS-Edge-Trusted:1 -H X-CS-Edge-Context:forged -H X-Request-ID:ffffffffffffffffffffffffffffffff'
p() { printf '%-50s %-16s ' "$1" "$2"; curl -sk --max-time 5 --resolve "$1:443:127.0.0.1" $F $3 "https://$1$2" | tr -d '\n'; echo; }
p chat.chatshare.tv /cdn/a.js
p chat.chatshare.tv /backend-api/me
p chat.chatshare.tv / "-H Upgrade:websocket -H Connection:upgrade"
p connector-openai-deep-research.chat.chatshare.tv /
p dil.chatshare.tv /
p mcp-app-abc123.chat.chatshare.tv /assets/a.js
p mcp-app-abc123.chat.chatshare.tv /
p chatshare.tv /static/a.css
p chatshare.tv /feedback
p chatshare.tv /enter/plus
p www.chatshare.tv /
p chat.chatshare.tv /internal/x
