"""The studio-wide view: every project in the studio folder, what's being made in each right now,
and every video each one holds with its versions. Served by any review server at /projects.

Projects are the work folders beside this one (the studio folder holds one per recording). A
project's own review page runs in its own server; /projects links to it when that server is up,
and starts it (in the background, without opening a window) when the owner asks to open it.
"""

from __future__ import annotations

import html
import json
import re
from pathlib import Path

from . import autoreview, history
from .workdir import Work, read_json

NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._()&+,'-]{0,200}")


def root(w: Work) -> Path:
    return w.path.parent


def _project_dir(w: Work, name: object) -> Path | None:
    """A sibling work folder by name, or None (never anything outside the studio folder)."""
    if not isinstance(name, str) or not NAME.fullmatch(name) or ".." in name:
        return None
    d = (root(w) / name).resolve()
    if d.parent != root(w).resolve() or not (d / "source.json").is_file():
        return None
    return d


def _link(w: Work, d: Path) -> str | None:
    """The review page of a project whose server is running (its registry, and its pid is still
    a review server: after a restart the pid may belong to something else)."""
    if d == w.path:
        return "/"
    try:
        info = json.loads((d / "review" / "server.json").read_text(encoding="utf-8"))
        if autoreview._is_review_server(int(info["pid"])):
            return autoreview.url(info)
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def listing(w: Work) -> list[dict]:
    """Every project, without other projects' links: a page's token opens only its own folder's
    files, and another project's page (and its token) is handed out only when the owner asks to
    open it (POST /api/projects/open). A project made before history shows its versions once its
    own review server has run (it adopts what it holds then)."""
    out = []
    for p in history.all_projects(root(w)):
        d = (root(w) / p["name"]).resolve()
        p["here"] = d == w.path
        p["open"] = p["here"] or _link(w, d) is not None
        out.append(p)
    return out


def poster(w: Work, name: str, vid: str, v: str) -> Path | None:
    d = w.path if name in ("", w.name) else _project_dir(w, name)
    if not d or not history.VIDEO_ID.fullmatch(vid or "") or not (v or "").isdigit():
        return None
    try:
        doc = read_json(d / "history" / "versions.json")
        for e in doc["videos"].get(vid) or []:
            if e.get("v") == int(v) and isinstance(e.get("poster"), str):
                f = (d / e["poster"]).resolve()
                if (d / "history").resolve() in f.parents and f.suffix == ".jpg" and f.is_file():
                    return f
    except (FileNotFoundError, ValueError, KeyError, TypeError, AttributeError):
        pass
    return None


def open_link(w: Work, name: object) -> str | None:
    d = _project_dir(w, name)
    if not d:
        return None
    link = _link(w, d)
    if link:
        return link
    info = autoreview.start(Work(d), open_page=False, quiet=True)
    return autoreview.url(info) if info else None


PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="referrer" content="no-referrer"><meta name="color-scheme" content="dark"><link rel="icon" href="data:,">
<title>Studio · projects</title>
<style nonce="__NONCE__">
:root{--bg:#0a0b0f;--deck:#13151c;--deck2:#1b1e28;--line:#2a2e3c;--fg:#f3f2ef;--mut:#9b9eac;--ink:#0a0b0f;
--edit:#14c8a8;--clip:#8b5cf6;--ok:#38d97a;--warn:#ffb020;--bad:#ff4d5e}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);font:15px/1.45 -apple-system,BlinkMacSystemFont,"Inter","Segoe UI",sans-serif}
header{position:sticky;top:0;z-index:5;background:#0a0b0fe8;backdrop-filter:blur(14px);border-bottom:1px solid var(--line);padding:14px 22px;display:flex;gap:14px;align-items:center;flex-wrap:wrap}
header h1{margin:0;font-size:18px}header .mut{color:var(--mut);font-size:13px}
.mark{width:28px;height:28px;border-radius:9px;background:conic-gradient(from 210deg,var(--bad),var(--warn),var(--edit),#3d8bff,var(--clip),var(--bad))}
main{padding:18px 22px 60px;display:grid;gap:18px}
.proj{background:var(--deck);border:1px solid #ffffff12;border-radius:18px;padding:16px}
.proj.running{border-color:var(--ok);box-shadow:0 0 0 1px var(--ok),0 0 40px #38d97a22}
.ph{display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin-bottom:12px}
.ph h2{margin:0;font-size:19px;letter-spacing:-.01em;overflow-wrap:anywhere}
.badge{font-size:11.5px;font-weight:800;padding:3px 9px;border-radius:99px;background:#ffffff14;color:var(--mut)}
.badge.run{background:var(--ok);color:var(--ink)}.badge.bad{background:var(--bad);color:var(--ink)}.badge.here{background:var(--edit);color:var(--ink)}
.grow{flex:1}
button,a.btn{font:inherit;font-size:13px;font-weight:800;border:0;border-radius:10px;padding:8px 13px;cursor:pointer;background:var(--edit);color:var(--ink);text-decoration:none}
button:focus-visible,a:focus-visible{outline:3px solid #fff;outline-offset:2px}
.vids{display:grid;grid-template-columns:repeat(auto-fill,minmax(190px,1fr));gap:10px}
.v{background:var(--deck2);border-radius:12px;padding:8px;display:grid;gap:6px;min-width:0}
.v.making{outline:2px solid var(--ok)}
.pic{aspect-ratio:16/9;border-radius:8px;background:#000;display:grid;place-items:center;color:var(--mut);font-size:12px;overflow:hidden}
.pic img{width:100%;height:100%;object-fit:cover}
.vt{font-size:13px;font-weight:700;display:flex;gap:6px;align-items:center;min-width:0}.vt span{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.k{font-size:10px;font-weight:800;letter-spacing:.06em;text-transform:uppercase;padding:1px 6px;border-radius:5px;background:var(--clip);color:#fff;flex:none}.k.long{background:var(--edit);color:var(--ink)}
.vm{font-size:12px;color:var(--mut)}.vm.making{color:var(--ok);font-weight:700}.vm.queued{color:var(--warn);font-weight:700}
.empty{color:var(--mut)}
@media (max-width:600px){header,main{padding-left:16px;padding-right:16px}}
</style></head><body>
<header><div class="mark" aria-hidden="true"></div><h1>Projects</h1><span class="mut" id="sum"></span><span class="grow"></span><a class="btn" id="back" href="/">← Back to this video</a></header>
<main id="list"></main>
<script id="data" type="application/json">__DATA__</script>
<script nonce="__NONCE__">
"use strict";
let L=JSON.parse(document.getElementById('data').textContent);
const token=new URLSearchParams(location.search).get('token')||'';
const api=p=>p+(p.includes('?')?'&':'?')+'token='+encodeURIComponent(token);
document.getElementById('back').href=api('/');
const $=id=>document.getElementById(id);
function h(tag,attrs,...kids){const e=document.createElement(tag);for(const [k,v] of Object.entries(attrs||{})){if(v==null||v===false)continue;
  if(k==='class')e.className=v;else if(k.startsWith('on'))e.addEventListener(k.slice(2),v);else e.setAttribute(k,v===true?'':String(v));}
  for(const c of kids.flat()){if(c==null||c===false)continue;e.append(c instanceof Node?c:document.createTextNode(String(c)));}return e;}
const fmt=t=>{if(t==null||isNaN(t))return'';t=Math.max(0,Math.floor(t));const m=Math.floor(t/60),s=t%60;return m+':'+String(s).padStart(2,'0')};
const ago=sec=>{if(!sec)return'';const d=Date.now()/1000-sec;if(d<60)return'just now';if(d<3600)return Math.round(d/60)+' min ago';if(d<86400)return Math.round(d/3600)+' h ago';return Math.round(d/86400)+' d ago'};
async function openP(p,btn){if(p.here){location.href=api('/');return}btn.disabled=true;btn.textContent='Opening…';
  try{const r=await fetch(api('/api/projects/open'),{method:'POST',headers:{'content-type':'application/json'},body:JSON.stringify({name:p.name})});const j=await r.json();if(j.url){location.href=j.url;return}}catch(e){}
  btn.disabled=false;btn.textContent='Couldn’t open it'}
function render(){const list=$('list');list.textContent='';
  const run=L.filter(p=>p.make&&p.make.status==='running').length;const nv=L.reduce((a,p)=>a+(p.videos||[]).length,0);
  $('sum').textContent=L.length+' project'+(L.length===1?'':'s')+' · '+nv+' video'+(nv===1?'':'s')+(run?' · '+run+' making now':'');
  if(!L.length){list.append(h('div',{class:'empty'},'No projects yet.'));return}
  for(const p of L){const m=p.make||{};const running=m.status==='running';
    const el=h('section',{class:'proj'+(running?' running':'')});
    const btn=h('button',{type:'button',onclick:e=>openP(p,e.currentTarget)},p.here?'Open its review page':'Open review page');
    el.append(h('div',{class:'ph'},h('h2',{},p.name),p.here?h('span',{class:'badge here'},'this page'):'',
      running?h('span',{class:'badge run'},'● making: '+(m.current||'starting')+(m.elapsed?' · '+fmt(m.elapsed):'')):m.status==='failed'?h('span',{class:'badge bad'},'last make failed'):'',
      h('span',{class:'badge'},(p.videos||[]).length+' videos'),h('span',{class:'badge'},'active '+ago(p.at)),h('span',{class:'grow'}),btn));
    if(p.error){el.append(h('div',{class:'empty'},p.error));list.append(el);continue}
    const g=h('div',{class:'vids'});
    for(const v of p.videos||[]){const lv=v.live||{};const vs=v.versions||[];const last=vs[vs.length-1];
      const pic=h('div',{class:'pic'},last&&last.poster?h('img',{alt:'',loading:'lazy',src:api('/history-poster?p='+encodeURIComponent(p.name)+'&video='+encodeURIComponent(v.id)+'&v='+last.v)}):(v.exists?'made':'not made yet'));
      g.append(h('div',{class:'v'+(lv.state==='making'?' making':'')},pic,h('div',{class:'vt'},h('i',{class:'k'+(v.kind==='long'?' long':'')},v.kind==='long'?'long':'clip'),h('span',{title:v.title},v.title)),
        h('div',{class:'vm '+(lv.state||'')},lv.state==='making'?'● making ('+lv.step+')':lv.state==='queued'?'queued':(vs.length?'v'+last.v+' · '+vs.length+' version'+(vs.length===1?'':'s'):'no versions yet')+(v.gone?' · dropped':''))))}
    el.append(g);list.append(el)}}
render();
(function poll(){fetch(api('/api/projects')).then(r=>r.ok?r.json():null).then(j=>{if(j&&Array.isArray(j.projects)){L=j.projects;render()}}).catch(()=>{})
  .finally(()=>setTimeout(poll,L.some(p=>p.make&&p.make.status==='running')?2500:10000))})();
</script></body></html>
"""


def page_html(items: list[dict], nonce: str, here: str = "") -> str:
    data = json.dumps(items, ensure_ascii=False).replace("<", "\\u003c").replace(">", "\\u003e")
    data = data.replace("&", "\\u0026")
    del here  # the data says which project is this page's
    return PAGE.replace("__NONCE__", html.escape(nonce)).replace("__DATA__", data)
