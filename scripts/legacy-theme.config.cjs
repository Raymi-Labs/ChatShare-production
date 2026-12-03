// Build-only bridge for the retained routing/token tools. Runtime has no CDN dependency.
const gray = {50:'#fafafa',100:'#f5f5f5',200:'#e3e3e3',300:'#c4c4c4',400:'#767676',500:'#666',600:'#333',700:'#222',800:'#171717',900:'#111',950:'#0a0a0a'};
module.exports = {
 content: ['./templates/account_proxy_bindings.html','./templates/tokens.html','./templates/login.html'],
 theme: {extend:{colors:Object.fromEntries(['cyan','violet','sky','teal','slate','gray','blue','indigo','purple','pink','emerald','green','orange','yellow'].map(name=>[name,gray])),borderRadius:{lg:'2px',xl:'2px','2xl':'2px','3xl':'2px'},boxShadow:{sm:'none',DEFAULT:'none',lg:'none',xl:'none','2xl':'none'}}},
};
