"""The privacy report: one local HTML page listing every flag with a boxed screenshot.

Opened through `studio review`, its buttons save straight to privacy/decisions.json. Opened as a
plain file, it still works and offers the decisions as a download instead.
"""

from __future__ import annotations

import html
import json
from pathlib import Path

from . import timeline as tlmod
from .workdir import Work, read_json


def _thumb(frame: Path, box: list[int], screen_size: list[int], out: Path) -> bool:
    try:
        from PIL import Image, ImageDraw
    except ImportError:
        return False
    if not frame.exists():
        return False
    with Image.open(frame) as im:
        sx, sy = im.width / screen_size[0], im.height / screen_size[1]
        b = [box[0] * sx, box[1] * sy, box[2] * sx, box[3] * sy]
        pad_x, pad_y = 160 * sx, 90 * sy
        crop = (
            max(0, b[0] - pad_x),
            max(0, b[1] - pad_y),
            min(im.width, b[2] + pad_x),
            min(im.height, b[3] + pad_y),
        )
        c = im.crop(tuple(int(v) for v in crop)).convert("RGB")
        d = ImageDraw.Draw(c)
        d.rectangle(
            [b[0] - crop[0] - 3, b[1] - crop[1] - 3, b[2] - crop[0] + 3, b[3] - crop[1] + 3],
            outline=(255, 40, 40),
            width=3,
        )
        if c.width > 900:
            c = c.resize((900, int(c.height * 900 / c.width)))
        out.parent.mkdir(parents=True, exist_ok=True)
        c.save(out, quality=82)
    return True


def report_data(w: Work) -> dict:
    """The privacy flags with their thumbnails and where each lands in the cut (shared with the
    review page)."""
    doc = read_json(w / "privacy" / "flags.json")
    flags = doc["flags"]
    tl_path = w / "cut" / "timeline.json"
    tl = read_json(tl_path) if tl_path.exists() else None
    rows = []
    for f in flags:
        thumb = w / "privacy" / "thumbs" / f"{f['id']}.jpg"
        if not thumb.exists():
            _thumb(w / "privacy" / "frames" / f["frame"], f["box"], doc["screen_size"], thumb)
        in_cut = None
        prog = None
        spans: list = []
        if tl:
            spans = tlmod.map_range(tl, f["t0"], f["t1"])
            in_cut = bool(spans)
            prog = spans[0][0] if spans else None
        rows.append(
            {
                "id": f["id"],
                "kind": f["kind"],
                "label": f["label"],
                "masked": f.get("masked", ""),
                "severity": f["severity"],
                "t0": f["t0"],
                "t1": f["t1"],
                "box": f["box"],
                "thumb": f"thumbs/{f['id']}.jpg" if thumb.exists() else None,
                "frame": f"frames/{f['frame']}",
                "in_cut": in_cut,
                "prog": prog,
                "spans": [[round(a, 2), round(b, 2)] for a, b in spans],
            }
        )
    return {
        "name": w.name,
        "screen": Path(w.source["screen"]).as_uri(),
        "screen_size": doc["screen_size"],
        "frames_read": doc.get("frames_read"),
        "pending": "keep" if (w.plan.get("privacy") or {}).get("pending") == "keep" else "blur",
        "flags": rows,
    }


def write_report(w: Work) -> Path:
    data = report_data(w)
    out = w / "privacy" / "report.html"
    # Raw JSON inside <script type="application/json">: escape "<" so nothing can close the tag.
    payload = json.dumps(data).replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
    out.write_text(
        PAGE.replace("__TITLE__", html.escape(f"Privacy review · {w.name}")).replace("__DATA__", payload)
    )
    return out


