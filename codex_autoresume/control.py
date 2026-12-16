"""Local control API + built-in panel for the daemon.

A tiny 127.0.0.1-only HTTP server the in-app control surface (and any UI /
skill / curl) uses to read state and toggle per-thread guarding:

    GET  /                  -> built-in control panel (dark, Codex-styled)
    GET  /api/status        -> {paused, dry_run, quota, threads: [...]}
    POST /api/threads/<id>  -> {guard?, weekly?, model?, effort?}
    POST /api/pause         -> {paused: bool}
    POST /api/update        -> {confirm: true}  (self-update + restart)
    POST /api/stats/reset   -> {confirm: true}  (zero the resume counters)

All writes land in the watcher state file; the running daemon picks them up
on its next tick (live sync), so toggles take effect within seconds.
"""

from __future__ import annotations

import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .state import arm_thread, load_state, save_state
from . import __version__

# a card the user placed by hand keeps its slot this long, then rejoins
# the recency order of its pin group
ORDER_HOLD_SECONDS = 3600


def _ui_group_order(items, threads, now):
    """Order one pin group: held cards keep their slot, the rest follow
    recency, and never-placed cards (new conversations) stay on top."""
    unplaced, frozen, free = [], [], []
    for item in items:
        th = threads.get(item["id"])
        order = th.ui_order if th is not None else None
        if order is None:
            unplaced.append(item)
        elif (th.ui_order_at is not None
              and 0 <= now - th.ui_order_at < ORDER_HOLD_SECONDS):
            frozen.append(item)
        else:
            free.append(item)

    def recent(item):
        return -int(item.get("updated_ms") or 0)

    unplaced.sort(key=recent)
    free.sort(key=recent)
    placed = [i for i in items
              if threads.get(i["id"]) is not None
              and threads[i["id"]].ui_order is not None]
    placed.sort(key=lambda i: (threads[i["id"]].ui_order, recent(i)))
    slots = [None] * len(placed)
    slot_of = {item["id"]: idx for idx, item in enumerate(placed)}
    for item in sorted(frozen, key=lambda i: threads[i["id"]].ui_order):
        idx = slot_of.get(item["id"], 0)
        while idx < len(slots) and slots[idx] is not None:
            idx += 1
        if idx < len(slots):
            slots[idx] = item
        else:
            slots.append(item)
    fill = iter(free)
    for idx, item in enumerate(slots):
        if item is None:
            try:
                slots[idx] = next(fill)
            except StopIteration:
                pass
    return unplaced + [i for i in slots if i is not None]


