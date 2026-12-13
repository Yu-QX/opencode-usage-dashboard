#!/usr/bin/env python3
"""
OpenCode Usage Dashboard.

Reads the `session` table from `~/.local/share/opencode/opencode.db`
and serves an interactive HTML dashboard:

  - KPI cards (sessions, tokens, cost)
  - Time-range selector: Day / Week / Month (buttons, left-aligned)
  - In-window buckets shown as bars; out-of-window buckets aggregated
    into a single "…exceeds" pill with left/right pagination
  - Click any bar (or a paged bucket) to see details below

Run:  python3 ~/Start/opencode_usage_dashboard.py
Then open http://127.0.0.1:8377

Args:
  --port N          Change port (default 8377)
  --db PATH         Use a different sqlite db
  --no-browser      Don't auto-open the browser
  --static FILE     Write a standalone HTML file instead of serving
"""

import argparse
import json
import os
import sqlite3
import sys
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DEFAULT_DB = os.path.expanduser("~/.local/share/opencode/opencode.db")
DEFAULT_PORT = 8377


def parse_db(db_path: str) -> dict:
    if not os.path.exists(db_path):
        print(f"ERROR: database not found at {db_path}", file=sys.stderr)
        sys.exit(1)

    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()

    # Primary session store (metadata + cost). The v2 store additionally has
    # the per-message activity table `session_message` used for day-level splits.
    tables = {r[0] for r in cur.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    sess_table = None
    if "session_v2" in tables:
        sess_table = "session_v2"
    elif "session" in tables:
        sess_table = "session"
    if sess_table is None:
        print("ERROR: no session/session_v2 table found", file=sys.stderr)
        sys.exit(1)

    # Per-message token events are only available in the v2 store.
    have_msgs = (sess_table == "session_v2") and ("session_message" in tables)

    # ---- session metadata (id/title/agent/model/cost) ----
    sessions = []
    for r in cur.execute(
        f"SELECT id, title, agent, model, cost, time_created FROM {sess_table}"
    ).fetchall():
        model = {}
        try:
            model = json.loads(r["model"] or "{}")
        except Exception:
            pass
        sessions.append(
            {
                "id": r["id"],
                "title": r["title"] or "(untitled)",
                "agent": r["agent"] or "unknown",
                "provider": model.get("providerID", "unknown"),
                "model": model.get("id", "unknown"),
                "cost": r["cost"] or 0,
                "created": r["time_created"] or 0,
            }
        )

    # ---- authoritative session-level totals (grand totals + Cost KPI) ----
    t = cur.execute(
        f"""SELECT
              COALESCE(SUM(tokens_input),0)          AS input,
              COALESCE(SUM(tokens_output),0)         AS output,
              COALESCE(SUM(tokens_reasoning),0)      AS reasoning,
              COALESCE(SUM(tokens_cache_read),0)     AS cache_read,
              COALESCE(SUM(tokens_cache_write),0)    AS cache_write,
              COALESCE(SUM(cost),0)                  AS cost
            FROM {sess_table}"""
    ).fetchone()
    totals = {k: t[k] for k in t.keys()}
    totals["grand"] = (
        totals["input"] + totals["output"] + totals["reasoning"]
        + totals["cache_read"] + totals["cache_write"]
    )

    # ---- per-message token events ----
    # Each assistant/compaction message is one API turn. Its tokens are
    # attributed to the day the turn COMPLETED, so a multi-day conversation
    # is split across the days it actually ran.
    events = []
    if have_msgs:
        q = """
            SELECT sm.session_id                                        AS id,
                   COALESCE(json_extract(sm.data,'$.time.completed'),
                            json_extract(sm.data,'$.time.created'))      AS ts,
                   json_extract(sm.data,'$.agent')                       AS agent,
                   json_extract(sm.data,'$.model.id')                    AS model,
                   json_extract(sm.data,'$.model.providerID')            AS provider,
                   json_extract(sm.data,'$.tokens.input')                AS i,
                   json_extract(sm.data,'$.tokens.output')               AS o,
                   json_extract(sm.data,'$.tokens.reasoning')            AS r,
                   json_extract(sm.data,'$.tokens.cache.read')           AS cr,
                   json_extract(sm.data,'$.tokens.cache.write')          AS cw
            FROM session_message sm
            WHERE json_extract(sm.data,'$.tokens') IS NOT NULL
              AND json_extract(sm.data,'$.time.completed') IS NOT NULL
        """
        for r in cur.execute(q).fetchall():
            if not r["ts"]:
                continue
            events.append(
                {"id": r["id"], "ts": r["ts"], "agent": r["agent"] or "unknown",
                 "model": r["model"] or "unknown",
                 "provider": r["provider"] or "unknown",
                 "i": r["i"] or 0,
                 "o": r["o"] or 0, "r": r["r"] or 0, "cr": r["cr"] or 0,
                 "cw": r["cw"] or 0}
            )
    else:
        # Fallback: one event per session, whole usage on the start day.
        for r in cur.execute(
            f"""SELECT id, time_created, agent, model,
                       tokens_input, tokens_output, tokens_reasoning,
                       tokens_cache_read, tokens_cache_write
                FROM {sess_table}"""
        ).fetchall():
            if not r["time_created"]:
                continue
            try:
                mj = json.loads(r["model"] or "{}")
                mid = mj.get("id", "unknown")
                mp = mj.get("providerID", "unknown")
            except Exception:
                mid, mp = "unknown", "unknown"
            events.append(
                {"id": r["id"], "ts": r["time_created"],
                 "agent": r["agent"] or "unknown", "model": mid,
                 "provider": mp,
                 "i": r["tokens_input"] or 0, "o": r["tokens_output"] or 0,
                 "r": r["tokens_reasoning"] or 0,
                 "cr": r["tokens_cache_read"] or 0,
                 "cw": r["tokens_cache_write"] or 0}
            )

    conn.close()
    return {
        "totals": totals,
        "sessions": sessions,
        "events": events,
        "mode": "activity" if have_msgs else "session",
        "db_path": db_path,
        "table": sess_table,
        "src": ("session_message" if have_msgs
                else f"{sess_table} (whole-session fallback)"),
    }


# ----------------------------------------------------------------------------
CSS = r"""
:root{
  --bg:#0b0f17; --panel:#111623; --panel2:#161d2e; --border:#1f2a3f;
  --text:#e6ecf5; --muted:#8892a6; --accent:#4f8cff; --accent2:#22d3ee;
  --good:#34d399; --warn:#fbbf24; --bad:#f87171;
  --c1:#4f8cff; --c2:#22d3ee; --c3:#a78bfa; --c4:#f472b6; --c5:#34d399;
  /* 4 stacked segments (bottom→top): cache, input, reasoning, output
     + brighter variants for the selected bar */
  --c-cache:#34d399; --c-input:#4f8cff; --c-reasoning:#a78bfa; --c-output:#22d3ee;
  --c-cache-b:#5ee7b6; --c-input-b:#8ab6ff; --c-reasoning-b:#c4a9ff; --c-output-b:#3fe0f0;
  --c6:#fbbf24; --c7:#fb7185; --c8:#60a5fa;
}
*{box-sizing:border-box}
html,body{margin:0;padding:0;background:var(--bg);color:var(--text);
  font:14px/1.45 -apple-system,BlinkMacSystemFont,"SF Pro Text",Inter,system-ui,sans-serif;}
header{padding:18px 24px;border-bottom:1px solid var(--border);
  display:flex;align-items:baseline;gap:14px;background:var(--panel);}
header h1{font-size:17px;margin:0;font-weight:600}
header .sub{color:var(--muted);font-size:12px}
.wrap{padding:18px 24px;max-width:1400px;margin:0 auto}
.row{display:grid;gap:14px;margin-bottom:14px}
.row.cols-2{grid-template-columns:repeat(2,1fr)}
@media(max-width:900px){.row.cols-2{grid-template-columns:1fr}}
.card{background:var(--panel);border:1px solid var(--border);border-radius:12px;padding:16px}
.card h3{margin:0 0 10px;font-size:13px;font-weight:600;color:var(--muted);
  text-transform:uppercase;letter-spacing:.5px}
.kpi .label{color:var(--muted);font-size:12px}
.kpi .value{font-size:24px;font-weight:600;margin-top:4px;font-variant-numeric:tabular-nums}
.kpi .delta{font-size:11px;color:var(--muted);margin-top:2px}

.toolbar{display:flex;align-items:center;gap:10px;margin-bottom:12px;flex-wrap:wrap}
.range-btns{display:flex;gap:4px;background:var(--panel2);padding:4px;border-radius:10px;
  border:1px solid var(--border)}
.range-btns button{
  background:transparent;border:0;color:var(--muted);
  padding:7px 16px;border-radius:7px;cursor:pointer;font-size:13px;font-weight:500;
  transition:background .12s,color .12s}
.range-btns button:hover{color:var(--text)}
.range-btns button.active{background:var(--accent);color:#fff}

/* window navigator — sits in the toolbar, NOT inside the chart card */
.exceeds-pill{margin-left:auto;display:flex;align-items:center;gap:8px;
  background:var(--panel2);border:1px solid var(--border);
  padding:5px 10px;border-radius:8px;font-size:12px}
.exceeds-pill .anchor{color:var(--text);font-weight:600;min-width:64px;text-align:center;
  font-variant-numeric:tabular-nums;
  background:var(--accent);color:#000;border:1px solid var(--accent);
  border-radius:6px;padding:3px 10px;cursor:pointer;font-family:inherit;font-size:12px;height:26px}
.exceeds-pill .anchor.latest:hover{filter:brightness(1.1)}
.exceeds-pill button{
  background:transparent;border:1px solid var(--border);color:var(--text);
  height:26px;padding:0 9px;border-radius:6px;cursor:pointer;font-size:12px;line-height:1;
  display:flex;align-items:center;justify-content:center;white-space:nowrap}
.exceeds-pill button:disabled{opacity:.3;cursor:default}
.exceeds-pill button:not(:disabled):hover{border-color:var(--accent);color:var(--accent)}
.exceeds-pill .page{color:var(--muted);font-variant-numeric:tabular-nums;min-width:70px;text-align:center}
.hidden{display:none}

/* chart card header: title + summary + legend, above the bar */
.chart-head{display:flex;align-items:flex-end;justify-content:space-between;
  gap:16px;margin-bottom:14px;flex-wrap:wrap}
.chart-head .title{font-size:15px;font-weight:600}
.chart-head .title .accent{color:var(--accent2)}
.chart-summary{display:flex;gap:18px;font-size:12px;color:var(--muted);
  font-variant-numeric:tabular-nums;flex-wrap:wrap}
.chart-summary .s b{color:var(--text);font-weight:600;font-size:13px}
.bar-legend{display:flex;gap:16px;flex-wrap:wrap;margin:0 0 6px;font-size:11px;color:var(--muted)}
.bar-legend span{display:flex;align-items:center;gap:6px}
.bar-legend i{width:10px;height:10px;border-radius:2px;display:inline-block}
/* bucket bar */
.bucket-bar{display:flex;gap:3px;align-items:flex-end;height:220px;padding:22px 4px 26px;
  position:relative}
.bucket{flex:1;min-width:18px;display:flex;flex-direction:column;justify-content:flex-end;
  cursor:pointer;position:relative;height:100%}
.bucket .bar{width:100%;border-radius:3px 3px 0 0;display:flex;flex-direction:column-reverse;
  justify-content:flex-end;overflow:hidden;transition:filter .12s}
.bucket:hover .bar{filter:brightness(1.25)}
.bucket .seg{width:100%}
/* 4 stacked segments, bottom→top: cache, input, reasoning, output */
.bucket .seg.cache{background:var(--c-cache)}
.bucket .seg.input{background:var(--c-input)}
.bucket .seg.reasoning{background:var(--c-reasoning)}
.bucket .seg.output{background:var(--c-output)}
.bucket.empty .bar{display:none}
/* Selected bar: each segment brightens toward its OWN hue (a uniform
   brightness filter used to wash input toward output's cyan). */
.bucket.selected .seg.cache{background:var(--c-cache-b)}
.bucket.selected .seg.input{background:var(--c-input-b)}
.bucket.selected .seg.reasoning{background:var(--c-reasoning-b)}
.bucket.selected .seg.output{background:var(--c-output-b)}
.bucket .label{position:absolute;bottom:-22px;left:50%;transform:translateX(-50%);
  font-size:10px;color:var(--muted);white-space:nowrap}
.bucket.selected .label{color:var(--accent2);font-weight:600}
.bucket .val{position:absolute;top:-18px;left:50%;transform:translateX(-50%);
  font-size:10px;color:var(--muted);white-space:nowrap;font-variant-numeric:tabular-nums;
  max-width:100%;overflow:hidden;text-overflow:clip;line-height:1}
.bucket.selected .val{color:var(--accent2);font-weight:600}

.donut-wrap{display:flex;align-items:center;gap:18px;flex-wrap:wrap}
.donut-legend{flex:1;min-width:160px;font-size:12px}
.donut-legend .row-l{display:flex;justify-content:space-between;padding:3px 0;
  border-bottom:1px dashed var(--border)}
.donut-legend .row-l:last-child{border-bottom:0}
.donut-legend .val{font-variant-numeric:tabular-nums}

table{width:100%;border-collapse:collapse;font-size:13px}
th,td{padding:8px 10px;text-align:left;border-bottom:1px solid var(--border);
  font-variant-numeric:tabular-nums;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;max-width:260px}
th{color:var(--muted);font-weight:600;font-size:11px;text-transform:uppercase;letter-spacing:.5px;
  position:sticky;top:0;background:var(--panel)}
tr:hover td{background:var(--panel2)}
td.num,th.num{text-align:right}
.badge{display:inline-block;padding:2px 8px;border-radius:999px;font-size:11px;
  background:var(--panel2);border:1px solid var(--border);color:var(--muted);margin-left:6px}

.tip{position:fixed;pointer-events:none;background:#000c;color:var(--text);
  border:1px solid var(--border);border-radius:6px;padding:8px 10px;font-size:12px;
  z-index:99;display:none;max-width:280px;box-shadow:0 8px 24px #000a}
.tip .t-title{font-weight:600;margin-bottom:4px}
.tip .t-row{display:flex;justify-content:space-between;gap:12px;font-variant-numeric:tabular-nums}
.tip .t-row span:last-child{color:var(--muted)}
.scroll{overflow:auto;max-height:380px}

.detail-header{display:flex;align-items:baseline;gap:12px;margin-bottom:10px;flex-wrap:wrap}
.detail-header .title{font-size:16px;font-weight:600}
.detail-header .sub{color:var(--muted);font-size:12px}
.detail-grid{display:grid;grid-template-columns:1fr 1fr;gap:14px}
@media(max-width:800px){.detail-grid{grid-template-columns:1fr}}
.empty-detail{padding:24px;text-align:center;color:var(--muted);font-size:13px}
"""

JS = r"""
const DATA = __DATA__;

// ---------- helpers ----------
const $ = sel => document.querySelector(sel);
const fmt = n => n==null?"-":
  n>=1e9 ? (n/1e9).toFixed(2)+"B" :
  n>=1e6 ? (n/1e6).toFixed(2)+"M" :
  n>=1e3 ? (n/1e3).toFixed(1)+"K" :
  Math.round(n).toString();
const money = n => n==null?"-":"$"+n.toFixed(2);
const pct = (a,b) => b? Math.round(100*a/b) : 0;
const dayKey = d => d.toISOString().slice(0,10);
// Compact label with at most 3 significant figures (for bar value labels).
const fmt3 = n => {
  if(n==null||isNaN(n)) return "";
  const a=Math.abs(n);
  if(a<1e3) return String(Math.round(n));
  for(const [div,suf] of [[1e9,"B"],[1e6,"M"],[1e3,"K"]]){
    if(a>=div){ const v=n/div;
      return (v>=100? v.toFixed(0) : v>=10? v.toFixed(1) : v.toFixed(2))+suf; }
  }
  return String(n);
};

const PALETTE = ["#4f8cff","#22d3ee","#a78bfa","#f472b6","#34d399","#fbbf24","#fb7185","#60a5fa","#f97316","#94a3b8"];
const colorFor = (i)=>PALETTE[i%PALETTE.length];

const tip = $("#tip");
function showTip(html,x,y){ tip.innerHTML=html; tip.style.display="block";
  const r=tip.getBoundingClientRect();
  tip.style.left=(x+14+r.width>window.innerWidth? x-r.width-10: x+14)+"px";
  tip.style.top=(y+14+r.height>window.innerHeight? y-r.height-10: y+14)+"px"; }
function hideTip(){ tip.style.display="none"; }

// ---------- time bucket helpers ----------
function weekKey(d){
  const dt=new Date(d); dt.setUTCHours(0,0,0,0);
  const dow=(dt.getUTCDay()+6)%7;
  dt.setUTCDate(dt.getUTCDate()-dow);
  return dt.toISOString().slice(0,10);
}
const monthKey = d => d.toISOString().slice(0,7);

// The window is anchored to the REAL today so the right edge is always the
// current date ("Today"), consistent across day/week/month. Pages page back
// from today. DATA_START/DATA_END bound the data for page-count + clamping.
// Session metadata lookup (title / provider) by id, for the detail table.
const META = {}; DATA.sessions.forEach(s=>META[s.id]=s);
// Per-message token events — the activity-level source of truth for buckets.
const EVENTS = DATA.events;
// Bucket by the day each message's tokens were CONSUMED (completion time).
const DATA_START = Math.min(...EVENTS.map(e=>e.ts));
const DATA_END = Math.max(...EVENTS.map(e=>e.ts));
const TODAY = Date.now();
const TODAY_END = (()=>{ const d=new Date(TODAY); d.setUTCHours(23,59,59,999); return d.getTime(); })();

// window size: {count} units ending on the anchor
const WINDOW = {
  day:   {count:28,  unit:"day",   label:"28 days",   keyFn:dayKey},
  week:  {count:21,  unit:"week",  label:"21 weeks",  keyFn:weekKey},
  month: {count:12,  unit:"month", label:"12 months", keyFn:monthKey},
};

const state = { range:"month", selected:null, exceedPage:0 };

// how many back-steps from today reach the oldest data
function oldestStep(){
  const w=WINDOW[state.range];
  const span=TODAY_END-DATA_START;
  if(span<=0) return 0;
  if(w.unit==="day")  return Math.round(span/86400000);
  if(w.unit==="week") return Math.round(span/(7*86400000));
  const e=new Date(TODAY_END), f=new Date(DATA_START);
  return (e.getUTCFullYear()*12+e.getUTCMonth())-(f.getUTCFullYear()*12+f.getUTCMonth());
}

// continuous window of {count} bucket keys ending on today,
// stepped back by state.exceedPage units. Always emits exactly `count`
// keys (zero-filled before the oldest data) so every page has the same
// number of equal-width bars and the right edge is always "Today".
function windowKeys(){
  const w=WINDOW[state.range];
  const base=Math.min(state.exceedPage||0, oldestStep());
  const end=new Date(TODAY);
  const keys=[];
  for(let i=0;i<w.count;i++){
    const n=i+base;
    const d=new Date(end);
    if(w.unit==="day")   d.setUTCDate(d.getUTCDate()-n);
    else if(w.unit==="week")  d.setUTCDate(d.getUTCDate()-n*7);
    else                    d.setUTCMonth(d.getUTCMonth()-n);
    keys.push(w.keyFn(d));
  }
  return keys.reverse();   // oldest → newest
}

// ---------- bucketize (split in-window / exceeded) ----------
// Iterates per-message events; each event's tokens land in the bucket of the
// day/week/month its completion timestamp falls in. Buckets keep their own
// events so the detail panel can recompute agent/model splits from real
// in-window activity.
function bucketize(){
  const w=WINDOW[state.range];
  const wKeys=windowKeys();
  const wSet=new Set(wKeys);
  const inMap=new Map(), exMap=new Map();
  // seed every window bucket so empty days/weeks/months still render
  wKeys.forEach(k=>inMap.set(k,{key:k, events:[]}));
  for(const e of EVENTS){
    const d=new Date(e.ts);
    const k=w.keyFn(d);
    const m = wSet.has(k) ? inMap : exMap;
    if(!m.has(k)) m.set(k,{key:k, events:[]});
    m.get(k).events.push(e);
  }
  const finalize=(m)=>[...m.values()].sort((a,b)=>a.key.localeCompare(b.key)).map(b=>{
    const t={input:0,output:0,reasoning:0,cache_read:0,cache_write:0};
    b.events.forEach(e=>{
      t.input+=e.i;t.output+=e.o;t.reasoning+=e.r;
      t.cache_read+=e.cr;t.cache_write+=e.cw;
    });
    t.cache=t.cache_read+t.cache_write;
    t.G=t.input+t.output+t.reasoning+t.cache;
    b.tokens=t;
    b.grand=t.G;
    return b;
  });
  return { inWin: finalize(inMap), exceeded: finalize(exMap) };
}

// ---------- KPIs (over in-window only) ----------
function renderKpis(inWin){
  let t={input:0,output:0,reasoning:0,cache_read:0,cache_write:0};
  const ids=new Set();
  inWin.forEach(b=>{
    t.input+=b.tokens.input;t.output+=b.tokens.output;t.reasoning+=b.tokens.reasoning;
    t.cache_read+=b.tokens.cache_read;t.cache_write+=b.tokens.cache_write;
    b.events.forEach(e=>ids.add(e.id));
  });
  t.count=ids.size;
  t.grand=t.input+t.output+t.reasoning+t.cache_read+t.cache_write;
  // Cost is only recorded at session level (per-message cost is 0), so use
  // the authoritative whole-database session total.
  const cost=DATA.totals.cost||0;
  const set=(id,v,sub)=>{ $(id).textContent=v; if(sub) $(id+"-sub").textContent=sub; };
  set("#kpi-sessions",t.count, "active in window");
  set("#kpi-grand",fmt(t.grand),"tokens in window");
  set("#kpi-input",fmt(t.input),pct(t.input,t.grand)+"% of total");
  set("#kpi-output",fmt(t.output),pct(t.output,t.grand)+"% of total");
  set("#kpi-reasoning",fmt(t.reasoning),pct(t.reasoning,t.grand)+"% of total");
  set("#kpi-cache",fmt(t.cache_read+t.cache_write),"read + write");
  set("#kpi-cost",money(cost),"all sessions (recorded)");
  set("#kpi-avg",fmt(t.count? t.grand/t.count:0),"tokens / active session");
}

// ---------- chart card header (title + summary + legend) ----------
function renderChartHead(inWin, exceeded){
  const rangeName = {day:"day",week:"week",month:"month"}[state.range];
  const w=WINDOW[state.range];
  let t={input:0,output:0}; const ids=new Set();
  inWin.forEach(b=>{
    t.input+=b.tokens.input;t.output+=b.tokens.output;
    b.events.forEach(e=>ids.add(e.id));
  });
  const grand=t.input+t.output;

  $("#chart-title").innerHTML =
    `Usage by <span class="accent">${rangeName}</span> <span style="color:var(--muted);font-weight:400;font-size:12px">(tokens consumed in each ${rangeName}, last ${w.label})</span>`;
  $("#chart-summary").innerHTML =
    `<span class="s"><b>${ids.size}</b> active sessions</span>
     <span class="s"><b>${fmt(grand)}</b> tokens</span>
     <span class="s"><b>${fmt(t.input)}</b> in</span>
     <span class="s"><b>${fmt(t.output)}</b> out</span>`;
}

// ---------- main bar (in-window buckets only) ----------
function renderBar(inWin){
  const el=$("#bucket-bar");
  const maxV=Math.max(1,...inWin.map(b=>b.grand));

  if(!inWin.length){
    el.innerHTML=`<div style="color:var(--muted);padding:40px;text-align:center;width:100%">No usage in the last ${WINDOW[state.range].label}.</div>`;
    return;
  }

  let html="";
  inWin.forEach(b=>{
    const empty=b.grand===0;
    const h=empty? 0 : Math.max(2,Math.round(100*b.grand/maxV));
    // 4 segments as % of grand; last segment (output) absorbs rounding drift
    const T=b.tokens, G=b.grand;
    const pCache=G? 100*T.cache/G:0, pIn=G? 100*T.input/G:0, pRea=G? 100*T.reasoning/G:0;
    const pOut=Math.max(0,100-pCache-pIn-pRea);
    const segs=[["cache",pCache],["input",pIn],["reasoning",pRea],["output",pOut]]
      .filter(s=>s[1]>0).map(s=>`<div class="seg ${s[0]}" style="height:${s[1]}%"></div>`).join("");
    const sel=state.selected===b.key?" selected":"";
    const label= state.range==="month" ? b.key
              : state.range==="week"  ? b.key.slice(5)
              : b.key.slice(5);
    html+=`<div class="bucket${sel}${empty?" empty":""}" data-key="${b.key}">
      ${empty?"":`<div class="val" title="${b.grand.toLocaleString()}">${fmt3(b.grand)}</div>`}
      <div class="bar" style="height:${h}%">${segs}</div>
      <div class="label">${label}</div></div>`;
  });
  el.innerHTML=html;

  el.querySelectorAll(".bucket").forEach(el2=>{
    const key=el2.dataset.key;
    const b=inWin.find(x=>x.key===key);
    el2.addEventListener("click",()=>{
      state.selected=(state.selected===key? null : key);
      renderAll();
    });
    el2.addEventListener("mousemove",ev=>{
      const ids=new Set(b.events.map(e=>e.id)).size;
      const dot=c=>`<span style="display:inline-block;width:9px;height:9px;border-radius:2px;background:${c};margin-right:6px"></span>`;
      showTip(`<div class="t-title">${b.key}</div>
        <div class="t-row"><span>${dot('var(--c-cache)')}Cache (R+W)</span><span>${fmt(b.tokens.cache)}</span></div>
        <div class="t-row"><span>${dot('var(--c-input)')}Input</span><span>${fmt(b.tokens.input)}</span></div>
        <div class="t-row"><span>${dot('var(--c-reasoning)')}Reasoning</span><span>${fmt(b.tokens.reasoning)}</span></div>
        <div class="t-row"><span>${dot('var(--c-output)')}Output</span><span>${fmt(b.tokens.output)}</span></div>
        <div class="t-row"><span>Grand</span><span>${fmt(b.grand)}</span></div>
        <div class="t-row"><span>Active sessions</span><span>${ids}</span></div>
        <div class="t-row"><span></span><span style="color:var(--accent2)">click for details</span></div>`,
        ev.clientX,ev.clientY);
    });
    el2.addEventListener("mouseleave",hideTip);
  });
}

// ---------- window navigator: [‹ Prev] Today [Next ›] · page x of y ----------
// The window is anchored to today, so the anchor is always "Today" and the
// right edge is the current date in every range. Prev/Next page back and
// forward by one window (a full count of units) between today and the oldest data.
function renderNav(){
  const pill=$("#exceeds-pill");
  const w=WINDOW[state.range];
  const base=state.exceedPage||0;

  const totalBack=oldestStep();
  const pages=Math.max(1,Math.ceil(totalBack/w.count));
  const page=base/w.count+1;
  const canNext=base>0;          // can step forward (toward today)
  const canPrev=page<pages;      // more pages further back

  pill.classList.remove("hidden");
  pill.innerHTML=`
    <button id="ex-prev" ${canPrev?"":"disabled"} title="Older">‹ Prev</button>
    <button class="anchor latest" id="ex-today" title="Jump to the latest page (ends on today)">Today</button>
    <button id="ex-next" ${canNext?"":"disabled"} title="Newer">Next ›</button>
    <span class="page">page ${page} of ${pages}</span>`;

  pill.querySelector("#ex-prev").addEventListener("click",()=>{
    if(canPrev){ state.exceedPage+=w.count; state.selected=null; renderAll(); }
  });
  pill.querySelector("#ex-next").addEventListener("click",()=>{
    if(canNext){ state.exceedPage=Math.max(0,state.exceedPage-w.count); state.selected=null; renderAll(); }
  });
  // "Today" always jumps to the latest page (no-op if already there)
  pill.querySelector("#ex-today").addEventListener("click",()=>{
    state.exceedPage=0; state.selected=null; renderAll();
  });
}

// ---------- details: selected bucket, or aggregate of all shown bars ----------
// Aggregates per-session activity from the in-range per-message events, so
// each conversation's tokens are the amount actually CONSUMED in the range.
function renderDetails(){
  const el=$("#details");
  const {inWin, exceeded}=bucketize();
  let events, title, sub;
  if(state.selected){
    const b=[...inWin, ...exceeded].find(x=>x.key===state.selected);
    if(!b){ el.innerHTML=""; return; }
    events=b.events;
    title=b.key;
    sub=`${fmt(b.grand)} tokens consumed in this ${state.range}`;
  } else {
    events=[].concat(...inWin.map(b=>b.events));
    if(!events.length){
      el.innerHTML=`<div class="empty-detail">No usage in the last ${WINDOW[state.range].label}.</div>`;
      return;
    }
    const rangeName={day:"day",week:"week",month:"month"}[state.range];
    title=`All ${inWin.length} ${rangeName}s shown`;
    const tot=events.reduce((a,e)=>a+e.i+e.o+e.r+e.cr+e.cw,0);
    sub=`${fmt(tot)} tokens consumed across the window`;
  }

  // aggregate per (session × agent × model) — a single session can run several
  // models (you can switch mid-conversation), so group by the per-message model
  // that actually ran each turn, not the stale session-level model.
  const per=new Map();
  events.forEach(e=>{
    const mk=(e.provider||"unknown")+"/"+(e.model||"unknown");
    const k=e.id+"|"+(e.agent||"unknown")+"|"+mk;
    if(!per.has(k)) per.set(k,{id:e.id, agent:e.agent||"unknown",
                               prov:e.provider||"unknown", model:e.model||"unknown",
                               i:0,o:0,r:0,cr:0,cw:0});
    const x=per.get(k);
    x.i+=e.i;x.o+=e.o;x.r+=e.r;x.cr+=e.cr;x.cw+=e.cw;
  });
  const rows=[...per.values()].map(x=>{
    const m=META[x.id]||{};
    return { ...x, title:m.title||"(untitled)",
             grand:x.i+x.o+x.r+x.cr+x.cw };
  }).sort((a,b)=>b.grand-a.grand);

  // donuts from in-range activity (per-message model/provider)
  const byAgent=new Map(), byModel=new Map();
  rows.forEach(r=>{
    let a=byAgent.get(r.agent)||{value:0,count:0}; a.value+=r.grand;a.count++; byAgent.set(r.agent,a);
    const mk=r.prov+"/"+r.model;
    let mo=byModel.get(mk)||{value:0,count:0}; mo.value+=r.grand;mo.count++; byModel.set(mk,mo);
  });
  // Filter out zero-value entries: a 0% slice would steal a color index (so a
  // 100% slice paints with the wrong color) and show a spurious "0%" legend row.
  const agentData=[...byAgent.entries()].map(([k,v])=>({label:k,...v})).filter(d=>d.value>0).sort((a,b)=>b.value-a.value);
  const modelData=[...byModel.entries()].map(([k,v])=>({label:k,...v})).filter(d=>d.value>0).sort((a,b)=>b.value-a.value);

  const grandTotal=rows.reduce((a,r)=>a+r.grand,0);

  el.innerHTML=`
    <div class="detail-header">
      <div class="title">${title}</div>
      <div class="sub">${sub}</div>
    </div>
    <div class="detail-grid">
      <div class="card"><h3>By agent</h3>
        <div class="donut-wrap"><div id="d-agent"></div><div class="donut-legend" id="d-agent-legend"></div></div>
      </div>
      <div class="card"><h3>By model</h3>
        <div class="donut-wrap"><div id="d-model"></div><div class="donut-legend" id="d-model-legend"></div></div>
      </div>
    </div>
    <div class="card" style="margin-top:14px"><h3>Sessions active in range (${rows.length}) \u00b7 tokens consumed in this range <span style="color:var(--muted);font-weight:400;font-size:11px">(a session that used several models appears once per model)</span></h3>
      <div class="scroll"><table><thead><tr>
        <th>Session</th><th>Agent</th><th>Model (per turn)</th>
        <th class="num">Input</th><th class="num">Output</th>
        <th class="num">Reasoning</th><th class="num">Cache R/W</th>
        <th class="num">Consumed</th>
      </tr></thead><tbody>`+
      rows.map(r=>{
        return `<tr>
          <td title="${r.id}">${r.title}</td>
          <td><span class="badge">${r.agent}</span></td>
          <td>${r.prov}/${r.model}</td>
          <td class="num">${fmt(r.i)}</td>
          <td class="num">${fmt(r.o)}</td>
          <td class="num">${fmt(r.r)}</td>
          <td class="num">${fmt(r.cr+r.cw)}</td>
          <td class="num" style="font-weight:600">${fmt(r.grand)}<span style="color:var(--muted);font-weight:400"> · ${pct(r.grand,grandTotal)}%</span></td>
        </tr>`;
      }).join("")+
      `</tbody></table></div>
    </div>`;
  donut($("#d-agent"),agentData); donutLegend($("#d-agent-legend"),agentData);
  donut($("#d-model"),modelData); donutLegend($("#d-model-legend"),modelData);
}

// ---------- donut ----------
function donut(el,data){
  const W=200,H=200,cx=W/2,cy=H/2,R=78,r=48;
  let total=0; data.forEach(d=>total+=d.value);
  if(total===0){el.innerHTML=`<svg viewBox="0 0 ${W} ${H}"></svg>`;return;}
  const nSlices=data.filter(d=>d.value>0).length;
  let a0=-Math.PI/2;
  let svg=`<svg viewBox="0 0 ${W} ${H}" width="${W}" height="${H}">`;
  data.forEach((d,i)=>{
    const frac=d.value/total;
    const full=nSlices===1 || frac>=0.9999;   // (effectively) the only slice
    const color=colorFor(i);
    if(full){
      // A single 100% slice: draw a complete ring (two half-arcs), since a
      // 360° arc would otherwise degenerate to a zero-length line.
      const rr=cx+r, RR=cx+R;
      svg+=`<path d="M ${cx} ${cy-R} A ${R} ${R} 0 1 1 ${cx} ${cy+R} A ${R} ${R} 0 1 1 ${cx} ${cy-R} Z
        M ${cx} ${cy-r} A ${r} ${r} 0 1 0 ${cx} ${cy+r} A ${r} ${r} 0 1 0 ${cx} ${cy-r} Z"
        fill-rule="evenodd" fill="${color}" data-i="${i}" class="dslice"/>`;
      return;
    }
    const a1=a0+2*Math.PI*frac;
    const large=(a1-a0)>Math.PI?1:0;
    const x0=cx+R*Math.cos(a0),y0=cy+R*Math.sin(a0);
    const x1=cx+R*Math.cos(a1),y1=cy+R*Math.sin(a1);
    const x2=cx+r*Math.cos(a1),y2=cy+r*Math.sin(a1);
    const x3=cx+r*Math.cos(a0),y3=cy+r*Math.sin(a0);
    svg+=`<path d="M ${x0} ${y0} A ${R} ${R} 0 ${large} 1 ${x1} ${y1}
      L ${x2} ${y2} A ${r} ${r} 0 ${large} 0 ${x3} ${y3} Z"
      fill="${color}" stroke="var(--bg)" stroke-width="2" data-i="${i}" class="dslice"/>`;
    a0=a1;
  });
  svg+=`<text x="${cx}" y="${cy-4}" text-anchor="middle" style="fill:var(--text);font-size:17px;font-weight:600">${fmt(total)}</text>`;
  svg+=`<text x="${cx}" y="${cy+15}" text-anchor="middle" style="fill:var(--muted);font-size:11px">tokens</text>`;
  svg+="</svg>";
  el.innerHTML=svg;
  el.querySelectorAll(".dslice").forEach(p=>{
    p.addEventListener("mousemove",ev=>{
      const d=data[+p.dataset.i];
      showTip(`<div class="t-title">${d.label}</div>
        <div class="t-row"><span>Tokens</span><span>${fmt(d.value)}</span></div>
        <div class="t-row"><span>Share</span><span>${pct(d.value,total)}%</span></div>
        <div class="t-row"><span>Sessions</span><span>${d.count}</span></div>`,ev.clientX,ev.clientY);
    });
    p.addEventListener("mouseleave",hideTip);
  });
}
function donutLegend(el,data){
  let total=0; data.forEach(d=>total+=d.value);
  el.innerHTML=data.map((d,i)=>`<div class="row-l">
    <span><span style="display:inline-block;width:10px;height:10px;border-radius:2px;background:${colorFor(i)};margin-right:6px"></span>${d.label}</span>
    <span class="val">${fmt(d.value)} · ${pct(d.value,total)}%</span></div>`).join("");
}

// ---------- range buttons ----------
function renderRangeBtns(){
  document.querySelectorAll(".range-btns button").forEach(b=>{
    b.classList.toggle("active", b.dataset.range===state.range);
  });
}

function renderAll(){
  const {inWin, exceeded}=bucketize();
  renderRangeBtns();
  renderKpis(inWin);
  renderChartHead(inWin, exceeded);
  renderBar(inWin);
  renderNav();
  renderDetails();
}

document.querySelectorAll(".range-btns button").forEach(b=>{
  b.addEventListener("click",()=>{
    state.range=b.dataset.range;
    state.selected=null;
    state.exceedPage=0;
    renderAll();
  });
});
const _st=$("#src-table"); if(_st) _st.textContent=DATA.src||DATA.table||"session";
const _su=$("#src-unit"); if(_su) _su.textContent=(DATA.mode==="activity"?"day":"session");
renderAll();
"""

HTML_TPL = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8"/>
<title>OpenCode Usage Dashboard</title>
<meta name="viewport" content="width=device-width,initial-scale=1"/>
<style>__CSS__</style>
</head>
<body>
<header>
  <h1>OpenCode Usage Dashboard</h1>
  <div class="sub">tokens consumed per <span id="src-unit">day</span>, from <code>opencode.db</code> · <code id="src-table">…</code></div>
</header>
<div class="wrap">

  <div class="row" style="grid-template-columns:repeat(8,1fr)">
    <div class="card kpi"><div class="label">Sessions</div><div class="value" id="kpi-sessions">0</div><div class="delta" id="kpi-sessions-sub"></div></div>
    <div class="card kpi"><div class="label">Total tokens</div><div class="value" id="kpi-grand">0</div><div class="delta" id="kpi-grand-sub"></div></div>
    <div class="card kpi"><div class="label">Input</div><div class="value" id="kpi-input">0</div><div class="delta" id="kpi-input-sub"></div></div>
    <div class="card kpi"><div class="label">Output</div><div class="value" id="kpi-output">0</div><div class="delta" id="kpi-output-sub"></div></div>
    <div class="card kpi"><div class="label">Reasoning</div><div class="value" id="kpi-reasoning">0</div><div class="delta" id="kpi-reasoning-sub"></div></div>
    <div class="card kpi"><div class="label">Cache</div><div class="value" id="kpi-cache">0</div><div class="delta" id="kpi-cache-sub"></div></div>
    <div class="card kpi"><div class="label">Cost</div><div class="value" id="kpi-cost">$0</div><div class="delta" id="kpi-cost-sub"></div></div>
    <div class="card kpi"><div class="label">Avg / session</div><div class="value" id="kpi-avg">0</div><div class="delta" id="kpi-avg-sub"></div></div>
  </div>

  <div class="toolbar">
    <div class="range-btns">
      <button data-range="day">Day</button>
      <button data-range="week">Week</button>
      <button data-range="month" class="active">Month</button>
    </div>
    <div class="exceeds-pill hidden" id="exceeds-pill"></div>
  </div>

  <div class="card">
    <div class="chart-head">
      <div class="title" id="chart-title">Usage by <span class="accent">month</span></div>
      <div class="chart-summary" id="chart-summary"></div>
    </div>
    <div class="bar-legend">
      <span><i style="background:var(--c-cache)"></i>Cache (R+W)</span>
      <span><i style="background:var(--c-input)"></i>Input</span>
      <span><i style="background:var(--c-reasoning)"></i>Reasoning</span>
      <span><i style="background:var(--c-output)"></i>Output</span>
    </div>
    <div id="bucket-bar" class="bucket-bar"></div>
  </div>

  <div class="card" style="margin-top:14px" id="details">
    <div class="empty-detail">Click a bar (or a paged bucket) above to see its details.</div>
  </div>

</div>
<div class="tip" id="tip"></div>
<script>__JS__</script>
</body>
</html>
"""


def build_html(data: dict) -> str:
    js = JS.replace(
        "__DATA__",
        json.dumps(
            {"totals": data["totals"], "sessions": data["sessions"],
             "events": data["events"], "mode": data["mode"],
             "src": data["src"], "table": data.get("table", "session")},
            separators=(",", ":"), ensure_ascii=False, default=str,
        ),
    )
    return HTML_TPL.replace("__CSS__", CSS).replace("__JS__", js)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    ap.add_argument("--db", default=DEFAULT_DB)
    ap.add_argument("--no-browser", action="store_true")
    ap.add_argument("--static", default=None)
    args = ap.parse_args()

    data = parse_db(args.db)
    html = build_html(data)

    if args.static:
        out = os.path.abspath(os.path.expanduser(args.static))
        with open(out, "w") as f:
            f.write(html)
        print(f"Wrote {out} ({os.path.getsize(out)/1024:.1f} KB)")
        if not args.no_browser:
            webbrowser.open(f"file://{out}")
        return

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path in ("/", "/index.html"):
                body = html.encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_response(404)
                self.end_headers()

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    url = f"http://127.0.0.1:{args.port}"
    print(f"OpenCode Usage Dashboard → {url}")
    print(f"DB: {args.db}")
    print(f"Sessions: {len(data['sessions'])}  Events: {len(data['events'])}  "
          f"Mode: {data['mode']}  Total tokens: {data['totals']['grand']:,}")
    print("Press Ctrl+C to stop.")
    if not args.no_browser:
        webbrowser.open(url)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
