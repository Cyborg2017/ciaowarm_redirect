"""HTML template for the local proxy status dashboard."""

DASHBOARD_TRANSLATION_KEYS = (
    "dashboard.title",
    "dashboard.local_mqtt",
    "dashboard.started",
    "dashboard.disabled",
    "dashboard.offline_mode",
    "dashboard.local_address",
    "dashboard.unknown",
    "dashboard.mqtt_port",
    "dashboard.cloud_sync",
    "dashboard.on",
    "dashboard.off",
    "dashboard.uptime",
    "dashboard.minutes",
    "dashboard.seconds",
    "dashboard.counters",
    "dashboard.counter_reports",
    "dashboard.counter_cloud_commands",
    "dashboard.counter_local_commands",
    "dashboard.gateway",
    "dashboard.local_state",
    "dashboard.cloud_state",
    "dashboard.connected",
    "dashboard.not_connected",
    "dashboard.last_update",
    "dashboard.seconds_ago",
    "dashboard.wifi",
    "dashboard.connect_disconnect",
    "dashboard.no_gateways",
    "dashboard.messages_title",
    "dashboard.col_time",
    "dashboard.col_direction",
    "dashboard.col_topic",
    "dashboard.col_payload",
    "dashboard.loading",
    "dashboard.no_messages",
    "dashboard.last_refresh",
    "dashboard.auto_refresh",
    "dashboard.refresh_failed",
)