PAGE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>__TITLE__</title>
<style>
:root{--bg:#fafaf9;--fg:#1c1917;--muted:#78716c;--card:#fff;--line:#e7e5e4;--red:#dc2626;--amber:#d97706;--green:#16a34a}
@media (prefers-color-scheme:dark){:root{--bg:#1c1917;--fg:#f5f5f4;--muted:#a8a29e;--card:#292524;--line:#44403c}}
*{box-sizing:border-box}body{margin:0;font:15px/1.45 -apple-system,BlinkMacSystemFont,"Inter",sans-serif;background:var(--bg);color:var(--fg)}
header{position:sticky;top:0;z-index:5;background:var(--bg);border-bottom:1px solid var(--line);padding:12px 20px;display:flex;gap:16px;align-items:center;flex-wrap:wrap}
h1{font-size:17px;margin:0;flex:1 1 auto}.muted{color:var(--muted)}
main{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1.1fr);gap:20px;padding:20px}
@media (max-width:900px){main{grid-template-columns:1fr}}
.player{position:sticky;top:70px;align-self:start}.player video{width:100%;border-radius:10px;background:#000}
.stage{position:relative}.stage .hl{position:absolute;border:3px solid var(--red);border-radius:4px;pointer-events:none;display:none}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:12px;margin-bottom:12px}
.card.off{opacity:.55}.row{display:flex;gap:8px;align-items:center;flex-wrap:wrap}
.badge{font-size:12px;font-weight:600;padding:2px 8px;border-radius:99px;border:1px solid var(--line)}
.auto{color:var(--red)}.review{color:var(--amber)}.state{margin-left:auto;font-weight:600}
.card img{width:100%;border-radius:8px;margin-top:8px;cursor:pointer;border:1px solid var(--line)}
button{font:inherit;padding:5px 11px;border-radius:8px;border:1px solid var(--line);background:var(--card);color:var(--fg);cursor:pointer}
button.primary{background:var(--fg);color:var(--bg)}button:hover{border-color:var(--muted)}
select{font:inherit;padding:4px 8px;border-radius:8px}
#saved{font-size:13px}
</style></head><body>
<header><h1>__TITLE__</h1>
<span class="muted" id="summary"></span>
<label class="muted">Show <select id="filter"><option value="cut">in the cut</option><option value="all">all flags</option><option value="review">needs review</option></select></label>
<button id="blurPending">Blur all pending</button>
<button id="download" hidden>Download decisions.json</button>
<span id="saved" class="muted"></span></header>
<main><div class="player"><div class="stage"><video id="v" controls preload="metadata"></video><div class="hl" id="hl"></div></div>
<p class="muted">Click a flag to jump to that moment. Red flags are blurred automatically; amber ones are blurred unless you choose <b>Leave it</b>. Every choice is saved for the next render (<code>studio make</code> re-renders only what changed).</p></div>
<div id="list"></div></main>
<script id="data" type="application/json">__DATA__</script>
<script>
const D=JSON.parse(document.getElementById('data').textContent);
const served=location.protocol.startsWith('http');
const token=new URLSearchParams(location.search).get('token')||'';
let decisions={};
const v=document.getElementById('v');v.src=served?'/media/screen':D.screen;
const fmt=t=>{t=Math.max(0,t);const m=Math.floor(t/60),s=Math.floor(t%60);return m+':'+String(s).padStart(2,'0')};
function state(f){const d=decisions[f.id];if(d)return d;return f.severity==='auto'?'blur':D.pending}
function label(f){const d=decisions[f.id];if(f.severity==='auto')return d==='keep'?'Not blurred':'Blurred';return d==='keep'?'Left as is':d==='blur'?'Blurred (confirmed)':(D.pending==='keep'?'Pending: left as is unless you blur it':'Pending: blurred by default')}
async function save(){
  const body=JSON.stringify({version:1,flags:decisions});
  if(served){const r=await fetch('/api/decisions?token='+encodeURIComponent(token),{method:'POST',headers:{'content-type':'application/json'},body});
    document.getElementById('saved').textContent=r.ok?'Saved '+new Date().toLocaleTimeString():'Could not save ('+r.status+')';}
  else{document.getElementById('download').hidden=false;document.getElementById('saved').textContent='Not saved yet: download and put it in privacy/';}
}
function set(id,d){decisions[id]=d;render();save()}
function seek(f){v.currentTime=f.t0+0.4;v.pause();const hl=document.getElementById('hl');
  const r=v.getBoundingClientRect(),sx=r.width/D.screen_size[0],sy=(r.width*D.screen_size[1]/D.screen_size[0])/D.screen_size[1];
  hl.style.left=(f.box[0]*sx-4)+'px';hl.style.top=(f.box[1]*sy-4)+'px';hl.style.width=((f.box[2]-f.box[0])*sx+8)+'px';hl.style.height=((f.box[3]-f.box[1])*sy+8)+'px';hl.style.display='block';}
v.addEventListener('play',()=>document.getElementById('hl').style.display='none');
function render(){
  const flt=document.getElementById('filter').value;const list=document.getElementById('list');list.innerHTML='';
  let shown=0,pend=0;
  for(const f of D.flags){
    if(f.severity==='review'&&!decisions[f.id])pend++;
    if(flt==='cut'&&f.in_cut===false)continue;
    if(flt==='review'&&f.severity!=='review')continue;
    shown++;
    const c=document.createElement('div');c.className='card'+(state(f)==='keep'?' off':'');
    const head=document.createElement('div');head.className='row';
    const b=document.createElement('span');b.className='badge '+f.severity;b.textContent=f.severity==='auto'?'auto-blur':'review';
    const t=document.createElement('span');t.textContent=fmt(f.t0)+'–'+fmt(f.t1)+(f.prog!=null?'  (video '+fmt(f.prog)+')':f.in_cut===false?'  (not in the cut)':'');
    const k=document.createElement('span');k.className='muted';k.textContent=f.kind+': '+f.label+(f.masked?' · '+f.masked:'');
    const s=document.createElement('span');s.className='state';s.textContent=label(f);
    head.append(b,t,k,s);c.append(head);
    if(f.thumb){const img=document.createElement('img');img.src=f.thumb;img.alt='Flagged area';img.onclick=()=>seek(f);c.append(img)}
    const acts=document.createElement('div');acts.className='row';acts.style.marginTop='8px';
    const go=document.createElement('button');go.textContent='Jump to moment';go.onclick=()=>seek(f);acts.append(go);
    if(f.severity==='auto'){const u=document.createElement('button');u.textContent=state(f)==='keep'?'Blur again':'Undo blur';u.onclick=()=>set(f.id,state(f)==='keep'?'blur':'keep');acts.append(u)}
    else{const y=document.createElement('button');y.className='primary';y.textContent='Blur it';y.onclick=()=>set(f.id,'blur');
      const n=document.createElement('button');n.textContent='Leave it';n.onclick=()=>set(f.id,'keep');acts.append(y,n)}
    c.append(acts);list.append(c);
  }
  document.getElementById('summary').textContent=D.flags.length+' flags from '+(D.frames_read||'?')+' frames read · '+pend+' pending · showing '+shown;
}
document.getElementById('filter').onchange=render;
document.getElementById('blurPending').onclick=()=>{for(const f of D.flags)if(f.severity==='review'&&!decisions[f.id])decisions[f.id]='blur';render();save()};
document.getElementById('download').onclick=()=>{const a=document.createElement('a');a.href=URL.createObjectURL(new Blob([JSON.stringify({version:1,flags:decisions},null,2)],{type:'application/json'}));a.download='decisions.json';a.click()};
(async()=>{if(served){try{const r=await fetch('/api/decisions?token='+encodeURIComponent(token));if(r.ok)decisions=(await r.json()).flags||{}}catch(e){}}render()})();
</script></body></html>
"""