PANEL_HTML = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Codex Guard Console</title>
<style>
:root{--bg:#171717;--card:#212121;--card2:#262626;--line:#2f2f2f;--fg:#f2f2f2;
--dim:#a3a3a3;--accent:#10a37f;--accent-soft:#14352c;--toast-fg:#24b189;--toast-bg:#0f2a23;
--warn:#e0a341;--danger:#e5534b;
--track:#2b2b2b;--hand:#f2f2f2;--hand2:#c9c9c9;--chipbg:#1a2a26;--chipbd:#2b453d;
--warnbg:#3a3320;--link:#7ec8ff;--tickmaj:#8b8b8b;--tickmin:#4a4a4a;
--hair:rgba(255,255,255,.075);
--hovbd:#3a4a45;--tipbg:rgba(33,33,33,.94);--tipfg:#e8e8e8;--swbg:#3a3a3a;--swknob:#e6e6e6;
--ph:#6e6e6e;--accent-rgb:16,163,127;--warn-rgb:224,163,65;--shadow:rgba(0,0,0,.45);
--reset:#c9a6ff;--face:rgba(255,255,255,.045);
--glass-card:linear-gradient(158deg,rgba(255,255,255,.055),rgba(255,255,255,.028) 46%,rgba(255,255,255,.016));
--glass-soft:linear-gradient(160deg,rgba(255,255,255,.05),rgba(255,255,255,.025));
--glass-btn:linear-gradient(165deg,rgba(255,255,255,.07),rgba(255,255,255,.03));
--glass-brd:rgba(255,255,255,.11);--glass-brd-soft:rgba(255,255,255,.075);
--glass-hi:inset 0 1px 0 rgba(255,255,255,.06);
--glass-shadow:0 12px 32px rgba(0,0,0,.30),0 2px 6px rgba(0,0,0,.18);
--glass-shadow-sm:0 6px 18px rgba(0,0,0,.22);
--lift-shadow:0 10px 26px rgba(0,0,0,.26);
--glass-solid:#1c1c1c;--blur:18px;--overlay:rgba(0,0,0,.5);
--modal-bg:rgba(33,33,33,.92);--inset:inset 0 1px 2px rgba(0,0,0,.22);
color-scheme:dark}
html.light,body.light{--bg:#f9f9f9;--card:#ffffff;--card2:#f1f1f1;--line:#e6e6e6;--fg:#0d0d0d;
--dim:#5d5d5d;--accent:#0d8a6a;--accent-soft:#e6f3ef;--toast-fg:#0a7358;--toast-bg:#e9f5f0;
--warn:#a9741f;--danger:#cf443c;
--track:#e8e8e8;--hand:#1a1a1a;--hand2:#666666;--chipbg:#edf5f2;--chipbd:#cfe4dc;
--warnbg:#f6ecd4;--link:#17749f;--tickmaj:#9a9a9a;--tickmin:#d9d9d9;
--hair:rgba(0,0,0,.08);
--hovbd:#c9d8d2;--tipbg:rgba(255,255,255,.96);--tipfg:#26343b;--swbg:#d0d0d0;--swknob:#ffffff;
--ph:#9a9a9a;--accent-rgb:13,138,106;--warn-rgb:169,116,31;--shadow:rgba(23,42,50,.14);
--reset:#6a3fd1;--face:rgba(255,255,255,.62);
--glass-card:linear-gradient(158deg,rgba(255,255,255,.88),rgba(255,255,255,.74) 46%,rgba(255,255,255,.66));
--glass-soft:linear-gradient(160deg,rgba(255,255,255,.84),rgba(255,255,255,.68));
--glass-btn:linear-gradient(165deg,rgba(255,255,255,.96),rgba(255,255,255,.80));
--glass-brd:rgba(0,0,0,.075);--glass-brd-soft:rgba(0,0,0,.055);
--glass-hi:inset 0 1px 0 rgba(255,255,255,.95);
--glass-shadow:0 10px 28px rgba(0,0,0,.055),0 1px 3px rgba(0,0,0,.04);
--glass-shadow-sm:0 5px 16px rgba(0,0,0,.04);
--lift-shadow:0 9px 24px rgba(0,0,0,.07);
--glass-solid:#ffffff;--blur:18px;--overlay:rgba(0,0,0,.22);
--modal-bg:rgba(255,255,255,.94);--inset:inset 0 1px 2px rgba(0,0,0,.05);
color-scheme:light}
*{box-sizing:border-box;margin:0;padding:0}
html{background:var(--bg);transition:background-color .35s ease}
body{background:transparent;color:var(--fg);font:14px/1.55 -apple-system,"Segoe UI",
"Microsoft YaHei",sans-serif;padding:20px 18px 44px;max-width:940px;margin:0 auto;
-webkit-font-smoothing:antialiased;position:relative;z-index:0}
body:before{content:"";position:fixed;inset:0;z-index:-1;pointer-events:none;
background:radial-gradient(120% 70% at 50% -18%,rgba(255,255,255,.05),transparent 62%)}
html.light body:before,body.light:before{
background:radial-gradient(120% 70% at 50% -18%,rgba(255,255,255,.85),transparent 62%)}
body.theming,body.theming *{transition:background-color .35s ease,color .35s ease,
border-color .35s ease,box-shadow .35s ease,stroke .35s ease,fill .35s ease}
header{display:flex;align-items:center;gap:12px;margin-bottom:16px;
animation:rise .4s ease both}
@keyframes rise{from{opacity:0;transform:translateY(8px)}
to{opacity:1;transform:none}}
.logo{width:38px;height:38px;border-radius:11px;background:linear-gradient(135deg,
#10a37f,#0a6e56);display:flex;align-items:center;justify-content:center;
border:1px solid rgba(255,255,255,.14);
box-shadow:0 2px 10px rgba(var(--accent-rgb),.22),
inset 0 1px 0 rgba(255,255,255,.18)}
.logo svg{width:22px;height:22px}
.logowrap{position:relative;flex:none;line-height:0}
button.logo{border:1px solid rgba(255,255,255,.14);padding:0;cursor:default;
background:linear-gradient(135deg,#10a37f,#0a6e56)}
button.logo:hover,button.logo:active{transform:none;
box-shadow:0 2px 10px rgba(var(--accent-rgb),.22),
inset 0 1px 0 rgba(255,255,255,.18)}
.logowrap.upd button.logo{cursor:pointer}
.logowrap.upd button.logo:hover{filter:brightness(1.06);
box-shadow:0 4px 14px rgba(var(--accent-rgb),.3),
inset 0 1px 0 rgba(255,255,255,.22)}
button.logo:focus-visible{outline:2px solid var(--accent);outline-offset:3px}
.upddot{display:none;position:absolute;top:-2px;right:-2px;width:11px;height:11px;
border-radius:50%;background:#ff4d4f;border:2px solid var(--bg);
animation:updpulse 2s infinite}
.logowrap.upd .upddot{display:block}
@keyframes updpulse{0%{box-shadow:0 0 0 0 rgba(255,77,79,.55)}
70%{box-shadow:0 0 0 7px rgba(255,77,79,0)}100%{box-shadow:0 0 0 0 rgba(255,77,79,0)}}
#updOverlay{position:fixed;inset:0;background:var(--overlay);display:none;
align-items:center;justify-content:center;z-index:10000;padding:20px;
-webkit-backdrop-filter:blur(9px) saturate(125%);backdrop-filter:blur(9px) saturate(125%)}
#updOverlay.show{display:flex;animation:ovIn .2s ease}
@keyframes ovIn{from{opacity:0}to{opacity:1}}
.modal{background:var(--modal-bg);border:1px solid var(--glass-brd);border-radius:18px;
padding:20px 22px;max-width:430px;width:100%;box-shadow:var(--glass-shadow),var(--glass-hi);
-webkit-backdrop-filter:blur(var(--blur)) saturate(150%);
backdrop-filter:blur(var(--blur)) saturate(150%);
animation:modalIn .26s cubic-bezier(.2,.9,.3,1.1)}
@keyframes modalIn{from{opacity:0;transform:translateY(12px) scale(.97)}
to{opacity:1;transform:none}}
.mtitle{font-size:16px;font-weight:650;margin-bottom:10px}
.mver{display:flex;align-items:center;gap:10px;font-size:13px;
color:var(--dim);margin-bottom:10px}
.mver b{color:var(--accent);font-size:14px}
.mnote{font-size:12.5px;color:var(--dim);line-height:1.7;margin-bottom:16px}
.mbtns{display:flex;justify-content:flex-end;gap:9px}
.mbtns button{padding:7px 14px;border-radius:9px;font-size:13px;cursor:pointer}
.mbtns .primary{background:linear-gradient(165deg,#0c7f62,#075a47);
border-color:rgba(255,255,255,.22);color:#fff;font-weight:600;
box-shadow:var(--glass-hi),0 8px 22px rgba(var(--accent-rgb),.3)}
.mbtns button:disabled{opacity:.55;cursor:default}
h1{font-size:17px;font-weight:650;letter-spacing:.2px}
.hrow{display:flex;align-items:baseline;gap:7px}
.ver{font-size:11px;font-weight:500;color:var(--dim);opacity:.72;letter-spacing:.2px}
.sub{font-size:12px;color:var(--dim);margin-top:1px}
.hright{margin-left:auto;display:flex;gap:8px;align-items:center}
.chip{font-size:12px;border-radius:999px;padding:4px 12px;font-weight:600;
border:1px solid var(--glass-brd-soft);color:var(--dim);background:var(--glass-soft);
-webkit-backdrop-filter:blur(10px) saturate(140%);backdrop-filter:blur(10px) saturate(140%);
box-shadow:var(--glass-hi)}
.chip.dry{border-color:rgba(var(--warn-rgb),.5);color:var(--warn)}
.card{background:var(--glass-card);border:1px solid var(--glass-brd);border-radius:18px;
padding:16px 18px;margin-bottom:13px;box-shadow:var(--glass-shadow),var(--glass-hi);
-webkit-backdrop-filter:blur(var(--blur)) saturate(150%);
backdrop-filter:blur(var(--blur)) saturate(150%);
animation:rise .5s .05s ease both}
.hero{display:grid;grid-template-columns:auto minmax(0,1fr);gap:24px;align-items:center}
.ringcol{display:flex;flex-direction:column;align-items:center;gap:14px;min-width:0}
.ringrow{display:flex;gap:18px}
.ringwrap{display:flex;flex-direction:column;align-items:center;gap:5px;min-width:0}
.ring{position:relative;width:92px;height:92px}
.ring svg{width:92px;height:92px;display:block}
.ring .track{fill:none;stroke:var(--track);stroke-width:8}
.ring .rarc{position:absolute;inset:0;border-radius:50%;
-webkit-mask-image:radial-gradient(closest-side,#0000 calc(100% - 9.68px),#000 calc(100% - 9.68px)),conic-gradient(from 0deg,#000 calc(var(--p)*3.6deg),#0000 0);
-webkit-mask-composite:source-in;
mask-image:radial-gradient(closest-side,#0000 calc(100% - 9.68px),#000 calc(100% - 9.68px)),conic-gradient(from 0deg,#000 calc(var(--p)*3.6deg),#0000 0);
mask-composite:intersect}
.ring .rcap{position:absolute;width:9.68px;height:9.68px;border-radius:50%}
.ring .pct{position:absolute;inset:0;display:flex;align-items:center;
flex-direction:column;justify-content:center;font-size:16px;font-weight:700;
font-variant-numeric:tabular-nums}
.ring .pct small{font-size:11px;font-weight:500;color:var(--dim)}
.ringlbl{font-size:12px;color:var(--dim)}
.ringreset{font-size:10.5px;color:var(--dim);text-align:center;line-height:1.35}
.hinfo{min-width:0;display:flex;flex-direction:column;gap:7px}
.hrows,#newsHost{min-width:0;display:flex;flex-direction:column;gap:7px}
@media (max-width:460px){
.hero{grid-template-columns:1fr;gap:20px}
.ringcol{width:100%}}
.kv{display:flex;justify-content:space-between;font-size:13px;color:var(--dim);
border-bottom:1px solid var(--hair);padding-bottom:5px;gap:12px;
font-variant-numeric:tabular-nums}
.kv b{color:var(--fg);font-weight:600;text-align:right}
.kv{align-items:center}
.kv>span:first-child{flex:none;white-space:nowrap}
.kv>span:last-child{flex:1;min-width:0;text-align:right;white-space:normal;overflow-wrap:anywhere}
.newsbox{min-width:0;max-height:180px;overflow-y:auto;
background:var(--face);border:1px solid var(--glass-brd-soft);border-radius:14px;
padding:9px 13px;font-size:12px;line-height:1.8;font-family:Consolas,
"Courier New",monospace;text-align:left;box-shadow:var(--inset);
scrollbar-width:thin;scrollbar-color:var(--line) transparent}
.newsbox::-webkit-scrollbar{width:8px}
.newsbox::-webkit-scrollbar-track{background:transparent}
.newsbox::-webkit-scrollbar-thumb{background:var(--line);border-radius:8px;
border:1px solid transparent;background-clip:padding-box}
.newsbox::-webkit-scrollbar-thumb:hover{background:var(--hovbd);
background-clip:padding-box}
.newsbox .nl{white-space:normal;overflow-wrap:anywhere}
.nlsw{display:inline-flex;gap:2px;background:var(--card2);
border:1px solid var(--line);border-radius:8px;padding:2px}
.nlsw button{border:0;background:transparent;color:var(--dim);font-size:11px;
padding:1px 8px;border-radius:6px;cursor:pointer;font-family:inherit}
.nlsw button.on{background:var(--glass-btn);color:var(--fg)}
.newsbox .nl.ev{display:flex;gap:8px;align-items:baseline;font-size:12px}
.newsbox .nl.ev .d{color:var(--dim);font-weight:600;font-size:11px;
background:none;border:0;padding:0;margin:0}
.newsbox .nl.ev .et{min-width:0;overflow-wrap:anywhere}
.newsbox .et.acc{color:var(--accent)}
.newsbox .et.warn{color:var(--warn)}
.newsbox .et.danger{color:var(--danger)}
.newsbox .et.dim{color:var(--dim)}
.clockwrap{display:flex;flex-direction:column;align-items:center;gap:4px;width:92px}
.cface{width:92px;height:92px;display:block}
.cfacebg{fill:var(--card2);stroke:var(--line);stroke-width:1.2}
.chand{stroke:var(--hand);stroke-width:3.4;stroke-linecap:round}
.chandm{stroke:var(--hand2);stroke-width:2.4;stroke-linecap:round}
.tick{stroke:var(--tickmin);stroke-width:1.3;stroke-linecap:round}
.tickmaj{stroke:var(--tickmaj);stroke-width:2.4;stroke-linecap:round}
.chands{stroke:var(--accent);stroke-width:1.4;stroke-linecap:round}
.cdot{fill:var(--accent)}
.clocklbl{font-size:10.5px;color:var(--dim);text-align:center;
line-height:1.4;white-space:nowrap}
.clocklbl b{color:var(--fg);font-weight:600;font-size:11px;
font-variant-numeric:tabular-nums}
.newsbox .d{color:var(--accent);font-weight:700;flex:none;
white-space:nowrap;display:inline-block;
background:var(--chipbg);border:1px solid var(--chipbd);border-radius:6px;
padding:0 6px;margin-right:10px;font-variant-numeric:tabular-nums}
.hl-ok{color:var(--accent);font-weight:600}
.hl-warn{color:var(--warn);font-weight:600}
.hl-t{color:var(--link)}
.hl-reset{font-weight:700}
.hl-reset .rl:nth-child(5n+1){color:var(--danger)}
.hl-reset .rl:nth-child(5n+2){color:var(--warn)}
.hl-reset .rl:nth-child(5n+3){color:var(--accent)}
.hl-reset .rl:nth-child(5n+4){color:var(--link)}
.hl-reset .rl:nth-child(5n){color:var(--reset)}
.chip{white-space:nowrap}
.kv .ok{color:var(--accent)} .kv .bad{color:var(--danger)} .kv .eta{color:var(--warn)}
.kv .cexp{color:var(--dim);font-weight:400;font-size:12px;margin-left:8px;
white-space:nowrap;cursor:help}
.kv .ok,.kv .eta{transition:color .4s ease}
button{background:var(--glass-btn);border:1px solid var(--glass-brd-soft);color:var(--fg);
border-radius:10px;padding:7px 16px;font-size:13px;cursor:pointer;
-webkit-backdrop-filter:blur(12px) saturate(150%);backdrop-filter:blur(12px) saturate(150%);
box-shadow:var(--glass-hi),0 2px 8px rgba(0,0,0,.12);
transition:border-color .18s ease,transform .16s ease,box-shadow .22s ease,filter .2s ease}
button:hover{border-color:rgba(var(--accent-rgb),.4);transform:translateY(-1px);
box-shadow:var(--glass-hi),var(--lift-shadow)}
button:active{transform:scale(.97)}
button:focus-visible{outline:2px solid rgba(var(--accent-rgb),.65);outline-offset:2px}
.btn-pause{padding:0 14px;font-size:12px;border-radius:999px;color:var(--dim);
background:var(--glass-soft);border:1px solid var(--glass-brd-soft);
box-shadow:none;letter-spacing:.3px;display:inline-flex;align-items:center;
justify-content:center;gap:6px;min-width:112px;height:26px;line-height:1;
white-space:nowrap}
.btn-pause svg{width:12px;height:12px;flex:none;display:block}
.btn-pause:hover{color:var(--fg);border-color:var(--glass-brd);
box-shadow:var(--glass-hi)}
.btn-mini{padding:5px 10px;font-size:12px;border-radius:9px}
.btn-mini.theme,.btn-mini.icon{width:32px;min-width:32px;padding:0;height:26px;
display:inline-flex;align-items:center;justify-content:center;color:var(--dim);
border-radius:8px}
.btn-mini.theme:hover,.btn-mini.icon:hover{color:var(--fg);border-color:var(--glass-brd)}
.btn-mini.theme svg{display:none}
.btn-mini.theme[data-mode="auto"] .ic-auto,
.btn-mini.theme[data-mode="light"] .ic-sun,
.btn-mini.theme[data-mode="dark"] .ic-moon{display:block}
.sect{display:flex;align-items:center;gap:8px;font-size:12px;color:var(--dim);
text-transform:uppercase;letter-spacing:1px;margin:18px 2px 10px}
.sect:after{content:"";flex:1;height:1px;
background:linear-gradient(90deg,var(--line),transparent)}
#recentLimit{letter-spacing:normal;text-transform:none}
#recentLimit .ddbtn{min-width:58px;padding-block:3px}
#recentLimit .ddmenu{min-width:76px}
.tcard{position:relative;background:var(--glass-soft);border:1px solid var(--glass-brd-soft);border-radius:16px;
padding:13px 16px;margin-bottom:10px;box-shadow:var(--glass-hi),var(--glass-shadow-sm);
-webkit-backdrop-filter:blur(16px) saturate(150%);backdrop-filter:blur(16px) saturate(150%);
transition:border-color .18s,box-shadow .24s,transform .24s}
.tcard.guard{border-color:rgba(var(--accent-rgb),.36);
box-shadow:var(--glass-hi),0 2px 10px rgba(var(--accent-rgb),.08)}
.tcard:hover{border-color:var(--glass-brd);transform:translateY(-2px);
box-shadow:var(--glass-hi),var(--lift-shadow)}
.tcard.guard:hover{box-shadow:var(--glass-hi),0 4px 14px rgba(var(--accent-rgb),.12)}
/* an open dropdown must paint above the following cards */
.tcard.ddhost{position:relative;z-index:60}
.thead{display:flex;align-items:center;gap:9px}
.dot{width:8px;height:8px;border-radius:50%;background:var(--tickmaj);flex:none}
.tcard.guard .dot{background:var(--accent);
animation:pulse 2s infinite}
@keyframes pulse{0%,100%{opacity:1}50%{opacity:.45}}
.ttl{font-weight:600;font-size:13.5px;white-space:nowrap;overflow:hidden;
text-overflow:ellipsis;flex:1;min-width:0}
.tbadges{display:flex;align-items:center;gap:9px;flex:none}
.tbadges:empty{display:none}
.tacts{display:flex;align-items:center;gap:2px;flex:none}
/* narrow cards: badges drop under the title instead of squeezing it */
@media (max-width:460px){
.thead{flex-wrap:wrap;row-gap:7px}
.tacts{order:1}
.tbadges{order:2;flex:1 0 100%;margin-left:17px}}
.badge{font-size:10px;border-radius:6px;padding:1.5px 7px;font-weight:600;flex:none}
.badge.goal{background:rgba(var(--accent-rgb),.16);color:var(--accent);
border:1px solid rgba(var(--accent-rgb),.28)}
.badge.gstat{background:var(--warnbg);color:var(--warn);
border:1px solid rgba(var(--warn-rgb),.32)}
.badge.run{background:rgba(var(--accent-rgb),.16);color:var(--accent);
border:1px solid rgba(var(--accent-rgb),.28)}
/* one lifecycle pill per guarded card: quiet while idle, amber while parked,
   accent while moving, filled check when the goal is really done */
.badge.ph{font-weight:600;white-space:nowrap}
.badge.ph.dim{background:rgba(127,127,127,.11);color:var(--dim);
border:1px solid rgba(127,127,127,.22)}
.badge.ph.warn{background:var(--warnbg);color:var(--warn);
border:1px solid rgba(var(--warn-rgb),.32)}
.badge.ph.acc{background:rgba(var(--accent-rgb),.16);color:var(--accent);
border:1px solid rgba(var(--accent-rgb),.28)}
.badge.ph.done{background:rgba(var(--accent-rgb),.2);color:var(--accent);
border:1px solid rgba(var(--accent-rgb),.5);font-weight:700}
/* hover-only card actions live in the right gutter: no layout shift, no
   permanent chrome; a pinned card keeps its pin lit */
.iconbtn{position:relative;display:inline-flex;align-items:center;justify-content:center;
width:18px;height:18px;padding:0;border:none;background:none;box-shadow:none;
-webkit-backdrop-filter:none;backdrop-filter:none;color:var(--dim);border-radius:5px;
opacity:0;flex:none;cursor:pointer;
transition:opacity .15s ease,color .15s ease,background .15s ease}
.iconbtn:hover{color:var(--fg);background:rgba(127,127,127,.13);
border:none;box-shadow:none;transform:none}
.iconbtn:active{transform:none}
.iconbtn:focus-visible{opacity:1;outline:2px solid rgba(var(--accent-rgb),.65);
outline-offset:1px}
.iconbtn svg{width:13px;height:13px;display:block;pointer-events:none}
.tcard:hover .iconbtn{opacity:.5}
.tcard:hover .iconbtn:hover{opacity:1}
.tcard .pinbtn{transition:opacity .15s ease,color .15s ease,background .15s ease,
transform .2s cubic-bezier(.34,1.56,.64,1)}
.tcard .pinbtn svg{transition:fill-opacity .18s ease}
.tcard .pinbtn.on{opacity:1;color:var(--accent)}
.tcard .pinbtn.on svg{fill:currentColor;fill-opacity:.22}
.tcard .grip{cursor:grab;touch-action:none}
.tcard .grip:active{cursor:grabbing}
body.dragging{cursor:grabbing;user-select:none}
body.dragging .tcard:hover{transform:none;
box-shadow:var(--glass-hi),var(--glass-shadow-sm)}
body.dragging .tcard:hover .iconbtn{opacity:.5}
body.dragging .tcard .tipn:after{opacity:0!important}
/* the lifted card itself follows the pointer; the gap it leaves behind is a
   quiet slot, and the rest of the list slides into place around it */
.tcard.drag-card{position:fixed!important;top:0;z-index:900;margin:0;
transition:none!important;pointer-events:none;cursor:grabbing;
box-shadow:0 22px 44px rgba(0,0,0,.24),0 4px 14px rgba(0,0,0,.14),
var(--glass-hi)}
.tcard.drag-card:hover{transform:none}
.tcard.drag-card.pin-flip{border-color:rgba(var(--accent-rgb),.55)}
.dragph{flex:none;border-radius:16px;margin-bottom:10px;
background:rgba(var(--accent-rgb),.05);
box-shadow:inset 0 0 0 1px rgba(var(--accent-rgb),.16);
transition:background .2s ease,box-shadow .2s ease}
/* the only line between the pinned shelf and the rest of the list */
.pinsplit{height:1px;margin:13px 5px 11px;
background:linear-gradient(90deg,transparent,var(--line) 18%,var(--line) 82%,transparent)}
.meta{font-size:11.5px;color:var(--dim);margin:5px 0 11px 17px}
.meta em{font-style:normal;color:var(--dim)}
.controls{display:flex;gap:11px;align-items:center;flex-wrap:wrap;
padding-left:17px;border-top:1px solid var(--line);padding-top:11px}
.controls2{display:flex;gap:11px;align-items:center;flex-wrap:wrap;
padding-left:17px;margin-top:9px}
.ctl{display:flex;align-items:center;gap:7px;position:relative}
.ctl label{font-size:12px;color:var(--dim)}
.tip{position:relative;cursor:help}
.tip:after,.tipn:after{content:attr(data-tip);position:absolute;bottom:calc(100% + 8px);
left:50%;transform:translateX(-50%);background:var(--tipbg);color:var(--tipfg);
font-size:11.5px;line-height:1.5;padding:7px 11px;border-radius:10px;
white-space:normal;width:220px;border:1px solid var(--glass-brd-soft);
-webkit-backdrop-filter:blur(16px) saturate(160%);
backdrop-filter:blur(16px) saturate(160%);
box-shadow:0 14px 34px var(--shadow),var(--glass-hi);opacity:0;pointer-events:none;
transition:opacity .16s ease;z-index:9999;text-align:left}
.tip:hover:after,.tipn:hover:after{opacity:1}
.ctl:has(.dd.open):after{display:none}
.tipn{position:relative;cursor:default}
.tip.end:after,.tipn.end:after{left:auto;right:-8px;transform:none}
.tip.start:after{left:-8px;transform:none}
.sw{position:relative;width:40px;height:22px;display:inline-block;flex:none}
.sw input{opacity:0;width:0;height:0}
.sw i{position:absolute;inset:0;background:var(--swbg);border-radius:999px;
border:1px solid var(--glass-brd-soft);box-shadow:inset 0 1px 3px rgba(0,0,0,.2);
transition:background .25s ease,box-shadow .25s ease;cursor:pointer}
.sw i:before{content:"";position:absolute;width:16px;height:16px;border-radius:50%;
background:var(--swknob);top:2px;left:3px;
box-shadow:0 2px 6px rgba(0,0,0,.3),inset 0 1px 0 rgba(255,255,255,.85);
transition:transform .3s cubic-bezier(.34,1.56,.64,1),background .2s}
.sw input:checked+i{background:var(--accent);
border-color:rgba(var(--accent-rgb),.65);
box-shadow:inset 0 1px 2px rgba(0,0,0,.14)}
.sw input:checked+i:before{transform:translateX(18px);background:#fff}
input[type=text]{background:var(--face);border:1px solid var(--glass-brd-soft);color:var(--fg);
border-radius:9px;padding:5px 9px;font-size:12px;width:126px;box-shadow:var(--inset);
transition:border-color .18s,box-shadow .2s,background .2s}
input[type=text]:focus{outline:none;border-color:rgba(var(--accent-rgb),.65);
box-shadow:var(--inset),0 0 0 3px rgba(var(--accent-rgb),.16)}
input::placeholder{color:var(--ph)}
.dd{position:relative}
.ddbtn{background:var(--face);border:1px solid var(--glass-brd-soft);color:var(--fg);
border-radius:9px;padding:5px 24px 5px 9px;font-family:inherit;font-size:12.5px;
line-height:1.5;min-width:126px;max-width:180px;box-shadow:var(--inset);cursor:pointer;
text-align:left;position:relative;white-space:nowrap;overflow:hidden;
text-overflow:ellipsis;-webkit-backdrop-filter:none;backdrop-filter:none;
transition:border-color .18s,box-shadow .2s,background .2s}
.ddbtn:hover{transform:none;border-color:rgba(var(--accent-rgb),.4);
box-shadow:var(--inset)}
.ddbtn:active{transform:none}
.dd.open .ddbtn,.ddbtn:focus-visible{outline:none;
border-color:rgba(var(--accent-rgb),.65);
box-shadow:var(--inset),0 0 0 3px rgba(var(--accent-rgb),.16)}
.ddbtn:after{content:"";position:absolute;right:11px;top:50%;width:5px;height:5px;
border-right:1.5px solid var(--dim);border-bottom:1.5px solid var(--dim);
transform:translateY(-70%) rotate(45deg);pointer-events:none;
transition:transform .16s ease}
.dd.open .ddbtn:after{transform:translateY(-30%) rotate(225deg)}
.dd.open:after{display:none}
.dd.dis .ddbtn{opacity:.45;cursor:not-allowed}
.ddmenu{position:absolute;top:calc(100% + 5px);left:0;z-index:2000;min-width:100%;
max-width:270px;max-height:248px;overflow-y:auto;overflow-x:hidden;
background:var(--modal-bg);border:1px solid var(--glass-brd);border-radius:11px;
padding:4px;box-shadow:0 14px 34px var(--shadow),var(--glass-hi);display:none;
-webkit-backdrop-filter:blur(18px) saturate(160%);
backdrop-filter:blur(18px) saturate(160%)}
.dd.open .ddmenu{display:block;animation:ddIn .14s ease}
.ddmenu.up{top:auto;bottom:calc(100% + 5px)}
.ddmenu.right{left:auto;right:0}
@keyframes ddIn{from{opacity:0;transform:translateY(-3px)}to{opacity:1;transform:none}}
.ddopt{display:flex;align-items:center;gap:7px;font-size:12.5px;color:var(--fg);
padding:5px 8px;border-radius:7px;cursor:pointer;white-space:nowrap}
.ddopt:hover,.ddopt:focus{outline:none;
background:rgba(var(--accent-rgb),.11);
box-shadow:inset 0 0 0 1px rgba(var(--accent-rgb),.36)}
.ddopt .ck{width:11px;flex:none;color:var(--accent);font-size:11px;
visibility:hidden}
.ddopt.sel .ck{visibility:visible}
.ddopt .nm{overflow:hidden;text-overflow:ellipsis}
.ddopt small{margin-left:auto;padding-left:12px;color:var(--dim);font-size:11px}
.dd.prio{flex:none}
.dd.prio .ddbtn{min-width:44px;max-width:44px;padding:4px 18px 4px 6px;
text-align:center;font-variant-numeric:tabular-nums;color:var(--dim);font-size:12px}
.dd.prio .ddbtn:after{right:7px}
.dd.prio .ddmenu{min-width:118px;left:auto;right:0}
@media (max-width:680px){.ddbtn{min-width:112px}}
.prow{display:flex;gap:8px;align-items:center;padding:10px 0 0 17px;
border-top:1px dashed var(--line);margin-top:10px;flex-wrap:wrap}
.prow input{flex:1;min-width:220px}
.empty{color:var(--dim);font-size:13px;text-align:center;padding:14px 0}
.foot{color:var(--dim);font-size:11px;text-align:center;margin-top:14px;line-height:1.7}
.foot code{color:var(--dim);background:none;padding:0}
#toast{position:fixed;bottom:22px;left:50%;transform:translateX(-50%) translateY(10px);
background:var(--toast-bg);color:var(--toast-fg);
background-image:linear-gradient(165deg,rgba(255,255,255,.06),transparent 60%);
border:1px solid rgba(var(--accent-rgb),.5);
padding:8px 18px;border-radius:12px;font-size:13px;opacity:0;
transition:opacity .26s ease,transform .3s cubic-bezier(.2,.9,.3,1.2);
pointer-events:none;box-shadow:var(--glass-hi),0 14px 34px var(--shadow)}
#toast.show{opacity:1;transform:translateX(-50%) translateY(0)}
@media (max-width:680px){body{padding:12px 10px 30px}.hero{gap:14px}
.controls,.controls2{gap:10px}input[type=text]{width:118px}}
@media (prefers-reduced-motion:reduce){
*,*:before,*:after{animation-duration:.001ms!important;
animation-iteration-count:1!important;transition-duration:.001ms!important}
button:hover,.tcard:hover{transform:none}}
@supports not ((backdrop-filter:blur(4px)) or (-webkit-backdrop-filter:blur(4px))){
.card,.tcard,.chip,.modal,button{background:var(--glass-solid)}
.newsbox{background:var(--card2)}}
</style></head><body>
<header>
 <div class="logowrap" id="logoWrap"><button class="logo" id="logoBtn" onclick="onLogo()" aria-label="Codex Guard"><svg viewBox="0 0 24 24" fill="none">
 <path d="M12 3.4 19.4 7.7v8.6L12 20.6 4.6 16.3V7.7Z" stroke="#fff" stroke-width="2"
 stroke-linejoin="round"/><path d="M9.8 8.4 15.8 12 9.8 15.6Z" fill="#fff"/></svg></button><span class="upddot" id="updDot"></span></div>
 <div><div class="hrow"><h1 data-i18n="title">Codex Guard</h1><span class="ver">v__CXR_VERSION__</span></div><div class="sub" data-i18n="sub">Auto-continue conversations after quota resets</div></div>
 <span id="guardHealth" role="status" style="font-size:12px;color:var(--warn)" hidden></span>
 <div class="hright" id="chips"></div>
 <button class="btn-mini theme" id="themeBtn" data-mode="auto" onclick="cycleTheme()"><svg class="ic-auto" viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="1.8"><circle cx="12" cy="12" r="8.2"/><path d="M12 3.8a8.2 8.2 0 0 1 0 16.4Z" fill="currentColor" stroke="none"/></svg><svg class="ic-sun" viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"><circle cx="12" cy="12" r="4.1"/><path d="M12 2.9v2.2M12 18.9v2.2M2.9 12h2.2M18.9 12h2.2M5.6 5.6l1.6 1.6M16.8 16.8l1.6 1.6M18.4 5.6l-1.6 1.6M7.2 16.8l-1.6 1.6"/></svg><svg class="ic-moon" viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linejoin="round"><path d="M20.4 14.2A8.6 8.6 0 0 1 9.8 3.6 8.6 8.6 0 1 0 20.4 14.2Z"/></svg></button>
 <button class="btn-mini icon" id="langBtn" onclick="toggleLang()" aria-label="Language"><svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"><circle cx="12" cy="12" r="8.4"/><path d="M3.6 12h16.8M12 3.6c2.5 2.3 3.8 5.1 3.8 8.4s-1.3 6.1-3.8 8.4c-2.5-2.3-3.8-5.1-3.8-8.4s1.3-6.1 3.8-8.4Z"/></svg></button>
</header>
<div class="card"><div class="hero">
 <div class="ringcol">
  <div class="ringrow" id="clkrow">
   <div class="clockwrap">
    <svg class="cface" id="clkL" viewBox="0 0 100 100">
      <circle cx="50" cy="50" r="47" class="cfacebg"/><g id="clkLt"></g>
      <line id="clkLh" x1="50" y1="50" x2="50" y2="28" class="chand"/>
      <line id="clkLm" x1="50" y1="50" x2="50" y2="17" class="chandm"/>
      <line id="clkLs" x1="50" y1="57" x2="50" y2="13" class="chands"/>
      <circle cx="50" cy="50" r="2.4" class="cdot"/>
    </svg>
    <div class="clocklbl" id="clkLlbl"></div>
   </div>
   <div class="clockwrap">
    <svg class="cface" id="clkP" viewBox="0 0 100 100">
      <circle cx="50" cy="50" r="47" class="cfacebg"/><g id="clkPt"></g>
      <line id="clkPh" x1="50" y1="50" x2="50" y2="28" class="chand"/>
      <line id="clkPm" x1="50" y1="50" x2="50" y2="17" class="chandm"/>
      <line id="clkPs" x1="50" y1="57" x2="50" y2="13" class="chands"/>
      <circle cx="50" cy="50" r="2.4" class="cdot"/>
    </svg>
    <div class="clocklbl" id="clkPlbl"></div>
   </div>
  </div>
  <div class="ringrow" id="ringrow">
   <div style="color:var(--dim);font-size:13px" data-i18n="loading">Loading…</div>
  </div>
  <div id="pausewrap"></div>
 </div>
 <div class="hinfo" id="hinfo">
  <div class="hrows" id="hrows">
   <div style="color:var(--dim);font-size:13px" data-i18n="loading">Loading…</div>
  </div>
  <div id="newsHost"></div>
 </div>
</div>
</div>
<div class="sect"><span data-i18n="recent">Recent conversations</span>
<span id="recentCountLabel" data-i18n="showRecent">Show</span>
<div id="recentLimit" class="dd">
<button id="recentValue" type="button" class="ddbtn" aria-haspopup="listbox"
 aria-labelledby="recentCountLabel recentValue" onclick="ddToggle(this)">5</button>
<div class="ddmenu" role="listbox" aria-labelledby="recentCountLabel"></div>
</div></div>
<div id="threads"></div>
<div class="foot" id="foot"></div>
<div id="updOverlay" onclick="if(event.target===this)closeUpdate()">
 <div class="modal">
  <div class="mtitle" data-i18n="updTitle">Update available</div>
  <div class="mver"><span>v<span id="updFrom"></span></span><span>→</span><b>v<span id="updTo"></span></b></div>
  <div class="mnote" id="updNote"></div>
  <div class="mbtns"><button class="mclose" id="updCancel" onclick="closeUpdate()" data-i18n="updCancel">Later</button><button class="primary" id="updGo" onclick="runUpdate()" data-i18n="updGo">Update &amp; restart</button></div>
 </div>
</div>
<div id="toast"></div>
<script>
var eff=["","none","minimal","low","medium","high","xhigh"];
var LNG="en";try{LNG=localStorage.getItem("cglang")||"en"}catch(e){}if(LNG!=="zh"&&LNG!=="en")LNG="en";
var I18N={
zh:{title:"Codex 守护",sub:"额度重置后自动继续任务 · 仅本机",langTip:"语言：中文（点击切换）",loading:"加载中…",theme:"主题",themeAuto:"自动跟随系统",themeLight:"浅色",themeDark:"深色",
w5:"5 小时窗口",wk:"周窗口",quotaLeft:"剩余",reset:"重置",status:"使用状态",limited:"额度受限",
avail:"✓ 可正常使用",unknown:"状态未知",eta5:"5h 额度预估耗尽",etaw:"周额度预估耗尽",weeklyfirst:"周额度先重置",
credits:"重置赠送",forecast:"预告",landed:"到账",
news:"动态",logs:"日志",logWin:"近 7 天",logEmpty:"暂无日志",newsEmpty:"暂无动态（近 48 小时）",pauseAll:"暂停守护",resumeAll:"恢复守护",
recent:"近期会话",showRecent:"显示数量",
noThread:"暂无近期会话——在 Codex 里打开一个对话，面板会自动刷新",
guard:"守护",weekly:"跨周",card:"重置卡",noneC:"（无）",creditsExpTip:"所有重置赠送中最早到期的一张（到期即作废）",
acctOther:"其他账号",acctOtherTip:"该会话属于另一个工作空间；面板额度与兑卡来自当前读取的账号",
creditArmed:"已就绪：周额度耗尽时会自动消耗一张重置卡",creditNoCard:"没有可用的重置卡",creditNotWaiting:"该会话当前不是在等周额度",creditRedeeming:"正在消耗重置卡…",creditPending:"等待额度快照；满足条件后会自动消耗",creditOff:"已关闭重置卡自动消耗",
model:"模型",inherit:"继承",rsn:"推理",prompt:"继续指令",resetD:"恢复默认",
lastUpd:"最近",resumed:"成功恢复",times:" 次",tryPfx:"（尝试 ",trySfx:"）",

tipGuard:"打开则表示 5h 额度耗尽后自动继续任务",
tipWeekly:"打开则表示守护开启时周额度重置后也自动继续任务",
tipCard:"周额度耗尽且账户有官方重置卡时，自动消耗一张以继续任务",
quotaNA:"额度快照暂不可用（网络波动），守护仍按重置时间正常工作",
postAt:"动态发布时间",exhausted:"已耗尽",newsWin:"近 48 小时",clkLocal:"本机",clkPT:"PT",stRunning:"运行中",stWaiting:"等待额度",
tipModel:"每次自动恢复时使用的模型/推理强度；选「继承」则沿用对话自身设置",
tipModelGoal:"/goal 会话由桌面应用驱动，固定沿用对话自身设置，因此锁定为继承",g_usage_limited:"额度受限",g_budget_limited:"预算受限",g_active:"运行中",
g_paused:"已暂停",g_blocked:"受阻",g_complete:"已完成",
phWatching:"守护中",phQuota:"等待额度",phApp:"等待应用",phCapacity:"等待容量",phBudget:"等待预算",phRunning:"运行中",phDelivered:"已续跑",phStage:"阶段完成",phCompleted:"✓ 已完成",phPaused:"已暂停",phStopped:"已停止",phBlocked:"受阻",phOff:"未守护",
phTipWatching:"守护已开启，等待下一次中断；当前没有需要续跑的内容。",
phTipOff:"守护已关闭：额度重置后不会自动继续这个会话。",
phReserve:"额度保护",phTipReserve:"已达到预留比例。启用钩子后，会话在工具执行完时等待两个额度窗口恢复。",
phTipQuota:"额度窗口已耗尽，重置后会自动继续。",
phTipApp:"额度已恢复，但 Codex 应用正持有该会话；在应用里打开这个对话（或点继续）后守护会自动接上。",
phTipCapacity:"模型容量不足，守护会自动重试。",
phTipBudget:"目标预算已耗尽，守护等待预算恢复。",
phTipRunning:"正在自动续跑本轮任务。",
phTipDelivered:"守护已自动续跑，本轮已结束，接下来交给你。守护仍然开启，可随时关闭。",
phTipStage:"目标尚未完成，但本轮阶段已经结束；若再次中断，守护会继续。",
phTipCompleted:"目标已完成。守护仍然开启——确定不再需要时请关闭。",
phTipDoneOff:"目标已完成；守护已关闭。",
phTipBlocked:"目标受阻（例如模型容量不足），守护会自动重试。",
phTipPaused:"所有守护已暂停。",
phTipGoalPaused:"目标已被应用暂停。",
phTipStopped:"周额度关闭时守护自行停止；需要时重新开启。",
pinTip:"置顶",unpinTip:"取消置顶",dragTip:"拖动排序",
tipPrio:"优先级：0 最高。额度恢复后同优先级一起继续；低优先级会等更高优先级的任务完成后才继续",prioTop:"最高",
goalOK:"✓ 已自动继续",uiaOK:"✓ 已点继续",contOK:"✓ 已继续",writerBusy:"会话被 Codex 应用占用，切走/关闭后自动接管",quotaWait:"等待额度",capacityWait:"等待模型容量",
errConn:"无法连接守护进程：",errTimeout:"请求超时（8 秒无响应）",errFail:"连接失败",
errHint:"。面板每 15 秒自动重试；若持续失败，请确认守护进程在运行：",
upd:"已更新",restored:"已恢复默认指令",pauseOK:"守护已暂停",resumeOK:"守护已恢复",
updTitle:"发现新版本",updTip:"可升级到 v",updNote:"守护进程会自动更新代码并重启；正在进行的对话和额度不受影响。面板会自动重新连接。",updCancel:"稍后",updGo:"更新并重启",updStarting:"正在准备升级…",updRestarting:"正在升级并重启守护进程，面板会自动重新连接…",updFailed:"升级未能启动：",updLastFail:"上次升级未完成：",updSlow:"升级耗时较长——请查看 update.log，或手动重启守护进程。",
logoTip:"检查更新",updChecking:"正在检查更新…",updCurrent:"已是最新版本 v",updFound:"发现新版本 v",updCheckFail:"检查更新失败：",updCheckFailTip:"更新检查失败，点击重试",updOff:"更新检查已关闭",
footer:"打开方式：侧栏输入 <code>http://127.0.0.1:8765</code>（推荐，不消耗额度）· 完整说明见插件 README"},
en:{title:"Codex Guard",sub:"Auto-continue conversations after quota resets",
langTip:"Language: English (click to switch)",loading:"Loading…",theme:"Theme",themeAuto:"Follow system",themeLight:"Light",themeDark:"Dark",w5:"5h window",wk:"Weekly",quotaLeft:"left",reset:"Resets",
status:"Usage",limited:"Limited",avail:"✓ Available",unknown:"Unknown",
eta5:"5h quota ETA",etaw:"Weekly quota ETA",weeklyfirst:"Weekly resets first",
credits:"Reset credits",forecast:"Forecast",landed:"Landed",
news:"News",logs:"Log",logWin:"last 7 days",logEmpty:"No log entries yet",newsEmpty:"No news in the last 48h",pauseAll:"Pause guard",resumeAll:"Resume guard",
recent:"Recent conversations",showRecent:"Show",
noThread:"No recent conversations — open one in Codex; the panel refreshes automatically",
guard:"Auto-resume",weekly:"Weekly",card:"Credits",noneC:"(none)",
acctOther:"Other account",acctOtherTip:"This thread belongs to another workspace; the panel quota and credits come from the account the guard reads",
creditArmed:"Armed: spends a reset credit when the weekly quota runs out",creditNoCard:"No reset credits available",creditNotWaiting:"This conversation is not waiting on the weekly quota",creditRedeeming:"Redeeming a reset credit…",creditPending:"Waiting for a quota snapshot; the credit will be spent automatically",creditOff:"Reset-credit auto spend off",
creditsExpTip:"Expiry of the reset credit that expires first",model:"Model",inherit:"Inherit",rsn:"Reasoning",prompt:"Resume prompt",
resetD:"Reset",lastUpd:"Last",resumed:"resumed",times:"×",tryPfx:" (",
trySfx:" tries)",
tipGuard:"On: automatically continue this thread when the 5h quota resets",
tipWeekly:"On: also continue after the weekly quota resets (Auto-resume on)",
tipCard:"When the weekly quota runs out, spend a reset credit to keep going",
quotaNA:"Quota snapshot unavailable — resets are still tracked",
postAt:"post publication time",exhausted:"Exhausted",newsWin:"last 48h",clkLocal:"Local",clkPT:"PT",stRunning:"Running",stWaiting:"Waiting for quota",
tipModel:"Model/reasoning used for every automatic resume; Inherit keeps the conversation's own settings",
tipModelGoal:"/goal threads are driven by the desktop app and always use their own settings, so they stay locked",g_usage_limited:"quota-limited",g_budget_limited:"budget-limited",g_active:"active",
g_paused:"paused",g_blocked:"blocked",g_complete:"complete",
phWatching:"Watching",phQuota:"Waiting for quota",phApp:"Waiting for app",phCapacity:"Waiting for capacity",phBudget:"Waiting for budget",phRunning:"Running",phDelivered:"Resumed",phStage:"Stage done",phCompleted:"✓ Completed",phPaused:"Paused",phStopped:"Stopped",phBlocked:"Blocked",phOff:"Auto-resume off",
phTipWatching:"Guard is on. Waiting for the next interruption; nothing to resume right now.",
phTipOff:"Auto-resume is off: this conversation will not continue automatically when the quota resets.",
phReserve:"Quota reserve",phTipReserve:"With the hook enabled, turns wait after tool calls until both windows recover.",
phTipQuota:"Parked until the quota window resets; the guard continues automatically.",
phTipApp:"Quota is back, but the Codex app holds this thread; open that conversation in the app (or click Continue) and the guard picks it up.",
phTipCapacity:"The model is at capacity; the guard retries automatically.",
phTipBudget:"The goal hit its budget; the guard waits for the budget to recover.",
phTipRunning:"An automatic resume is running right now.",
phTipDelivered:"The guard resumed this conversation and the turn finished — it's your move. Guard stays on; switch it off whenever you like.",
phTipStage:"A stage finished but the goal is still active; the guard continues if it gets interrupted again.",
phTipCompleted:"The goal is complete. Guard is still on — switch it off when you're done.",
phTipDoneOff:"The goal is complete; guard is off.",
phTipBlocked:"The goal is blocked (for example by model capacity); the guard keeps retrying.",
phTipPaused:"All guardians are paused.",
phTipGoalPaused:"The goal was paused by the app.",
phTipStopped:"The guard turned itself off when the weekly window closed. Re-enable it to keep guarding.",
pinTip:"Pin to top",unpinTip:"Unpin",dragTip:"Drag to reorder",
tipPrio:"Priority: 0 is highest. Same priority resumes together; lower priorities wait until higher-priority tasks finish",prioTop:"highest",
goalOK:"✓ auto-continued",uiaOK:"✓ Continue clicked",contOK:"✓ continued",writerBusy:"held by the Codex app; guard resumes once released",quotaWait:"waiting for quota",capacityWait:"waiting for model capacity",
errConn:"Cannot reach guard daemon: ",errTimeout:"request timed out (8s)",
errFail:"connection failed",
errHint:". The panel retries every 15s; if this persists, start the daemon: ",
upd:"Saved",restored:"Prompt reset to default",pauseOK:"Guard paused",
resumeOK:"Guard resumed",
updTitle:"Update available",updTip:"Update available: v",updNote:"The guard will update its code and restart. Conversations and quota are unaffected; this panel reconnects automatically.",updCancel:"Later",updGo:"Update & restart",updStarting:"Preparing update…",updRestarting:"Updating and restarting the guard; this panel reconnects automatically…",updFailed:"Update could not start: ",updLastFail:"Last update did not finish: ",updSlow:"This is taking longer than usual — check update.log or restart the daemon manually.",
logoTip:"Check for updates",updChecking:"Checking for updates…",updCurrent:"Up to date: v",updFound:"New version available: v",updCheckFail:"Update check failed: ",updCheckFailTip:"Update check failed — click to retry",updOff:"Update checks are disabled",
footer:"Open: type <code>http://127.0.0.1:8765</code> in the sidebar (recommended, no quota cost) · full docs in the plugin README"}};
function L(k){var d=I18N[LNG]||I18N.zh;var v=d[k];
return (v===undefined)?(I18N.zh[k]||k):v}
function p2(n){return (n<10?"0":"")+n}
function u(d){return p2(d.getMonth()+1)+"-"+p2(d.getDate())+" "+
p2(d.getHours())+":"+p2(d.getMinutes())}
function fmtHM(sec){if(!sec)return "";return u(new Date(sec*1000))}
function fmtMDHM(sec){if(!sec)return "";return u(new Date(sec*1000))}
function fmtISO(iso){if(!iso)return "";
if(String(iso).indexOf("T")<0)return String(iso);
var d=new Date(iso);if(isNaN(d.getTime()))return String(iso);
return u(d)}
function fmtMS(ms){if(!ms)return "";return u(new Date(ms))}
function gstat(x){var k="g_"+String(x||"");var v=I18N[LNG][k];
return (v===undefined)?String(x||""):v}
function fmt(v){return (v===null||v===undefined)?"--":v}
function lerp(a,b,t){return Math.round(a+(b-a)*t)}
function ringRGB(p){
 var G=[16,163,127],A=[224,163,65],R=[229,83,75];
 if(p<=50){return G}
 if(p<=80){var t=(p-50)/30;
  return [lerp(G[0],A[0],t),lerp(G[1],A[1],t),lerp(G[2],A[2],t)]}
 var t2=(p-80)/20;
 return [lerp(A[0],R[0],t2),lerp(A[1],R[1],t2),lerp(A[2],R[2],t2)]}
function ringColor(p){var c=ringRGB(p);return "rgb("+c[0]+","+c[1]+","+c[2]+")"}
function ringTint(c,toward,t){
 return [lerp(c[0],toward[0],t),lerp(c[1],toward[1],t),lerp(c[2],toward[2],t)]}
function ring(usedPct,label,reset){
 var known=Number.isFinite(usedPct);
 var used=known?Math.max(0,Math.min(100,usedPct)):0;
 var p=known?Math.round((100-used)*100)/100:0;
 var base=ringRGB(used),hi=ringTint(base,[255,255,255],.42);
 var lo="rgb("+hi.join(",")+")",col=known?ringColor(used):"var(--dim)";
 /* the ramp follows the arc: 0% of the fill is the pale tint, the tip is
    the level's own color, so the gradient encodes progress instead of
    an arbitrary top-to-bottom direction */
 var grad="conic-gradient(from 0deg,"+lo+" 0deg,"+col+" "+(p*3.6)+"deg)";
 var R=41.16,SZ=9.68;
 function cap(deg,c){
  var a=(deg-90)*Math.PI/180;
  return '<i class="rcap" style="left:'+(46+R*Math.cos(a)-SZ/2).toFixed(2)+
  'px;top:'+(46+R*Math.sin(a)-SZ/2).toFixed(2)+'px;background:'+c+'"></i>'}
 return '<div class="ringwrap"><div class="ring" style="--p:'+p+'">'+
 '<svg viewBox="0 0 76 76"><circle class="track" cx="38" cy="38" r="34"/></svg>'+
 '<div class="rarc" style="background:'+grad+'"></div>'+
 (p>0?cap(0,lo):"")+
 (p>0?cap(p*3.6,col):"")+
 '<div class="pct" style="color:'+col+'">'+
 (known?p+'%<small>'+L("quotaLeft")+'</small>':'--')+'</div></div>'+
 '<div class="ringlbl">'+label+"</div>"+
 (reset?'<div class="ringreset">'+L("reset")+" "+reset+"</div>":"")+"</div>"}
function etaTime(v){return (typeof v==="number")?fmtMDHM(v):fmtISO(v)}
function etaRow(label,q,etaK,rateK,exhK,capK){
 var eta=q[etaK],rate=q[rateK],cap=capK&&q[capK];
 var b=(cap?('<b class="eta">'+L("weeklyfirst")+"</b>")
 :(eta?('<b class="eta">'+fmtMDHM(eta)+"</b>")
 :(exhK&&q.secondary_used>=100?
   ('<b class="eta">'+L("exhausted")+(q[exhK]?(" · "+etaTime(q[exhK])):"")+"</b>")
 :"<b>--</b>")));
 var tail=(!cap&&rate?(' <span style="font-size:11px">('+rate+"%/h)</span>"):"");

 return '<div class="kv"><span>'+label+"</span><span>"+b+tail+"</span></div>"}
function kvRow(k,v){return '<div class="kv"><span>'+k+"</span><span>"+v+"</span></div>"}
function toast(m,ms){var t=document.getElementById("toast");t.textContent=m;
t.classList.add("show");clearTimeout(toast._t);
toast._t=setTimeout(function(){t.classList.remove("show")},ms||1500)}
function api(p,o,ms){var init=o?{method:"POST",headers:{"Content-Type":"application/json"},
body:JSON.stringify(o)}:undefined;
var tp=new Promise(function(_,rej){setTimeout(function(){rej(new Error("timeout"))},ms||8000)});
return Promise.race([fetch(p,init).then(function(r){return r.json()}),tp])}
var PRIO_MAX=5;
function ddModelOpts(cur){var o="";var ms=(window.__s&&window.__s.models)||[];
for(var k=0;k<ms.length;k++){var sel=(cur||"")===ms[k].id;
o+='<div class="ddopt'+(sel?" sel":"")+'" role="option" tabindex="0" data-v="'+
esc(ms[k].id)+'" data-l="'+esc(ms[k].name)+
'" onclick="ddPick(this,\'model\')"><span class="ck">✓</span>'+
'<span class="nm">'+esc(ms[k].name)+"</span></div>"}
return o}
function ddClose(){var os=document.querySelectorAll(".dd.open");
for(var i=0;i<os.length;i++){os[i].classList.remove("open");
 os[i].querySelector(".ddbtn").setAttribute("aria-expanded","false")}
var hs=document.querySelectorAll(".tcard.ddhost");
for(var j=0;j<hs.length;j++){hs[j].classList.remove("ddhost")}}
function ddToggle(btn){var dd=btn.closest?btn.closest(".dd"):null;
if(!dd||dd.classList.contains("dis"))return;
var was=dd.classList.contains("open");ddClose();
if(!was){dd.classList.add("open");btn.setAttribute("aria-expanded","true");
var card=dd.closest(".tcard");if(card)card.classList.add("ddhost");
var menu=dd.querySelector(".ddmenu"),sel=menu&&menu.querySelector(".ddopt.sel");
if(menu){
menu.classList.remove("up","right");
if(menu.getBoundingClientRect().bottom>window.innerHeight-6)menu.classList.add("up");
if(menu.getBoundingClientRect().right>window.innerWidth-6)menu.classList.add("right");
if(sel){var mr=menu.getBoundingClientRect(),sr=sel.getBoundingClientRect();
menu.scrollTop+=sr.top-mr.top-menu.clientHeight/2+sel.offsetHeight/2}}}}
function ddPick(opt,key){var dd=opt.closest?opt.closest(".dd"):null;
if(!dd)return;
var opts=dd.querySelectorAll(".ddopt");
for(var i=0;i<opts.length;i++){opts[i].classList.toggle("sel",opts[i]===opt)}
var bt=dd.querySelector(".ddbtn");
if(bt){bt.textContent=opt.getAttribute("data-l")||opt.textContent}
dd.classList.remove("open");if(bt)bt.setAttribute("aria-expanded","false");
var o={};o[key]=opt.getAttribute("data-v")||"";
setT(dd.getAttribute("data-tid"),o)}
document.addEventListener("click",function(e){
var n=e.target;
while(n&&n!==document.body){if(n.classList&&n.classList.contains("dd"))return;
n=n.parentNode}
ddClose()});
document.addEventListener("keydown",function(e){
if(e.key==="Escape"){ddClose();return}
var n=e.target;
if((e.key==="Enter"||e.key===" ")&&n&&n.classList&&
n.classList.contains("ddopt")){e.preventDefault();n.click()}})
function esc(s){return String(s===null||s===undefined?"":s).replace(/&/g,"&amp;")
.replace(/</g,"&lt;").replace(/"/g,"&quot;").replace(/'/g,"&#39;")}
function jsq(s){return esc(String(s===null||s===undefined?"":s)
.replace(/\\/g,"\\\\").replace(/'/g,"\\'"))}
function hlNews(t){
 // single pass over the escaped text: no nested spans, broad lexicon
 var RE=new RegExp(
 "(Landed as announced(?:(?!\\bresets?\\b)[^,.]){0,60})"+
 "|\\b(resets?|resetting)\\b"+
 "|\\b(Landing|upcoming|tomorrow|tonight|today|yesterday|midnight|noon|"+
 "dawn|dusk|morning|afternoon|evening|night)\\b"+
 "|(\\b\\d{1,2}:\\d{2}\\s*(?:am|pm)?\\b(?:\\s*(?:UTC|GMT|PST|PDT|PT|EST|EDT|CST|CDT|MST|MDT|Pacific\\s+Time))?"+
 "|\\b\\d{1,2}\\s*(?:am|pm)\\b"+
 "|\\b(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)[a-z]*\\.?\\s*\\d{1,2}\\b"+
 "|\\b\\d{1,2}\\/d{1,2}\\b"+
 "|\\b(?:UTC|GMT|PST|PDT|PT|EST|EDT|CST|CDT|MST|MDT)\\b"+
 "|\\b\\d+\\s*(?:hours?|hrs?|minutes?|mins?|seconds?|secs?|days?|weeks?|months?)\\b)"+
 "|\\b(before|after|around|about|by|until|till|next|soon|early|late)\\b","gi");
 return String(t).replace(RE,function(m,ok,rs,warn,tm){
 var cls=ok?"hl-ok":(rs?"hl-reset":(tm?"hl-t":"hl-warn"));
 if(cls==="hl-reset"){
  var w='<span class="hl-reset">';
  for(var i=0;i<m.length;i++){w+='<span class="rl">'+m.charAt(i)+"</span>"}
  return w+"</span>"}
 return '<span class="'+cls+'">'+m+"</span>"})}
function stripTco(t){
// X appends a t.co card to the end of media/external posts; that trailing
// link is noise. A link elsewhere is content (often the subject, e.g.
// "<card> has landed") and stays. Render-time too: news_log persisted by
// older builds can still carry trailing links.
return String(t||"").replace(/(?:\s*https?:\/\/t\.co\/\S+)+\s*$/i,"")
.replace(/\s+/g," ").trim()}
/* reading position: the 15s poll must not yank the news box back to the
   newest item while someone is reading. #newsbox is a persistent node and
   only its rows are replaced, so a reader's offset survives refreshes
   untouched (assigning scrollTop after a rebuild was what visibly rolled
   them back). newsHold decides whether new rows are followed down. Only
   real input (wheel/touch/pointer) may arm it: scroll events are also
   emitted by our own follow assignment and by post-layout reflow, and
   those must never be mistaken for a reader. Scrolling again while still
   off the bottom pushes the deadline out. */
var newsHold=0,newsUserAt=0,newsSig="",NEWS_HOLD_MS=60000;
function newsAtBottom(nb){
return nb.scrollHeight-nb.scrollTop-nb.clientHeight<=2}
function newsInput(){
newsUserAt=Date.now()}
function newsScroll(nb){
if(newsAtBottom(nb)){newsHold=0;return}
if(Date.now()-newsUserAt>500){return}
newsHold=Date.now()+NEWS_HOLD_MS}
function hinfoParts(){
var h=document.getElementById("hinfo");
var rows=document.getElementById("hrows");
var host=document.getElementById("newsHost");
if(!rows||!host){
h.innerHTML='<div class="hrows" id="hrows"></div>'+
'<div id="newsHost"></div>';
rows=document.getElementById("hrows");
host=document.getElementById("newsHost")}
return {rows:rows,host:host}}
var newsView="news";try{newsView=localStorage.getItem("cgnl")||"news"}catch(e){}
function setNewsView(v){newsView=v;try{localStorage.setItem("cgnl",v)}catch(e){}
 newsHold=0;newsSig="";renderNews(window.__s||{})}
function fmtLogAt(iso){try{var d=new Date(iso);
 var p=function(n){return(n<10?"0":"")+n};
 return (d.getMonth()+1)+"-"+p(d.getDate())+" "+p(d.getHours())+":"+p(d.getMinutes())}
 catch(e){return String(iso||"")}}
function evCls(k){k=String(k||"");
 if(k.indexOf("credit_failed")===0)return "danger";
 if(k.indexOf("credit")===0)return "acc";
 if(k.indexOf("exhausted")===0)return "warn";
 if(k.indexOf("reset")===0)return "acc";
 return "dim"}
function renderNews(s){
 var host=hinfoParts().host;
 var ann=s.announcement||null;
 var es=(s.news_log&&s.news_log.length)?s.news_log:
 (ann&&ann.status?[{at:"",text:ann.status,kind:ann.status_kind}]:[]);
 var evs=(s.event_log||[]).slice();
 if(!es.length&&!evs.length){host.innerHTML="";newsSig="";newsHold=0;return}
 if(!document.getElementById("newsbox")){
 host.innerHTML='<div class="kv"><span class="nlsw">'+
 '<button id="nlNews" onclick="setNewsView(\'news\')"></button>'+
 '<button id="nlLog" onclick="setNewsView(\'log\')"></button></span>'+
 '<span id="newsWin" style="font-size:11px"></span></div>'+
 '<div class="newsbox" id="newsbox" onscroll="newsScroll(this)"'+
 ' onwheel="newsInput()" ontouchmove="newsInput()"'+
 ' onpointerdown="newsInput()"></div>';
 newsSig=""}
 var logv=(typeof newsView!=="undefined")&&newsView==="log";
 var bN=document.getElementById("nlNews"),bL=document.getElementById("nlLog");
 if(bN){bN.textContent=L("news");bN.className=logv?"":"on"}
 if(bL){bL.textContent=L("logs");bL.className=logv?"on":""}
 document.getElementById("newsWin").textContent=L(logv?"logWin":"newsWin");
 var rows="";
 if(logv){
  if(!evs.length){rows='<div class="nl ev dim">'+L("logEmpty")+"</div>"}
  for(var i=0;i<evs.length;i++){
   var e=evs[i];
   var txt=(LNG==="zh"?e.zh:e.en)||e.en||e.zh||"";
   rows+='<div class="nl ev"><span class="d">'+esc(fmtLogAt(e.at))+"</span>"+
   '<span class="et '+evCls(e.kind)+'">'+esc(txt)+"</span></div>"}
 }else{
  if(!es.length){rows='<div class="nl ev dim">'+L("newsEmpty")+"</div>"}
  for(var i=0;i<es.length;i++){
  var e=es[i];
  rows+='<div class="nl">'+(e.at?'<span class="d" title="'+L("postAt")+'">'+
 esc(fmtPostAt(e.at))+"</span>":"")+
  hlNews(esc(stripTco(e.text)))+"</div>"}
 }
 var nb=document.getElementById("newsbox");
 if(rows!==newsSig){newsSig=rows;nb.innerHTML=rows}
 if(Date.now()>=newsHold&&!newsAtBottom(nb)){nb.scrollTop=nb.scrollHeight}}
function fmtPostAt(iso){
 // the poster's own wall clock: tracker authors post in Pacific time, so
 // render the post instant in America/Los_Angeles (DST-aware via Intl)
 try{
 var f=new Intl.DateTimeFormat("en-US",{timeZone:"America/Los_Angeles",
 month:"2-digit",day:"2-digit",hour:"2-digit",minute:"2-digit",hour12:false});
 var fpa=f.formatToParts(new Date(iso)),pa={};
 for(var i=0;i<fpa.length;i++){pa[fpa[i].type]=fpa[i].value}
 var r=pa.month+"-"+pa.day+" "+pa.hour+":"+pa.minute+" PT";
 if(r.indexOf("undefined")<0){return r}
 }catch(e){}
 return fmtISO(iso)}
function hexRGB(v){
 var m=/^#([0-9a-f]{3}|[0-9a-f]{6})$/i.exec(String(v||"").trim());
 if(!m){return null}
 var h=m[1];
 if(h.length===3){h=h[0]+h[0]+h[1]+h[1]+h[2]+h[2]}
 return [parseInt(h.slice(0,2),16),parseInt(h.slice(2,4),16),
 parseInt(h.slice(4,6),16)]}
function cssRGB(name){
 try{return hexRGB(getComputedStyle(document.documentElement)
 .getPropertyValue(name))}catch(e){return null}}
function mixRGB(a,b,f){
 return "rgb("+Math.round(a[0]+(b[0]-a[0])*f)+","+
 Math.round(a[1]+(b[1]-a[1])*f)+","+
 Math.round(a[2]+(b[2]-a[2])*f)+")"}
function freshStyle(epochSec,mode){
 // freshness is conveyed by COLOR alone at full opacity: the row's hue at
 // "now" slides to muted gray at a 24h horizon. Forecast decays in both
 // directions (an overdue forecast is stale too); landed decays with age.
 if(epochSec===null||epochSec===undefined||!isFinite(epochSec)){return ""}
 var now=Date.now()/1000,horizon=24*3600;
 var dist=(mode==="forecast")?Math.abs(epochSec-now):Math.max(0,now-epochSec);
 var f=1-Math.min(1,Math.max(0,dist/horizon));
 var base=cssRGB(mode==="forecast"?"--warn":"--accent"),gray=cssRGB("--dim");
 if(!base||!gray){return ""}
 return ' style="color:'+mixRGB(base,gray,1-f)+'"'}
function annRowsFor(s){
 var ann=s.announcement||null,rows="";
 var fct="--",fst="";
 if(ann&&ann.forecast_epoch){fct=fmtMDHM(ann.forecast_epoch);
  fst=freshStyle(ann.forecast_epoch,"forecast")}
 rows+=kvRow(L("forecast"),'<b class="eta"'+fst+">"+fct+"</b>");
 var cand=[];
 var evs=s.reset_events||[];
 for(var i=0;i<evs.length;i++){if(evs[i].kind==="weekly"||evs[i].kind==="credit")cand.push(evs[i])}
 var ces=s.credit_events||[];
 for(var j=0;j<ces.length;j++){cand.push({kind:"credit",at:ces[j].landed_at,title:ces[j].title})}
 var landTxt="--",lst="";
 if(cand.length){
 cand.sort(function(a,b){return String(b.at).localeCompare(String(a.at))});
 var e0=cand[0];
 landTxt=fmtISO(e0.at)+(e0.kind==="credit"?(" · "+L("card")):"");
 var lsec=Date.parse(e0.at)/1000;
 lst=freshStyle(lsec,"landed")}
 rows+=kvRow(L("landed"),'<b class="ok"'+lst+">"+esc(landTxt)+"</b>");
 return rows}
function syncUpdateUi(s){
 var u=(s&&s.update)||null;
 var wrap=document.getElementById("logoWrap");
 var b=document.getElementById("logoBtn");
 var avail=!!(u&&u.available&&!u.in_progress);
 if(wrap){wrap.classList.toggle("upd",avail)}
 if(b){
  var tip=L("logoTip");
  if(avail){
   tip=L("updTip")+u.latest;
   if(!u.can_update&&u.reason){tip+=" · "+u.reason}
  }else if(u&&u.error){tip=L("updCheckFailTip")}
  b.title=tip;
 }
 if(!window.__updating)return;
 var last=u&&u.last;
 if(u&&!u.in_progress&&(!u.available||
   (last&&last.at&&last.at!==window.__updBase))){location.reload();return}
 var note=document.getElementById("updNote");
 if(note){note.textContent=L("updRestarting")}
}
function onLogo(){
 var u=(window.__s&&window.__s.update)||null;
 if(u&&u.available&&u.can_update&&!u.in_progress){openUpdate();return}
 if(window.__updating||window.__checking){return}
 if(u&&u.enabled===false){toast(L("updOff"));return}
 window.__checking=true;
 toast(L("updChecking"),12000);
 api("/api/update/check",{},15000).then(function(r){
  window.__checking=false;
  var nu=(r&&r.update)||null;
  if(!nu){toast(L("updCheckFail")+((r&&r.error)||L("errFail")));return}
  // the forced check updated the daemon cache: reflect it immediately
  if(!window.__s){window.__s={}}
  window.__s.update=nu;
  syncUpdateUi(window.__s);
  if(nu.available&&nu.can_update&&!nu.in_progress){openUpdate();return}
  if(nu.available){toast(L("updFound")+nu.latest+
   (nu.reason?(" · "+nu.reason):""));return}
  if(nu.error){toast(L("updCheckFail")+String(nu.error).slice(0,160));return}
  if(nu.enabled===false){toast(L("updOff"));return}
  toast(L("updCurrent")+(nu.current||""))
 }).catch(function(e){
  window.__checking=false;
  toast(L("updCheckFail")+((e&&e.message)||L("errFail")))})
}
function openUpdate(){
 var u=(window.__s&&window.__s.update)||null;
 if(!u||!u.available||!u.can_update||u.in_progress){return}
 document.getElementById("updFrom").textContent=u.current||"";
 document.getElementById("updTo").textContent=u.latest||"";
 var note=L("updNote");
 if(u.last&&u.last.status&&u.last.status!=="ok"&&u.last.error){
  note+=" "+L("updLastFail")+u.last.error}
 document.getElementById("updNote").textContent=note;
 var go=document.getElementById("updGo");
 go.disabled=false;go.textContent=L("updGo");
 var c=document.getElementById("updCancel");c.disabled=false;
 document.getElementById("updOverlay").classList.add("show");
}
function closeUpdate(){
 if(window.__updating)return;
 document.getElementById("updOverlay").classList.remove("show");
}
function runUpdate(){
 if(window.__updating)return;
 var u=(window.__s&&window.__s.update)||null;
 window.__updBase=(u&&u.last&&u.last.at)||"";
 var go=document.getElementById("updGo");
 go.disabled=true;go.textContent=L("updStarting");
 api("/api/update",{confirm:true}).then(function(r){
  if(r&&r.started){
   window.__updating=true;
   document.getElementById("updNote").textContent=L("updRestarting");
   document.getElementById("updCancel").disabled=true;
   setTimeout(function(){
    if(window.__updating){
     var n=document.getElementById("updNote");if(n){n.textContent=L("updSlow")}}
   },180000);
  }else{
   go.disabled=false;go.textContent=L("updGo");
   document.getElementById("updNote").textContent=
    L("updFailed")+((r&&r.error)||L("unknown"));
  }
 }).catch(function(e){
  go.disabled=false;go.textContent=L("updGo");
  document.getElementById("updNote").textContent=
   L("updFailed")+((e&&e.message)||L("errFail"));
 });
}
function threadsInteractive(){
var b=document.getElementById("threads");if(!b)return false;
if(window.__dragging)return true;
if(window.__ordering)return true;
if(b.querySelector(".dd.open"))return true;
var a=document.activeElement;
return !!(a&&b.contains(a)&&(a.tagName==="INPUT"||a.tagName==="TEXTAREA"))}
/* a poll that replaces the card nodes between pointerdown and click
   swallows that first click; remember presses and give the POST a moment
   to land before the list is allowed to rebuild again */
var threadsSig="",THREADS_HOLD_MS=1500;
document.addEventListener("pointerdown",function(e){
if(e.target&&e.target.closest&&e.target.closest("#threads")){
window.__pressing=true;window.__interactUntil=Date.now()+THREADS_HOLD_MS}},true);
document.addEventListener("pointerup",function(){
if(!window.__pressing)return;
window.__pressing=false;window.__interactUntil=Date.now()+THREADS_HOLD_MS},true);
document.addEventListener("pointercancel",function(){window.__pressing=false},true);
/* the card list may be frozen while the user types or drags; account-level
   numbers must still follow the header instead of showing stale values */
function patchCardCredits(s){
var q=(s&&s.quota)||{};
var n=(q.credits_count!==undefined)?q.credits_count:q.credits;
var txt=(n?("×"+n):L("noneC"));
var els=document.querySelectorAll("#threads .ccred");
for(var i=0;i<els.length;i++){els[i].textContent=txt}}
/* goal completion, stage ends and ordinary-thread delivery are DIFFERENT
   states; the pill is the one place the panel says which one it is */
function phaseInfo(t){
var p=t.phase||"";
if(!t.guard&&p!=="stopped"){
 /* auto-resume off: a leftover guard phase must not pose as guard state.
    The old fallback echoed Codex's own goal status ("quota-limited") and
    read as if the guard were still parked waiting to resume */
 if(t.goal_status==="complete")return{label:L("phCompleted"),cls:"done",
  tip:L("phTipDoneOff")};
 return t.goal_status?{label:L("phOff"),cls:"dim",tip:L("phTipOff")}:null}
if(!p){
 /* an unguarded goal still deserves the completion flip; it is goal
    state, not guard state */
 if(t.goal_status==="complete")return{label:L("phCompleted"),cls:"done",
  tip:L("phTipDoneOff")};
 return null}
var r=t.phase_reason||"";
if(p==="watching")return{label:L("phWatching"),cls:"dim",tip:L("phTipWatching")};
if(p==="waiting"){
 if(r==="reserve")return{label:L("phReserve"),cls:"warn",tip:L("phTipReserve")};
 if(r==="app")return{label:L("phApp"),cls:"warn",tip:L("phTipApp")};
 if(r==="capacity")return{label:L("phCapacity"),cls:"warn",tip:L("phTipCapacity")};
 if(r==="budget")return{label:L("phBudget"),cls:"warn",tip:L("phTipBudget")};
 if(r==="blocked")return{label:L("phBlocked"),cls:"warn",tip:L("phTipBlocked")};
 return{label:L("phQuota"),cls:"warn",tip:L("phTipQuota")};
}
if(p==="running")return{label:L("phRunning"),cls:"acc",tip:L("phTipRunning")};
if(p==="delivered")return{label:L("phDelivered"),cls:"acc",tip:L("phTipDelivered")};
if(p==="stage")return{label:L("phStage"),cls:"acc",tip:L("phTipStage")};
if(p==="completed")return{label:L("phCompleted"),cls:"done",tip:L("phTipCompleted")};
if(p==="paused")return{label:L("phPaused"),cls:"dim",
 tip:r==="goal"?L("phTipGoalPaused"):L("phTipPaused")};
if(p==="stopped")return{label:L("phStopped"),cls:"dim",tip:L("phTipStopped")};
return null}
function badgesHtml(t){
var pinfo=phaseInfo(t);
return (t.other_account?'<span class="badge gstat tipn" data-tip="'+
esc(L("acctOtherTip"))+'">'+L("acctOther")+"</span>":"")+
(t.is_goal?'<span class="badge goal">GOAL</span>':"")+
(pinfo?'<span class="badge ph '+pinfo.cls+' tipn" data-tip="'+esc(pinfo.tip)+'">'+
esc(pinfo.label)+"</span>":
(t.goal_status?'<span class="badge gstat">'+esc(gstat(t.goal_status))+"</span>":
(!t.is_goal&&t.run?'<span class="badge '+(t.run==="running"?"run":"gstat")+'">'+
esc(t.run==="running"?L("stRunning"):L("stWaiting"))+"</span>":"")))}
function threadById(id){
var s=window.__s;if(!s||!s.threads)return null;
for(var i=0;i<s.threads.length;i++)if(s.threads[i].id===id)return s.threads[i];
return null}
function togglePin(id){
 if(dragState||window.__ordering)return;
 var t=threadById(id);if(!t)return;
 var card=document.getElementById("tc_"+id);if(!card)return;
 var next=!t.ui_pin;
 t.ui_pin=next;
 t.ui_order_at=Date.now()/1000;
 var minOrd=null;
 (window.__s&&window.__s.threads||[]).forEach(function(x){
  if(x.id!==id&&x.ui_order!==null&&x.ui_order!==undefined&&
   (minOrd===null||x.ui_order<minOrd))minOrd=x.ui_order});
 t.ui_order=(minOrd===null?0:minOrd-10);
 card.classList.toggle("pinned",next);
 var btn=card.querySelector(".pinbtn");
 if(btn){btn.classList.toggle("on",next);
  var tip=next?L("unpinTip"):L("pinTip");
  btn.setAttribute("data-tip",tip);btn.setAttribute("aria-label",tip);
  pinPop(btn)}
 window.__orderEpoch=(window.__orderEpoch||0)+1;
 window.__ordering=true;
 flipCards(function(){layoutThreads()});
 var pay=syncOrderState();
 api("/api/threads/reorder",{order:pay.order,pinned:pay.pinned,
  moved:[id]}).then(function(r){
  window.__ordering=false;
  if(r&&r.error){toast(r.error);refreshSoon()}
 }).catch(function(){window.__ordering=false;toast(L("errFail"));refreshSoon()})}
function refreshSoon(){
 setTimeout(function(){
  if(!window.__dragging&&!window.__ordering)refresh()},DRAG_ANIM+80)}
var dragState=null;
var DRAG_SLOP=4;
var DRAG_ANIM=230;
function reduceMotion(){try{
 return !!(window.matchMedia&&window.matchMedia("(prefers-reduced-motion: reduce)").matches)
}catch(e){return false}}
function animEl(el,frames,o){
 if(!el||!el.animate||reduceMotion())return null;
 try{return el.animate(frames,o)}catch(e){return null}}
function pinPop(btn){animEl(btn,[
 {transform:"scale(.55) rotate(-22deg)"},
 {transform:"scale(1.24) rotate(7deg)",offset:.55},
 {transform:"scale(1) rotate(0)"}],
 {duration:340,easing:"cubic-bezier(.34,1.56,.64,1)"})}
/* FLIP: measure, mutate, then let every element that moved glide to its new
   slot instead of jumping there */
function flipCards(mutate){
 var box=document.getElementById("threads");if(!box)return;
 var els=[].slice.call(box.children).filter(function(el){
  return el.classList&&((el.classList.contains("tcard")&&
   !el.classList.contains("drag-card"))||el.classList.contains("pinsplit"))});
 var first=els.map(function(el){var r=el.getBoundingClientRect();
  return{left:r.left,top:r.top}});
 mutate(box);
 for(var i=0;i<els.length;i++){
  var el=els[i];if(!el.parentNode)continue;
  var r=el.getBoundingClientRect();
  var dx=first[i].left-r.left,dy=first[i].top-r.top;
  if(Math.abs(dx)<.5&&Math.abs(dy)<.5)continue;
  animEl(el,[{transform:"translate("+dx+"px,"+dy+"px)"},
   {transform:"translate(0,0)"}],
   {duration:220,easing:"cubic-bezier(.2,.8,.22,1)"})}}
/* same ordering rule the server applies, so an optimistic pin move lands
   exactly where the next poll would put it: pinned first, held cards keep
   their slot, everything else follows recency, never-placed cards on top */
var ORDER_HOLD=3600;
function uiRecent(a,b){return (b.updated_ms||0)-(a.updated_ms||0)}
function groupOrder(list,now){
 var unplaced=[],frozen=[],free=[],placed=[];
 list.forEach(function(t){
  if(t.ui_order===null||t.ui_order===undefined)unplaced.push(t);
  else{placed.push(t);
   if(t.ui_order_at&&now-t.ui_order_at>=0&&
    now-t.ui_order_at<ORDER_HOLD)frozen.push(t);
   else free.push(t)}});
 unplaced.sort(uiRecent);free.sort(uiRecent);
 placed.sort(function(a,b){
  return (a.ui_order-b.ui_order)||uiRecent(a,b)});
 var slots=new Array(placed.length),rank={},i;
 for(i=0;i<placed.length;i++)rank[placed[i].id]=i;
 frozen.sort(function(a,b){return a.ui_order-b.ui_order}).forEach(function(t){
  var idx=rank[t.id]||0;
  while(idx<slots.length&&slots[idx])idx++;
  if(idx<slots.length)slots[idx]=t;else slots.push(t)});
 var fi=0;
 for(i=0;i<slots.length;i++)if(!slots[i])slots[i]=free[fi++];
 return unplaced.concat(slots.filter(function(t){return!!t}))}
function orderedThreads(){
 var s=window.__s,ts=(s&&s.threads)?s.threads.slice():[];
 var now=Date.now()/1000;
 return groupOrder(ts.filter(function(t){return t.ui_pin}),now).
  concat(groupOrder(ts.filter(function(t){return !t.ui_pin}),now))}
function layoutThreads(){
 var box=document.getElementById("threads");if(!box)return;
 var ts=orderedThreads(),i,card;
 var old=box.querySelector(".pinsplit");if(old)old.parentNode.removeChild(old);
 for(i=0;i<ts.length;i++){card=document.getElementById("tc_"+ts[i].id);
  if(card)box.appendChild(card)}
 var hadPin=false,firstUn=null;
 for(i=0;i<ts.length;i++){
  if(ts[i].ui_pin){hadPin=true;continue}
  if(!firstUn)firstUn=document.getElementById("tc_"+ts[i].id)}
 if(hadPin){
  var split=document.createElement("div");split.className="pinsplit";
  if(firstUn)box.insertBefore(split,firstUn);else box.appendChild(split)}
 var s=window.__s;if(s)s.threads=ts}
function syncOrderState(){
 var box=document.getElementById("threads"),s=window.__s;
 if(!box||!s||!s.threads)return{order:[],pinned:[]};
 var cards=[].slice.call(box.querySelectorAll(".tcard[data-id]"));
 var byId={};s.threads.forEach(function(t){byId[t.id]=t});
 var out=[];
 for(var i=0;i<cards.length;i++){
  var id=cards[i].getAttribute("data-id"),t=byId[id];if(!t)continue;
  t.ui_order=i*10;t.ui_pin=cards[i].classList.contains("pinned");
  out.push(t);delete byId[id]}
 for(var k in byId)out.push(byId[k]);
 s.threads=out;
 return{order:out.map(function(t){return t.id}),
  pinned:out.filter(function(t){return t.ui_pin}).map(function(t){return t.id})}}
function onGripDown(e){
 if(dragState)return;
 if(e.button!==undefined&&e.button!==0)return;
 var grip=e.target&&e.target.closest?e.target.closest(".grip"):null;
 if(!grip)return;
 var card=grip.closest(".tcard");if(!card)return;
 var box=document.getElementById("threads");if(!box||!box.contains(card))return;
 if(card.classList.contains("drag-card"))return;
 e.preventDefault();
 var r=card.getBoundingClientRect();
 dragState={id:card.getAttribute("data-id"),card:card,box:box,grip:grip,
  pointerId:e.pointerId,startX:e.clientX,startY:e.clientY,lastY:e.clientY,
  grabOffset:e.clientY-r.top,origNext:card.nextElementSibling,
  pin:card.classList.contains("pinned"),wantPin:card.classList.contains("pinned"),
  dir:0,moved:false,dropping:false,ph:null,split:null,raf:0,finishTimer:0};
 window.__dragging=true;
 try{grip.setPointerCapture(e.pointerId)}catch(x){}
 document.addEventListener("pointermove",onGripMove,{passive:false});
 document.addEventListener("pointerup",onGripUp,true);
 document.addEventListener("pointercancel",onGripCancel,true);
 window.addEventListener("keydown",onDragKey,true)}
function beginDrag(st){
 var card=st.card,r,ph;
 document.body.classList.add("dragging");
 var dds=document.querySelectorAll("#threads .dd.open");
 for(var i=0;i<dds.length;i++)dds[i].classList.remove("open");
 r=card.getBoundingClientRect();
 st.origLeft=r.left;st.origTop=r.top;st.height=r.height;st.width=r.width;
 ph=document.createElement("div");ph.className="dragph";
 ph.style.height=st.height+"px";
 card.parentNode.insertBefore(ph,card);
 st.ph=ph;st.split=st.box.querySelector(".pinsplit");
 card.style.left=st.origLeft+"px";card.style.top="0px";
 card.style.width=st.width+"px";card.style.height=st.height+"px";
 card.classList.add("drag-card");
 st.moved=true;
 st.raf=requestAnimationFrame(dragTick)}
function moveDragCard(st){
 var y=st.lastY-st.grabOffset;
 st.card.style.transform="translate3d(0,"+y+"px,0) scale(1.015)"}
function updateDragTarget(st){
 if(!st.moved)return;
 var card=st.card;
 var top=st.lastY-st.grabOffset,bottom=top+st.height;
 var cy=top+st.height/2;
 var cards=[].slice.call(st.box.querySelectorAll(".tcard[data-id]")).
  filter(function(c){return c!==card});
 if(!cards.length){
  card.classList.remove("pin-flip");st.wantPin=st.pin;return}
 var split=st.split;
 if(split&&!st.box.contains(split))split=st.split=null;
 var newPin=st.pin;
 if(split){
  var sr=split.getBoundingClientRect(),mid=sr.top+sr.height/2;
  if(cy<mid-8)newPin=true;
  else if(cy>mid+8)newPin=false;
  /* right on the line the card keeps the state it came with */
 }else newPin=st.pin;
 st.wantPin=newPin;
 card.classList.toggle("pin-flip",newPin!==st.pin);
 var list=cards.filter(function(c){
  return newPin?c.classList.contains("pinned"):!c.classList.contains("pinned")});
 /* tall cards should swap once the leading edge covers ~40% of the
    next card, not after their centre has travelled a whole card */
 var refY=st.dir>0?bottom:(st.dir<0?top:cy);
 var frac=st.dir>0?0.4:(st.dir<0?0.6:0.5);
 var anchor=null;
 for(var i=0;i<list.length;i++){
  var r=list[i].getBoundingClientRect();
  if(refY<r.top+r.height*frac){anchor=list[i];break}}
 if(!anchor&&newPin&&split)anchor=split;
 if(anchor===st.ph||st.ph.nextElementSibling===anchor)return;
 flipCards(function(box){
  if(anchor&&anchor.parentNode===box)box.insertBefore(st.ph,anchor);
  else box.appendChild(st.ph)})}
function dragTick(){
 var st=dragState;if(!st||!st.moved)return;
 var y=st.lastY,vh=window.innerHeight,edge=64,sp=0;
 if(y<edge)sp=-Math.ceil((edge-y)/edge*16);
 else if(y>vh-edge)sp=Math.ceil((y-(vh-edge))/edge*16);
 if(sp){window.scrollBy(0,sp);updateDragTarget(st)}
 st.raf=requestAnimationFrame(dragTick)}
function endPointer(){
 var st=dragState;
 if(st){
  if(st.raf)cancelAnimationFrame(st.raf);
  st.raf=0;
  try{if(st.grip.hasPointerCapture&&st.grip.hasPointerCapture(st.pointerId))
   st.grip.releasePointerCapture(st.pointerId)}catch(x){}}
 document.removeEventListener("pointermove",onGripMove);
 document.removeEventListener("pointerup",onGripUp,true);
 document.removeEventListener("pointercancel",onGripCancel,true);
 window.removeEventListener("keydown",onDragKey,true)}
function settleDone(st){
 if(dragState!==st)return;
 window.__dragging=false;document.body.classList.remove("dragging");
 endPointer();dragState=null}
function placeDragCard(st){
 var card=st.card,ph=st.ph,box=st.box;
 var vr=card.getBoundingClientRect();
 box.insertBefore(card,ph);box.removeChild(ph);
 card.classList.remove("drag-card");
 card.style.left="";card.style.top="";
 card.style.width="";card.style.height="";card.style.transform="";
 var tr=card.getBoundingClientRect();
 var a=animEl(card,[{transform:"translate("+(vr.left-tr.left)+"px,"+
  (vr.top-tr.top)+"px) scale(1.015)"},{transform:"translate(0,0) scale(1)"}],
  {duration:DRAG_ANIM,easing:"cubic-bezier(.2,.8,.22,1)"});
 if(a&&a.finished){a.finished.then(function(){settleDone(st)}).catch(function(){
  settleDone(st)})}
 else st.finishTimer=setTimeout(function(){settleDone(st)},0)}
function onGripMove(e){
 var st=dragState;if(!st||st.dropping||e.pointerId!==st.pointerId)return;
 e.preventDefault();
 if(e.clientY>st.lastY)st.dir=1;else if(e.clientY<st.lastY)st.dir=-1;
 st.lastY=e.clientY;
 if(!st.moved){
  if(Math.abs(e.clientY-st.startY)<DRAG_SLOP&&
   Math.abs(e.clientX-st.startX)<DRAG_SLOP)return;
  beginDrag(st)}
 moveDragCard(st);updateDragTarget(st)}
function onGripUp(e){
 var st=dragState;if(!st||st.dropping||e.pointerId!==st.pointerId)return;
 if(!st.moved){
  window.__dragging=false;endPointer();dragState=null;return}
 if(e.clientY>st.lastY)st.dir=1;else if(e.clientY<st.lastY)st.dir=-1;
 st.lastY=e.clientY;
 moveDragCard(st);updateDragTarget(st);
 dropDrag(st)}
function onGripCancel(e){
 var st=dragState;if(!st||e.pointerId!==st.pointerId)return;
 cancelDrag(st)}
function onDragKey(e){
 if(e.key!=="Escape"||!dragState)return;
 e.preventDefault();cancelDrag(dragState)}
function dropDrag(st){
 if(!st||st.dropping||st.finishTimer)return;
 st.dropping=true;
 if(st.raf)cancelAnimationFrame(st.raf);st.raf=0;
 var card=st.card,btn=card.querySelector(".pinbtn");
 card.classList.remove("pin-flip");
 card.classList.toggle("pinned",st.wantPin);
 if(btn){
  btn.classList.toggle("on",st.wantPin);
  var tip=st.wantPin?L("unpinTip"):L("pinTip");
  btn.setAttribute("data-tip",tip);btn.setAttribute("aria-label",tip);
  if(st.wantPin!==st.pin)pinPop(btn)}
 window.__orderEpoch=(window.__orderEpoch||0)+1;
 window.__ordering=true;
 var movedT=threadById(st.id);
 if(movedT)movedT.ui_order_at=Date.now()/1000;
 placeDragCard(st);
 var pay=syncOrderState();
 api("/api/threads/reorder",{order:pay.order,pinned:pay.pinned,
  moved:[st.id]}).then(function(r){
  window.__ordering=false;
  if(r&&r.error){toast(r.error);refreshSoon()}
 }).catch(function(){window.__ordering=false;toast(L("errFail"));refreshSoon()})}
function cancelDrag(st){
 if(!st||st.dropping||st.finishTimer)return;
 st.dropping=true;
 if(!st.moved){
  window.__dragging=false;endPointer();dragState=null;return}
 if(st.raf)cancelAnimationFrame(st.raf);st.raf=0;
 var card=st.card,ph=st.ph,box=st.box,btn=card.querySelector(".pinbtn");
 card.classList.remove("pin-flip");
 st.wantPin=st.pin;
 if(btn){
  btn.classList.toggle("on",st.pin);
  var tip=st.pin?L("unpinTip"):L("pinTip");
  btn.setAttribute("data-tip",tip);btn.setAttribute("aria-label",tip)}
 var target=st.origNext;
 if(target&&target.parentNode!==box)target=null;
 if(ph.nextElementSibling!==target){
  flipCards(function(){
   if(target&&target.parentNode===box)box.insertBefore(ph,target);
   else box.appendChild(ph)})}
 placeDragCard(st)}
document.addEventListener("pointerdown",onGripDown,{passive:false});
var recentLimit=5,recentOptions=[5,10,15,25];
try{var savedCount=Number(localStorage.getItem("cgRecentLimit"));
 if(recentOptions.indexOf(savedCount)>=0)recentLimit=savedCount}catch(e){}
function recentThreads(threads){
 return (threads||[]).slice(0,recentLimit)}
function setRecentLimit(value){
 recentLimit=value;
 try{localStorage.setItem("cgRecentLimit",value)}catch(e){}
 ddClose();
 renderRecentLimit();
 document.getElementById("recentValue").focus();
 refresh()}
function renderRecentLimit(){
 document.getElementById("recentValue").textContent=recentLimit;
 document.querySelector("#recentLimit .ddmenu").innerHTML=recentOptions.map(function(n){
  var selected=n===recentLimit;
  return '<div class="ddopt'+(selected?' sel':'')+'" role="option" tabindex="0"'+
   ' aria-selected="'+selected+'" onclick="setRecentLimit('+n+')">'+
   '<span class="ck">✓</span><span class="nm">'+n+'</span></div>'
 }).join("")}
renderRecentLimit();
function refresh(){
var epoch=window.__orderEpoch||0;
return api("/api/status").then(function(s){
var stale=(window.__orderEpoch||0)!==epoch||!!window.__ordering;
if(!stale)window.__s=s;
syncUpdateUi(s);
var healthEl=document.getElementById("guardHealth");
if(healthEl){
 var h=s.health,issue=h&&h.issues[0];
 healthEl.hidden=!h||h.status==="ok";
 healthEl.textContent=h&&h.status==="paused" ? L("pauseOK") :
  issue==="watch_loop_stalled" ? (LNG==="zh"?"守护无响应":"Guard stalled") :
  issue==="starting" ? (LNG==="zh"?"守护启动中":"Starting") :
  issue==="quota_unavailable" ? (LNG==="zh"?"额度未刷新，重试中":"Retrying quota") :
  (LNG==="zh"?"守护重试中":"Guard retrying")}
var q=s.quota;
var annRows=annRowsFor(s);
var ringrow=document.getElementById("ringrow");
var pausewrap=document.getElementById("pausewrap");
if(!q){
ringrow.innerHTML='<div style="flex:1;color:var(--dim);font-size:13px">'+
L("quotaNA")+"</div>";
pausewrap.innerHTML="";
var none=hinfoParts();
none.rows.innerHTML="";
none.host.innerHTML="";
newsHold=0;
}else{
ringrow.innerHTML=
ring(q.primary_used,L("w5"),fmtHM(q.primary_reset))+
ring(q.secondary_used,L("wk"),fmtMDHM(q.secondary_reset));
pausewrap.innerHTML='<button class="btn-pause" onclick="togglePause()">'+
(s.paused
?'<svg viewBox="0 0 12 12" aria-hidden="true"><path d="M4 1.8l6.2 4.2-6.2 4.2z" fill="currentColor"/></svg>'
:'<svg viewBox="0 0 12 12" aria-hidden="true"><rect x="3.2" y="2.4" width="1.9" height="7.2" rx=".6" fill="currentColor"/><rect x="6.9" y="2.4" width="1.9" height="7.2" rx=".6" fill="currentColor"/></svg>')+
'<span>'+(s.paused?L("resumeAll"):L("pauseAll"))+"</span></button>";
var cNum=(q.credits_count!==undefined)?q.credits_count:q.credits;
var cExp=(cNum&&q.credits_nearest_expiry)
?'<span class="cexp tip end" data-tip="'+esc(L("creditsExpTip"))+'">⏳ '+fmtMDHM(q.credits_nearest_expiry)+"</span>":"";
hinfoParts().rows.innerHTML=
kvRow(L("status"),'<b class="'+(q.allowed===false?"bad":"ok")+'">'+
(q.allowed===false?L("limited"):q.allowed===true?L("avail"):L("unknown"))+"</b>"+
(q.account?(' <span style="font-size:11px;color:var(--dim)">'+esc(q.account)+
(q.plan?(" · "+esc(q.plan)):"")+"</span>"):""))+
etaRow(L("eta5"),q,"eta_primary","rate_primary")+
etaRow(L("etaw"),q,"eta_secondary","rate_secondary","secondary_exhausted_at","eta_secondary_capped")+
kvRow(L("credits"),'<b>'+fmt(cNum)+"</b>"+cExp)+
annRows;
renderNews(s);
}
document.getElementById("chips").innerHTML=
s.dry_run?'<span class="chip dry">DRY-RUN</span>':"";
var defp=s.default_prompt||"";
var rows="";
var ts=recentThreads(s.threads);
var hadPin=ts.some(function(x){return x.ui_pin});
var splitDone=false;
for(var i=0;i<ts.length;i++){
var t=ts[i];
if(hadPin&&!splitDone&&!t.ui_pin){
rows+='<div class="pinsplit"></div>';splitDone=true}
var badges=badgesHtml(t);
var gripBtn='<span class="iconbtn grip tipn end" aria-hidden="true" data-tip="'+
esc(L("dragTip"))+'"><svg viewBox="0 0 10 16"><g fill="currentColor">'+
'<circle cx="3" cy="3.2" r="1.25"/><circle cx="3" cy="8" r="1.25"/>'+
'<circle cx="3" cy="12.8" r="1.25"/><circle cx="7" cy="3.2" r="1.25"/>'+
'<circle cx="7" cy="8" r="1.25"/><circle cx="7" cy="12.8" r="1.25"/>'+
"</g></svg></span>";
var pinBtn='<button type="button" class="iconbtn pinbtn'+(t.ui_pin?" on":"")+
' tipn end" data-tip="'+esc(t.ui_pin?L("unpinTip"):L("pinTip"))+
'" aria-label="'+esc(t.ui_pin?L("unpinTip"):L("pinTip"))+
'" onclick="togglePin(\''+jsq(t.id)+'\')"><svg viewBox="0 0 24 24" fill="none" '+
'stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">'+
'<path d="M12 17v5"/><path d="M9 10.76a2 2 0 0 1-1.11 1.79l-1.78.9A2 2 0 0 0 5 15.24V16a1 1 0 0 0 1 1h12a1 1 0 0 0 1-1v-.76a2 2 0 0 0-1.11-1.79l-1.78-.9A2 2 0 0 1 15 10.76V7a1 1 0 0 1 1-1 2 2 0 0 0 0-4H8a2 2 0 0 0 0 4 1 1 0 0 1 1 1z"/>'+
"</svg></button>";
var tries=(t.attempts&&t.attempts>t.resumes)?(L("tryPfx")+t.attempts+L("trySfx")):"";
var oc=t.last_outcome;
var ocMap={"goal_continue":"goalOK","uia_continue":"uiaOK","continued":"contOK","writer_busy":"writerBusy","usage_limit":"quotaWait","capacity_wait":"capacityWait","server_overloaded":"capacityWait","overloaded":"capacityWait"};
var ocTxt=oc?(L(ocMap[oc]||"")!==ocMap[oc]?L(ocMap[oc]):esc(oc)):"";
var cq0=s.quota||{};
var cc0=(cq0.credits_count!==undefined)?cq0.credits_count:cq0.credits;
var cInfo=(cc0?("×"+cc0):L("noneC"));
var cardSwitch='<div class="ctl tipn end" data-tip="'+esc(L("tipCard"))+'">'+
'<label class="sw"><input type="checkbox"'+(t.reset_card?" checked":"")+
' onchange="setT(\''+jsq(t.id)+'\',{reset_card:this.checked})"><i></i></label>'+
'<label>'+L("card")+'</label><span class="ccred" style="font-size:11px;color:var(--dim)">'+cInfo+"</span></div>";
var promptRow="";
if(!t.is_goal){
promptRow='<div class="prow"><label style="font-size:12px;color:var(--dim)">'+L("prompt")+"</label>"+
'<input type="text" id="pp_'+esc(t.id.slice(0,8))+'" value="'+esc(t.prompt)+
'" placeholder="'+esc(defp)+'" onchange="setT(\''+jsq(t.id)+'\',{prompt:this.value})">'+
'<button class="btn-mini" onclick="resetPrompt(\''+jsq(t.id)+'\')">'+L("resetD")+"</button></div>";
}
var rTip=t.is_goal?L("tipModelGoal"):L("tipModel");
var rsel='<div class="ctl tipn end" data-tip="'+esc(rTip)+'">'+
'<label>'+L("rsn")+'</label><div class="dd'+(t.is_goal?" dis":"")+
'" data-tid="'+esc(t.id)+'"><button type="button" class="ddbtn"'+
(t.is_goal?" disabled":"")+' aria-haspopup="listbox" onclick="ddToggle(this)">'+
esc(t.effort||L("inherit"))+'</button><div class="ddmenu" role="listbox">';
for(var j=0;j<eff.length;j++){rsel+='<div class="ddopt'+
((eff[j]===(t.effort||""))?" sel":"")+'" role="option" tabindex="0" data-v="'+
esc(eff[j])+'" data-l="'+esc(eff[j]||L("inherit"))+
'" onclick="ddPick(this,\'effort\')"><span class="ck">✓</span><span class="nm">'+
esc(eff[j]||L("inherit"))+"</span></div>"}
rsel+="</div></div></div>";
var mTip=t.is_goal?L("tipModelGoal"):L("tipModel");
var modelCtl='<div class="ctl tipn end" data-tip="'+esc(mTip)+'">'+
'<label>'+L("model")+'</label><div class="dd'+(t.is_goal?" dis":"")+
'" data-tid="'+esc(t.id)+'"><button type="button" class="ddbtn"'+
(t.is_goal?" disabled":"")+' aria-haspopup="listbox" onclick="ddToggle(this)">'+
esc(t.model?((window.__s&&window.__s.models||[]).filter(function(m){
return m.id===t.model}).map(function(m){return m.name})[0]||t.model):L("inherit"))+
'</button><div class="ddmenu" role="listbox">'+
'<div class="ddopt'+((t.model||"")===""?" sel":"")+
'" role="option" tabindex="0" data-v="" data-l="'+esc(L("inherit"))+
'" onclick="ddPick(this,\'model\')"><span class="ck">✓</span><span class="nm">'+
esc(L("inherit"))+"</span></div>"+ddModelOpts(t.model)+"</div></div></div>";
var pv=(t.priority===undefined||t.priority===null)?0:t.priority;
var pMax=Math.max(PRIO_MAX,pv);
var prioCtl='<div class="ctl dd prio tipn start" data-tip="'+esc(L("tipPrio"))+
'" data-tid="'+esc(t.id)+'"><button type="button" class="ddbtn"'+
' aria-haspopup="listbox" onclick="ddToggle(this)">P'+pv+
'</button><div class="ddmenu" role="listbox">';
for(var q=0;q<=pMax;q++){prioCtl+='<div class="ddopt'+(q===pv?" sel":"")+
'" role="option" tabindex="0" data-v="'+q+'" data-l="P'+q+
'" onclick="ddPick(this,\'priority\')"><span class="ck">✓</span>'+
'<span class="nm">P'+q+"</span>"+(q===0?'<small>'+L("prioTop")+"</small>":"")+
"</div>"}
prioCtl+="</div></div>";
rows+=
'<div class="tcard '+(t.guard?"guard":"")+(t.ui_pin?" pinned":"")+'" id="tc_'+
esc(t.id)+'" data-id="'+esc(t.id)+'">'+
'<div class="thead"><span class="dot"></span><span class="ttl">'+
esc((t.title||"")||String(t.id||"").slice(0,13))+'</span><span class="tbadges">'+badges+
'</span><span class="tacts">'+gripBtn+pinBtn+"</span></div>"+
'<div class="meta">'+L("lastUpd")+" "+fmtMS(t.updated_ms)+" · "+L("resumed")+" <em>"+fmt(t.resumes)+
"</em>"+L("times")+tries+

(ocTxt?(" · "+ocTxt):"")+"</div>"+
'<div class="controls">'+
'<div class="ctl tip start" data-tip="'+esc(L("tipGuard"))+'">'+
'<label class="sw"><input type="checkbox"'+(t.guard?" checked":"")+
' onchange="setT(\''+jsq(t.id)+'\',{guard:this.checked})"><i></i></label>'+
'<label>'+L("guard")+"</label></div>"+
'<div class="ctl tip" data-tip="'+esc(L("tipWeekly"))+'">'+
'<label class="sw"><input type="checkbox"'+(t.weekly?" checked":"")+
' onchange="setT(\''+jsq(t.id)+'\',{weekly:this.checked})"><i></i></label>'+
'<label>'+L("weekly")+"</label></div>"+
cardSwitch+"</div>"+
'<div class="controls2">'+modelCtl+rsel+prioCtl+"</div>"+promptRow+"</div>";
}
/* Rebuild only when the rendered content actually changed, and never while
   the user is pressing a control: replacing the nodes between pointerdown
   and click is what swallowed the first click on a card button. */
var blocked=stale||threadsInteractive()||window.__pressing||
 Date.now()<(window.__interactUntil||0);
if(!blocked){
 if(rows!==threadsSig){threadsSig=rows;
  document.getElementById("threads").innerHTML=rows||
  '<div class="card empty">'+L("noThread")+"</div>"}}
else{patchCardCredits(s)}
}).catch(function(e){
if(window.__updating){
 hinfoParts().rows.innerHTML=
 '<div style="color:var(--dim);font-size:13px">'+L("updRestarting")+"</div>";
 return}
var why=(e&&e.message==="timeout")?L("errTimeout"):L("errFail");
hinfoParts().rows.innerHTML=
'<div style="color:var(--danger);font-size:13px">'+L("errConn")+why+L("errHint")+
"schtasks /Run /TN codex-autoresume</div>"})}
function setT(id,o){api("/api/threads/"+id,o).then(function(r){
if(r&&r.error){toast(r.error);refresh();return}
var s=window.__s;
if(s&&s.threads){for(var i=0;i<s.threads.length;i++){var t=s.threads[i];
if(t.id!==id)continue;
if("guard" in o){t.guard=!!o.guard;
if(t.guard){t.phase="watching";t.phase_reason=""}
else{t.phase="";t.phase_reason="";t.run=null}
var c=document.getElementById("tc_"+id);
if(c){c.classList.toggle("guard",!!t.guard);
var tb=c.querySelector(".tbadges");if(tb)tb.innerHTML=badgesHtml(t)}}
if("weekly" in o)t.weekly=!!o.weekly;
if("reset_card" in o)t.reset_card=!!o.reset_card;
if("model" in o)t.model=o.model;
if("effort" in o)t.effort=o.effort;
if("prompt" in o)t.prompt=o.prompt;
if("priority" in o)t.priority=parseInt(o.priority,10)||0}}
var cs=(o.reset_card&&r&&r.credit)?r.credit.state:"";
var cm={armed:"creditArmed",no_credits:"creditNoCard",not_waiting:"creditNotWaiting",redeeming:"creditRedeeming",pending:"creditPending",off:"creditOff"}[cs];
toast(cm?L(cm):L("upd"));
if(cs==="redeeming")setTimeout(refresh,1500)
}).catch(function(){toast(L("errFail"))})}
function resetPrompt(id){api("/api/threads/"+id,{prompt:""}).then(function(){
var el=document.getElementById("pp_"+id.slice(0,8));if(el)el.value="";
var s=window.__s;
if(s&&s.threads){for(var i=0;i<s.threads.length;i++){
if(s.threads[i].id===id)s.threads[i].prompt=""}}
toast(L("restored"))
}).catch(function(){toast(L("errFail"))})}
function togglePause(){var s=window.__s;api("/api/pause",{paused:!s.paused}).then(
function(){toast(s.paused?L("resumeOK"):L("pauseOK"));refresh()})}
function applyLang(){
var els=document.querySelectorAll("[data-i18n]");
for(var i=0;i<els.length;i++){els[i].textContent=L(els[i].getAttribute("data-i18n"))}
var lb=document.getElementById("langBtn");
if(lb){var lt=L("langTip");lb.title=lt;lb.setAttribute("aria-label",lt)}
var tb=document.getElementById("themeBtn");if(tb){syncThemeUi()}
var ft=document.getElementById("foot");if(ft){ft.innerHTML=L("footer")}
var ld=document.getElementById("ld");if(ld){ld.textContent=L("loading")}
try{document.documentElement.lang=(LNG==="en")?"en":"zh-CN"}catch(e){}
try{document.title=(LNG==="en")?"Codex Guard Console":"Codex 守护控制台"}catch(e){}}
function toggleLang(){LNG=(LNG==="zh")?"en":"zh";
try{localStorage.setItem("cglang",LNG)}catch(e){}
applyLang();refresh()}
function initClk(id){
 var g=document.getElementById(id+"t");if(!g)return;var s="";
 for(var h=0;h<12;h++){var a=h*30*Math.PI/180,maj=h%3==0;
 var r1=maj?37.5:41,r2=44;
 s+='<line x1="'+(50+Math.sin(a)*r1)+'" y1="'+(50-Math.cos(a)*r1)+
 '" x2="'+(50+Math.sin(a)*r2)+'" y2="'+(50-Math.cos(a)*r2)+
 '" class="'+(maj?"tickmaj":"tick")+'"/>'}
 g.innerHTML=s}
function setHands(pfx,h,m,sec){
 var el=function(x){return document.getElementById(pfx+x)};
 if(!el("h")||!el("m")||!el("s"))return;   // faces not rendered yet
 var f=function(x){el("h").setAttribute("transform","rotate("+(h%12*30+m*.5)+" 50 50)");
 el("m").setAttribute("transform","rotate("+(m*6+sec*.1)+" 50 50)");
 el("s").setAttribute("transform","rotate("+(sec*6)+" 50 50)")}
 f()}
var PT_FMT=null;try{PT_FMT=new Intl.DateTimeFormat("en-US",
 {timeZone:"America/Los_Angeles",hourCycle:"h23",hour:"2-digit",
 minute:"2-digit",second:"2-digit",month:"2-digit",day:"2-digit"})}catch(e){}
function p2c(n){return (n<10?"0":"")+n}
function clockTick(){
 var d=new Date();
 setHands("clkL",d.getHours(),d.getMinutes(),d.getSeconds());
 var ll=document.getElementById("clkLlbl");
 if(ll)ll.innerHTML="<b>"+p2c(d.getHours())+":"+p2c(d.getMinutes())+":"+
 p2c(d.getSeconds())+"</b> "+L("clkLocal")+"<br>"+
 p2c(d.getMonth()+1)+"-"+p2c(d.getDate());
 if(PT_FMT){try{
 var pa={},fpa=PT_FMT.formatToParts(d);
 for(var i=0;i<fpa.length;i++){pa[fpa[i].type]=fpa[i].value}
 var H=+pa.hour%24;
 setHands("clkP",H,+pa.minute,+pa.second);
 var pl=document.getElementById("clkPlbl");
 if(pl)pl.innerHTML="<b>"+p2c(H)+":"+pa.minute+":"+pa.second+
 "</b> "+L("clkPT")+"<br>"+pa.month+"-"+pa.day;
 }catch(e){}}
}
initClk("clkL");initClk("clkP");clockTick();setInterval(clockTick,1000);
var THEME="auto";try{var _st=localStorage.getItem("cgtheme");
if(_st==="auto"||_st==="light"||_st==="dark")THEME=_st}catch(e){}
var MQL=(window.matchMedia?window.matchMedia("(prefers-color-scheme: light)"):null);
function themeIsLight(){return THEME==="auto"?(MQL?!!MQL.matches:false):THEME==="light"}
function syncThemeUi(){
var b=document.getElementById("themeBtn");if(!b)return;
b.setAttribute("data-mode",THEME);
var k=(THEME==="auto")?"themeAuto":(THEME==="light")?"themeLight":"themeDark";
var t=L(k);if(THEME==="auto"){t+=" · "+(themeIsLight()?L("themeLight"):L("themeDark"))}
b.title=t;b.setAttribute("aria-label",t)}
function applyTheme(){var light=themeIsLight();
document.documentElement.classList.toggle("light",light);
document.body.classList.toggle("light",light);
try{document.documentElement.style.colorScheme=light?"light":"dark"}catch(e){}
syncThemeUi()}
function _themeFade(){var b=document.body;b.classList.add("theming");
clearTimeout(_themeFade._t);
_themeFade._t=setTimeout(function(){b.classList.remove("theming")},420)}
function setTheme(m){THEME=m;try{localStorage.setItem("cgtheme",m)}catch(e){}
_themeFade();applyTheme();if(typeof refresh==='function')refresh()}
function cycleTheme(){setTheme(THEME==="auto"?"light":(THEME==="light"?"dark":"auto"))}
function _themeFollow(){if(THEME!=="auto")return;_themeFade();applyTheme()}
if(MQL){try{MQL.addEventListener("change",_themeFollow)}catch(e){
if(MQL.addListener)MQL.addListener(_themeFollow)}}
applyTheme();applyLang();refresh();
setInterval(function(){if(!document.hidden)refresh()},5000);
document.addEventListener("visibilitychange",function(){
if(!document.hidden){refresh()}});
window.addEventListener("focus",function(){refresh()});
</script></body></html>"""

PANEL_HTML = PANEL_HTML.replace("__CXR_VERSION__", __version__)






class ControlApi:
    def __init__(self, daemon):
        self.daemon = daemon
        self.httpd: ThreadingHTTPServer | None = None
        self.thread: threading.Thread | None = None

    def start(self, host: str, port: int) -> None:
        api = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):      # silence default stderr noise
                pass

            def _json(self, obj, code=200):
                body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type",
                                 "application/json; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                if self.path in ("/", "/index.html"):
                    body = PANEL_HTML.encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type",
                                     "text/html; charset=utf-8")
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                elif self.path == "/api/health":
                    self._json(api.daemon.health())
                elif self.path == "/api/status":
                    self._json(api.status())
                elif self.path == "/api/uia/probe":
                    from .uia import find_continue_buttons, probe_detailed
                    self._json({"buttons": find_continue_buttons(),
                                "detailed": probe_detailed()})
                else:
                    self._json({"error": "not found"}, 404)

            def do_POST(self):
                # JSON-only: cross-site form posts cannot set this type
                # without a CORS preflight, which this server never grants
                ctype = (self.headers.get("Content-Type") or "")
                if ctype.split(";")[0].strip().lower() != "application/json":
                    self._json({"error": "Content-Type must be "
                                         "application/json"}, 415)
                    return
                length = int(self.headers.get("Content-Length") or 0)
                payload = {}
                if length:
                    try:
                        payload = json.loads(
                            self.rfile.read(length).decode("utf-8"))
                    except ValueError:
                        self._json({"error": "bad json"}, 400)
                        return
                if self.path == "/api/pause":
                    self._json(api.set_paused(bool(payload.get("paused"))))
                    return
                if self.path == "/api/update":
                    if payload.get("confirm") is not True:
                        self._json({"error": "confirmation required"}, 400)
                        return
                    self._json(api.start_update())
                    return
                if self.path == "/api/update/check":
                    self._json(api.check_update())
                    return
                if self.path == "/api/stats/reset":
                    if payload.get("confirm") is not True:
                        self._json({"error": "confirmation required"}, 400)
                        return
                    self._json(api.reset_stats())
                    return
                if self.path == "/api/threads/reorder":
                    self._json(api.reorder(payload))
                    return
                if self.path.startswith("/api/threads/"):
                    tid = self.path[len("/api/threads/"):].strip("/")
                    self._json(api.set_thread(tid, payload))
                    return
                self._json({"error": "not found"}, 404)

        self.httpd = ThreadingHTTPServer((host, port), Handler)
        self.httpd.daemon_threads = True
        self.thread = threading.Thread(target=self.httpd.serve_forever,
                                       name="cxr-control", daemon=True)
        self.thread.start()

    def stop(self) -> None:
        if self.httpd is not None:
            self.httpd.shutdown()
            self.httpd.server_close()
            self.httpd = None

    # ------------------------------------------------------------- handlers

    def status(self) -> dict:
        d = self.daemon
        st = d.state
        view = None
        try:
            view = d.codex_view()
        except Exception:
            view = None
        if view is None:
            from .codexenv import CodexState
            try:
                codex = CodexState(d.codex_home)
                view = {"threads": codex.list_threads(limit=25),
                        "goals": {g["thread_id"]: g for g in codex.goals()},
                        "busy": codex.busy_threads()}
            except Exception:
                view = {}
        threads = view.get("threads") or []
        goals = view.get("goals") or {}
        busy = view.get("busy") or set()
        out_threads = []
        for info in threads:
            t = st.threads.get(info.id)
            goal = goals.get(info.id)
            tc = d._effective_thread_config(info.id, t)
            out_threads.append({
                "id": info.id,
                "account": ((info.creator_account_id[:6] + "…")
                            if info.creator_account_id else ""),
                "other_account": bool(
                    getattr(getattr(d, "_snapshot", None), "account_id", None)
                    and info.creator_account_id
                    and info.creator_account_id !=
                    getattr(getattr(d, "_snapshot", None), "account_id", None)),
                "title": (info.name or info.title or "").replace("\n", " ")[:60],
                "is_goal": goal is not None or bool(t and t.is_goal),
                "goal_status": (goal or {}).get("status"),
                "guard": bool(t and (t.tracked or t.manual)),
                "weekly": bool(tc.get("weekly_resume")),
                "model": tc.get("model") or "",
                "effort": tc.get("reasoning_effort") or "",
                "prompt": tc.get("prompt") or "",
                "reset_card": bool(tc.get("reset_card")),
                "priority": (int(t.priority)
                             if t is not None and t.priority is not None
                             else int(tc.get("priority") or 0)),
                # honest run state for NON-goal threads: "running" when a
                # live turn exists, "waiting" when a guarded thread is
                # parked on a quota window. Anything else stays unlabeled.
                "run": ("running" if info.id in busy else
                        ("waiting" if (t and (t.tracked or t.manual)
                         and t.last_kind in ("usage_primary", "usage_weekly"))
                         else None)),
                "resumes": (t.success_resumes if t else 0),
                "attempts": (t.total_resumes if t else 0),
                "last_outcome": t.last_outcome if t else "",
                "next_wake": (t.next_wake_iso[:19] if t and t.next_wake_iso
                              else None),
                "phase": t.phase if t else "",
                "phase_reason": t.phase_reason if t else "",
                "phase_at": t.phase_at if t else None,
                "ui_pin": bool(t and t.ui_pin),
                "ui_order": t.ui_order if t else None,
                "ui_order_at": t.ui_order_at if t else None,
                "updated_ms": info.updated_at_ms,
            })
        # pinned conversations first. Inside a group, cards placed by hand
        # keep their slot for a while (ORDER_HOLD_SECONDS); everything else
        # follows recency. Threads the user never placed (no ui_order) stay
        # above the group, so a fresh conversation appears right below the
        # pinned shelf.
        _now = time.time()
        _pinned = [i for i in out_threads if i.get("ui_pin")]
        _unpinned = [i for i in out_threads if not i.get("ui_pin")]
        out_threads = (_ui_group_order(_pinned, st.threads, _now)
                       + _ui_group_order(_unpinned, st.threads, _now))
        # show what the planner acts on: first-hand interruption evidence
        # overrides a snapshot that still trails at 99% after the account
        # already refused a turn
        _eff = getattr(d, "_effective_snapshot", None)
        snap = _eff(d._snapshot) if _eff else d._snapshot
        quota = None
        if snap:
            import time as _time
            from .usage import (WINDOW_EPOCH_TOLERANCE, eta_epoch,
                                pooled_ratio, simulate_primary_eta,
                                simulate_weekly_eta)
            samples = getattr(d, "_usage_samples", [])
            eta_p, rate_p, _ = eta_epoch(samples, 1, 3600)
            # Codex quota model: 5h blocks refill fully at their end and
            # gate the weekly drain; the weekly quota accumulates across
            # blocks. NO fallbacks: every rate/ratio is measured, or the
            # row shows "--".   t is pooled over completed 5h windows
            # because one block's integer-rounded ds swings it too much.
            #   rate_p: primary %/h over the trailing hour (min 10min span)
            #   t:      weekly-% per primary-%, pooled within-block
            win_sec = (snap.primary.window_duration_mins or 300) * 60
            P = snap.primary.used_percent
            S = snap.secondary.used_percent
            b = snap.primary.resets_at
            cur = None
            if (st and b is not None and st.weekly_ratio_b is not None
                    and abs(st.weekly_ratio_b - b)
                    <= WINDOW_EPOCH_TOLERANCE
                    and None not in (st.weekly_ratio_p0, st.weekly_ratio_p1,
                                     st.weekly_ratio_s0,
                                     st.weekly_ratio_s1)):
                dp = st.weekly_ratio_p1 - st.weekly_ratio_p0
                ds = st.weekly_ratio_s1 - st.weekly_ratio_s0
                if dp > 0 and ds > 0:
                    cur = {"b": st.weekly_ratio_b, "dp": dp, "ds": ds}
            t = pooled_ratio(st.weekly_ratio_windows if st else [], cur)
            now = _time.time()
            eta_p = simulate_primary_eta(now, P, rate_p)
            eta_s, capped, _reason = simulate_weekly_eta(
                now, P, S, rate_p, t, b, snap.secondary.resets_at, win_sec)
            rate_s = (rate_p * t) if (rate_p and t) else None
            # weekly ETA retention: while the 5h block is exhausted nothing
            # burns, so t is unmeasurable — freeze the last valid value
            # instead of dropping to "--". If the weekly quota is itself
            # exhausted, both projections are meaningless: "--".
            if S is not None and S >= 100:
                eta_p = None
                eta_s = None
                capped = False
                rate_s = None
            elif P is not None and P >= 100:
                # freeze only within a measured generation: with no pooled
                # t (fresh install / upgrade) an old generation's ETA must
                # not resurface
                eta_s = st.last_weekly_eta if t is not None else None
                capped = False
                rate_s = None
            elif eta_s is not None:
                st.last_weekly_eta = eta_s
            elif capped:
                # the weekly resets before exhaustion: there is no ETA to
                # freeze, and an older generation's value must not resurface
                st.last_weekly_eta = None
            quota = {
                "primary_used": snap.primary.used_percent,
                "primary_reset": snap.primary.resets_at,
                "secondary_used": snap.secondary.used_percent,
                "secondary_reset": snap.secondary.resets_at,
                "account": ((snap.account_id[:6] + "…") if snap.account_id else ""),
                "plan": snap.plan_type,
                "secondary_exhausted_at": (
                    st.secondary_exhausted_at if st else None),
                "credits": snap.reset_credits_count,
                "allowed": snap.ordinary_usage_allowed,
                "fetched_at": getattr(d, "_snapshot_wall", None),
                "eta_primary": eta_p,
                "rate_primary": round(rate_p, 2) if rate_p else None,
                "eta_secondary": eta_s,
                "rate_secondary": round(rate_s, 2) if rate_s else None,
                "eta_secondary_capped": bool(capped),
                "weekly_ratio": round(t, 4) if t else None,
                "weekly_ratio_windows": (len(st.weekly_ratio_windows)
                                         if st else 0),
                "credits_count": snap.reset_credits_count,
                "credits_nearest_expiry": (
                    min((c.expires_at for c in snap.available_reset_credits
                         if c.expires_at), default=None) or None),
            }
        ann = d.cached_announcement()
        if ann and ann.get("posts"):
            # the panel renders news_log; the raw 80-post merge would only
            # bloat every status poll
            ann = {k: v for k, v in ann.items() if k != "posts"}
        return {
            "version": __version__,
            "health": d.health() if hasattr(d, "health") else None,
            "paused": bool(st and st.paused),
            "dry_run": bool(d.cfg["general"]["dry_run"]),
            "quota": quota,
            "models": d.cached_models(),
            "default_prompt": d.cfg["resume"]["prompt_generic"],
            "announcement": ann,
            "credit_events": list((st.credit_events if st else []))[-5:],
            "reset_events": list((st.reset_events if st else []))[-8:],
            "news_log": list((st.news_log if st else []))[-60:],
            "event_log": list((st.event_log if st else []))[-300:],
            "update": d.cached_update(),
            "threads": out_threads,
        }

    def start_update(self) -> dict:
        fn = getattr(self.daemon, "begin_update", None)
        if fn is None:
            return {"started": False, "error": "update is not supported"}
        try:
            return fn()
        except Exception as e:     # never let the panel see a stack trace
            return {"started": False, "error": str(e)[:300]}

    def check_update(self) -> dict:
        """Force a fresh release check; this never starts the updater."""
        fn = getattr(self.daemon, "update_info", None)
        if fn is None:
            return {"update": None, "error": "update is not supported"}
        try:
            fn(force=True)
        except Exception as e:
            return {"update": None, "error": str(e)[:300]}
        return {"update": self.daemon.cached_update()}

    def reset_stats(self) -> dict:
        """Zero the displayed resumed/attempts counters.

        Daily/global budget counters are untouched; stats_reset_at stops
        load_state from re-deriving successes out of the kept history.
        """
        from datetime import datetime, timezone
        st = self.daemon.state
        now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
        for t in st.threads.values():
            t.success_resumes = 0
            t.total_resumes = 0
        st.stats_reset_at = now_iso
        save_state(st)
        self.daemon._state_mtime = os.path.getmtime(st.state_path)
        return {"reset": True, "at": now_iso}

    def set_paused(self, paused: bool) -> dict:
        st = self.daemon.state
        st.paused = paused
        save_state(st)
        self.daemon._state_mtime = os.path.getmtime(st.state_path)
        return {"paused": paused}

    def set_thread(self, thread_id: str, payload: dict) -> dict:
        st = self.daemon.state
        t = st.thread(thread_id)
        if "guard" in payload:
            if payload["guard"]:
                arm_thread(t)
            else:
                t.manual = False
                t.tracked = False
                t.phase = ""
                t.phase_reason = ""
                t.phase_at = None
                t.phase_turn_id = None
                t.resume_floor_turn_id = None
                t.resume_floor_open = False
                t.delivered_turn_id = None
        if "weekly" in payload:
            t.guard_weekly = bool(payload["weekly"])
        if "model" in payload:
            t.guard_model = str(payload["model"] or "") or None
        if "effort" in payload:
            t.guard_effort = str(payload["effort"] or "") or None
        if "prompt" in payload:
            t.guard_prompt = str(payload["prompt"] or "").strip() or None
        if "reset_card" in payload:
            t.guard_reset_card = bool(payload["reset_card"])
        if "priority" in payload:
            try:
                prio = int(payload["priority"])
            except (TypeError, ValueError):
                prio = 0
            t.priority = max(0, prio)
        if "ui_pin" in payload:
            pin = bool(payload["ui_pin"])
            if pin != t.ui_pin:
                t.ui_order_at = time.time()
            t.ui_pin = pin
        save_state(st)
        self.daemon._state_mtime = os.path.getmtime(st.state_path)
        resp = {"thread": thread_id, "guard": t.manual,
                "weekly": t.guard_weekly, "model": t.guard_model,
                "effort": t.guard_effort, "prompt": t.guard_prompt,
                "reset_card": t.guard_reset_card, "priority": t.priority,
                "ui_pin": t.ui_pin}
        if "reset_card" in payload:
            # evaluate immediately instead of waiting for the next tick, and
            # tell the panel whether the switch can act right now
            if t.guard_reset_card:
                self.daemon._wake.set()
                resp["credit"] = self.daemon.credit_status(thread_id)
            else:
                resp["credit"] = {"state": "off"}
        return resp

    def reorder(self, payload: dict) -> dict:
        """Persist the panel's visual order and pinned set.

        The client sends the full visible order, so a drop across the pin
        separator can change both rank and group in one atomic write.
        """
        st = self.daemon.state
        order = payload.get("order")
        if (not isinstance(order, list)
                or not all(isinstance(x, str) and x for x in order)):
            return {"error": "order must be a list of thread ids"}
        pinned = payload.get("pinned")
        pinned_set = (set(x for x in pinned if isinstance(x, str))
                      if isinstance(pinned, list) else set())
        moved = payload.get("moved")
        # older callers send no ``moved``; treat the whole arrangement as
        # deliberate so their order still holds for a while
        moved_set = (set(x for x in moved if isinstance(x, str))
                     if isinstance(moved, list) else None)
        now = time.time()
        for idx, thread_id in enumerate(order):
            t = st.thread(thread_id)
            t.ui_order = idx * 10
            t.ui_pin = thread_id in pinned_set
            if moved_set is None or thread_id in moved_set:
                t.ui_order_at = now
        save_state(st)
        self.daemon._state_mtime = os.path.getmtime(st.state_path)
        return {"ordered": len(order),
                "pinned": len([x for x in order if x in pinned_set])}


def _fmt_ms(ms: int | None) -> str | None:
    if not ms:
        return None
    from datetime import datetime, timezone
    return datetime.fromtimestamp(
        ms / 1000, tz=timezone.utc).strftime("%m-%d %H:%M") + " UTC"