DASHBOARD_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title data-i18n="dashboard.title"></title>
<style>
:root{color-scheme:dark}
body{margin:0;padding:20px;background:#0f1720;color:#e2e8f0;font:14px/1.5 system-ui,"Microsoft YaHei",sans-serif}
h1{font-size:20px;margin:0 0 16px}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:12px;margin-bottom:18px}
.card{background:#182430;border:1px solid #2a3a4a;border-radius:10px;padding:12px 14px}
.label{color:#94a3b8;font-size:12px}
.value{font-size:18px;font-weight:600;margin-top:4px;word-break:break-all}
.ok{color:#4ade80}.bad{color:#f87171}.warn{color:#fbbf24}
h2{font-size:16px;margin:18px 0 8px}
table{width:100%;border-collapse:collapse;background:#182430;border-radius:10px;overflow:hidden;font-size:12px}
th,td{padding:8px 10px;border-bottom:1px solid #2a3a4a;text-align:left;vertical-align:top}
th{background:#1e2d3b;color:#cbd5e1;position:sticky;top:0}
td.topic{max-width:280px;word-break:break-all}
td.payload{max-width:620px;word-break:break-all;color:#cbd5e1}
td.time{white-space:nowrap;color:#94a3b8}
.dir{display:inline-block;padding:1px 6px;border-radius:6px;background:#26384a;white-space:nowrap}
.muted{color:#94a3b8;font-size:12px;margin-top:8px}
</style>
</head>
<body>
<h1 data-i18n="dashboard.title"></h1>
<div class="grid" id="summary"></div>
<h2 data-i18n="dashboard.gateway"></h2>
<div class="grid" id="gateways"></div>
<h2 data-i18n="dashboard.messages_title"></h2>
<table>
<thead><tr>
<th data-i18n="dashboard.col_time"></th>
<th data-i18n="dashboard.col_direction"></th>
<th data-i18n="dashboard.col_topic"></th>
<th data-i18n="dashboard.col_payload"></th>
</tr></thead>
<tbody id="messages"><tr><td colspan="4" class="muted" id="loading"></td></tr></tbody>
</table>
<div class="muted" id="updated"></div>
<script>
const I18N = __I18N_JSON__;
function T(key, vars) {
  var text = I18N[key] || key;
  if (vars) {
    Object.keys(vars).forEach(function(k){ text = text.replace("{" + k + "}", vars[k]); });
  }
  return text;
}
document.querySelectorAll("[data-i18n]").forEach(function(el){ el.textContent = T(el.getAttribute("data-i18n")); });
function esc(s){return String(s==null?"":s).replace(/[&<>"']/g,function(c){return {"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]})}
function fmtTime(ts){if(!ts)return "—";return new Date(ts*1000).toLocaleString(navigator.language||"en-US",{hour12:false})}
function card(label,value,cls){return '<div class="card"><div class="label">'+esc(label)+'</div><div class="value '+(cls||"")+'">'+esc(value)+'</div></div>'}
async function refresh(){
  try{
    const [sr,mr]=await Promise.all([fetch("/api/status"),fetch("/api/messages?limit=120")]);
    const s=await sr.json();
    const m=await mr.json();
    let html="";
    html+=card(T("dashboard.local_mqtt"),T("dashboard.started")+(s.local_enabled?"":" ("+T("dashboard.disabled")+")"),s.local_enabled?"ok":"bad");
    html+=card(T("dashboard.local_address"),(s.local_host||T("dashboard.unknown"))+":"+s.http_port,"");
    html+=card(T("dashboard.mqtt_port"),s.mqtt_port,"");
    html+=card(T("dashboard.cloud_sync"),s.offline_mode?T("dashboard.offline_mode"):(s.cloud_sync?T("dashboard.on"):T("dashboard.off")),s.cloud_sync?"ok":"warn");
    html+=card(T("dashboard.uptime"),Math.floor(s.uptime/60)+" "+T("dashboard.minutes")+" "+(Math.floor(s.uptime)%60)+" "+T("dashboard.seconds"),"");
    html+=card(T("dashboard.counters"),T("dashboard.counter_reports")+" "+s.counters.gateway_update+" / "+T("dashboard.counter_cloud_commands")+" "+s.counters.cloud_command+" / "+T("dashboard.counter_local_commands")+" "+s.counters.local_command,"");
    document.getElementById("summary").innerHTML=html;
    let gw="";
    const ids=Object.keys(s.gateways||{});
    if(!ids.length){gw='<div class="card muted">'+esc(T("dashboard.no_gateways"))+'</div>'}
    for(const id of ids){
      const g=s.gateways[id];
      gw+=card(T("dashboard.gateway")+" "+id,T("dashboard.local_state")+" "+(g.connected?T("dashboard.connected"):T("dashboard.not_connected"))+" · "+T("dashboard.cloud_state")+" "+(g.cloud_connected?T("dashboard.connected"):T("dashboard.not_connected")),g.connected?"ok":"bad");
      const wifi=(g.wifi_signal==null?"-":g.wifi_signal);
      gw+=card(T("dashboard.last_update"),(g.last_update_ago==null?"—":g.last_update_ago+" "+T("dashboard.seconds_ago"))+" ("+T("dashboard.wifi")+" "+wifi+")","");
      gw+=card(T("dashboard.connect_disconnect"),g.connect_count+" / "+g.disconnect_count,"");
    }
    document.getElementById("gateways").innerHTML=gw;
    const rows=(m.messages||[]).slice().reverse().map(function(x){
      return "<tr><td class='time'>"+esc(fmtTime(x.ts))+"</td><td><span class='dir'>"+esc(x.direction)+"</span></td><td class='topic'>"+esc(x.topic)+"</td><td class='payload'>"+esc(x.payload)+"</td></tr>";
    }).join("");
    document.getElementById("messages").innerHTML=rows||'<tr><td colspan="4" class="muted">'+esc(T("dashboard.no_messages"))+'</td></tr>';
    document.getElementById("updated").textContent=T("dashboard.last_refresh")+new Date().toLocaleTimeString(navigator.language||"en-US",{hour12:false})+T("dashboard.auto_refresh");
  }catch(e){
    document.getElementById("updated").textContent=T("dashboard.refresh_failed")+e;
  }
}
document.getElementById("loading").textContent=T("dashboard.loading");
refresh();setInterval(refresh,3000);
</script>
</body>
</html>
"""
