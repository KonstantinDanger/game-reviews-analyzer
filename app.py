#!/usr/bin/env python3
"""Аналізатор відгуків Steam: локальний застосунок з інтерфейсом у браузері.
Запуск:  python app.py   (потрібні лише Python 3.9+ та Ollama; нічого більше встановлювати не треба)."""
import argparse, collections, json, re, sys, threading, time, traceback, uuid, webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

import engine

JOB = None
JOB_LOCK = threading.Lock()
PORT = 8765


# ============================ фонові завдання ============================
class Job(engine.Ctx):
    """Завдання, що виконується у фоні: пошук ігор або аналіз."""

    def __init__(self, kind, pause, ollama, key=""):
        super().__init__(pause, ollama, key)
        self.id = uuid.uuid4().hex[:8]
        self.kind = kind
        self.state = "running"
        self.phase_name, self.phase_idx, self.phase_count = "", 0, 0
        self.done, self.total, self.label = 0, 0, ""
        self.logs = collections.deque(maxlen=200)
        self.result, self.error = None, None
        self.cancel_event = threading.Event()
        self.started, self.finished = time.time(), None

    def log(self, msg):
        line = f"{time.strftime('%H:%M:%S')}  {msg}"
        self.logs.append(line)
        print(line, flush=True)

    def phase(self, idx, count, name):
        self.phase_idx, self.phase_count, self.phase_name = idx, count, name
        self.done, self.total, self.label = 0, 0, ""
        self.log(f"Етап {idx} з {count}: {name}")

    def progress(self, done, total, label=""):
        self.done, self.total, self.label = done, total, label

    def check(self):
        if self.cancel_event.is_set():
            raise engine.Cancelled()

    def summary(self):
        return {"id": self.id, "kind": self.kind, "state": self.state, "phase": self.phase_name,
                "phase_idx": self.phase_idx, "phase_count": self.phase_count, "done": self.done,
                "total": self.total, "label": self.label, "log": list(self.logs)[-60:],
                "result": self.result, "error": self.error,
                "elapsed": round((self.finished or time.time()) - self.started)}


def start_job(job, fn, params):
    global JOB
    with JOB_LOCK:
        if JOB and JOB.state == "running":
            raise engine.EngineError("Зараз уже виконується інше завдання. Дочекайтесь його завершення або натисніть «Зупинити».")
        JOB = job

    def runner():
        try:
            job.result = fn(job, params)
            job.state = "done"
        except engine.Cancelled:
            job.state = "cancelled"
            job.log("Зупинено. Усе завантажене й розібране збережено, наступний запуск продовжить з цього місця.")
        except engine.EngineError as e:
            job.state, job.error = "error", str(e)
            job.log("Помилка: " + str(e))
        except Exception as e:      # непередбачена помилка: показуємо людині й друкуємо деталі в консоль
            job.state, job.error = "error", f"Несподівана помилка: {e}"
            traceback.print_exc()
        finally:
            job.finished = time.time()
    threading.Thread(target=runner, daemon=True).start()


def job_find(job, p):
    db = engine.connect()
    games, skipped = engine.find_games(db, job, p["tags"], p["want"], p["min_reviews"], p["strict"], p["order"])
    if not games:
        raise engine.EngineError("Підходящих ігор не знайдено. Зменште мінімум відгуків, змініть «Збіг тегів» на "
                                 "«Будь-які теги» або оберіть менше тегів.")
    result = {"games": games, "skipped": skipped, "tags": p["tags"], "tag_names": p["tag_names"]}
    (engine.OUT / "last_search.json").write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
    return result


# ============================ перевірка параметрів ============================
def number(body, key, low, high, default, cast=int):
    try:
        value = cast(body.get(key, default))
    except (TypeError, ValueError):
        raise engine.EngineError(f"Некоректне значення параметра «{key}».")
    return max(low, min(high, value))


def ollama_url(body):
    url = str(body.get("ollama") or "").strip() or engine.OLLAMA_URL
    if not re.match(r"^https?://[\w.\-:\[\]]+/?$", url):
        raise engine.EngineError("Адреса Ollama має вигляд http://127.0.0.1:11434")
    return url


def int_list(values, limit=200):
    if not isinstance(values, list):
        raise engine.EngineError("Очікується список.")
    out = []
    for v in values[:limit]:
        if not str(v).isdigit():
            raise engine.EngineError("У списку мають бути лише числа.")
        out.append(int(v))
    return out


# ============================ HTTP ============================
class Handler(BaseHTTPRequestHandler):
    server_version = "ReviewAnalyzer"

    def log_message(self, *args):
        pass

    # --- допоміжне ---
    def send_bytes(self, code, data, ctype, extra=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def send_json(self, obj, code=200):
        self.send_bytes(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def trusted(self):
        """Захист від звернень зі сторонніх сайтів: приймаємо лише запити до локальної адреси."""
        allowed = {f"127.0.0.1:{PORT}", f"localhost:{PORT}"}
        if self.headers.get("Host", "") not in allowed:
            return False
        origin = self.headers.get("Origin")
        return origin is None or origin in {f"http://{h}" for h in allowed}

    def body(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length > 1_000_000:
            raise engine.EngineError("Запит завеликий.")
        raw = self.rfile.read(length) if length else b""
        try:
            data = json.loads(raw.decode("utf-8") or "{}")
        except ValueError:
            raise engine.EngineError("Некоректний запит.")
        return data if isinstance(data, dict) else {}

    def dispatch(self, method):
        if not self.trusted():
            return self.send_json({"error": "Заборонено."}, 403)
        url = urlparse(self.path)
        query = {k: v[0] for k, v in parse_qs(url.query).items()}
        try:
            if method == "GET" and url.path == "/":
                return self.send_bytes(200, PAGE.encode("utf-8"), "text/html; charset=utf-8")
            if method == "GET" and url.path.startswith("/report/"):
                return self.report_file(unquote(url.path[len("/report/"):]), query)
            handler = (ROUTES_GET if method == "GET" else ROUTES_POST).get(url.path)
            if not handler:
                return self.send_json({"error": "Не знайдено."}, 404)
            return self.send_json(handler(query if method == "GET" else self.body()))
        except engine.EngineError as e:
            return self.send_json({"error": str(e)}, 400)
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception as e:
            traceback.print_exc()
            return self.send_json({"error": f"Несподівана помилка: {e}"}, 500)

    def do_GET(self):
        self.dispatch("GET")

    def do_POST(self):
        self.dispatch("POST")

    def report_file(self, name, query):
        if not re.fullmatch(r"[A-Za-z0-9._-]+\.(html|csv)", name):
            return self.send_json({"error": "Не знайдено."}, 404)
        path = engine.REPORTS / name
        if not path.is_file():
            return self.send_json({"error": "Звіт не знайдено."}, 404)
        extra = {}
        if name.endswith(".csv") or query.get("download"):
            extra["Content-Disposition"] = f'attachment; filename="{name}"'
        ctype = "text/csv; charset=utf-8" if name.endswith(".csv") else "text/html; charset=utf-8"
        self.send_bytes(200, path.read_bytes(), ctype, extra)


# ============================ API ============================
def api_state(_):
    return {"ollama": engine.list_models(), "defaults": {"model": engine.DEFAULT_MODEL, "pause": 1.5, "ollama": engine.OLLAMA_URL},
            "last_search": read_json(engine.OUT / "last_search.json"), "reports": engine.list_reports(),
            "job": JOB.summary() if JOB else None}


def read_json(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def api_tags(q):
    ctx = engine.Ctx(pause=0.4, key=q.get("key", ""))
    return {"tags": engine.load_tags(ctx, force=bool(q.get("force")))}


def api_job(_):
    return JOB.summary() if JOB else {"state": "idle", "kind": "", "log": []}


def api_ollama(q):
    return engine.list_models(ollama_url({"ollama": q.get("url", "")}))


def api_reports(_):
    return {"reports": engine.list_reports()}


def api_cached(q):
    db = engine.connect()
    try:
        return {"games": engine.cached_games(db, q.get("model") or engine.DEFAULT_MODEL)}
    finally:
        db.close()


def api_cache_status(b):
    db = engine.connect()
    try:
        model = str(b.get("model") or engine.DEFAULT_MODEL)
        speed = engine.meta_get(db, "speed:" + model)
        return {"status": engine.cache_status(db, int_list(b.get("appids", [])), model, number(b, "per_type", 5, 1000, 100)),
                "speed": float(speed) if speed else None}
    finally:
        db.close()


def api_find(b):
    tags = int_list(b.get("tags", []), 10)
    if not tags:
        raise engine.EngineError("Оберіть хоча б один тег.")
    names = [str(n)[:60] for n in (b.get("tag_names") or [])][:10]
    params = {"tags": tags, "tag_names": names, "want": number(b, "want", 1, 100, 24),
              "min_reviews": number(b, "min_reviews", 0, 10_000_000, 500), "strict": bool(b.get("strict", True)),
              "order": b.get("order") if b.get("order") in engine.ORDERS else "topsellers"}
    start_job(Job("find", number(b, "pause", 0, 30, 1.5, float), engine.OLLAMA_URL), job_find, params)
    return {"started": True}


def api_analyze(b):
    appids = int_list(b.get("appids", []), 200)
    if not appids:
        raise engine.EngineError("Виберіть хоча б одну гру.")
    mode = "cache" if b.get("mode") == "cache" else "full"
    model = str(b.get("model") or engine.DEFAULT_MODEL).strip()[:100]
    params = {"appids": appids, "per_type": number(b, "per_type", 5, 1000, 100), "sort": "helpful" if b.get("sort") == "helpful" else "recent",
              "model": model, "refresh": bool(b.get("refresh")), "mode": mode,
              "tags": [str(n)[:60] for n in (b.get("tags") or [])][:10]}
    start_job(Job("analyze", number(b, "pause", 0, 30, 1.5, float), ollama_url(b)), engine.run_analysis, params)
    return {"started": True}


def api_cancel(_):
    if JOB and JOB.state == "running":
        JOB.cancel_event.set()
        JOB.log("Зупиняю після поточного кроку…")
    return {"ok": True}


def api_addgame(b):
    text = str(b.get("query", "")).strip()
    match = re.search(r"/app/(\d+)", text) or re.fullmatch(r"\s*(\d+)\s*", text)
    if not match:
        raise engine.EngineError("Вставте ID гри або посилання на її сторінку в магазині (store.steampowered.com/app/…).")
    db = engine.connect()
    try:
        return {"game": engine.add_game(db, engine.Ctx(pause=0.5), int(match.group(1)))}
    finally:
        db.close()


ROUTES_GET = {"/api/state": api_state, "/api/tags": api_tags, "/api/job": api_job, "/api/ollama": api_ollama,
              "/api/reports": api_reports, "/api/cached": api_cached}
ROUTES_POST = {"/api/find": api_find, "/api/analyze": api_analyze, "/api/cancel": api_cancel,
               "/api/cache-status": api_cache_status, "/api/addgame": api_addgame}


# ============================ сторінка ============================
PAGE_CSS = """
body{min-height:100vh}
.top{display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap;padding:12px 20px;background:var(--teal);border-bottom:1px solid var(--teal-line)}
.brand{font-weight:650;font-size:17px;display:flex;align-items:center;gap:10px}
.brand svg{width:22px;height:22px;flex:none}
.pill{display:inline-flex;align-items:center;gap:8px;background:var(--teal-dim);color:var(--text);border:1px solid var(--teal-line);border-radius:999px;padding:5px 12px;font:inherit;font-size:13px;cursor:pointer}
.dot{width:9px;height:9px;border-radius:50%;background:var(--muted)}.dot.ok{background:var(--teal-text)}.dot.bad{background:var(--warn)}
.steps{display:flex;gap:6px;padding:10px 16px;background:var(--panel);border-bottom:1px solid var(--line);flex-wrap:wrap;justify-content:center}
.step-btn{display:flex;align-items:center;gap:8px;background:none;border:1px solid transparent;color:var(--muted);padding:6px 14px;border-radius:8px;font:inherit;cursor:pointer}
.step-btn .n{display:inline-grid;place-items:center;width:24px;height:24px;border-radius:50%;background:var(--panel-2);font-size:13px}
.step-btn:hover:not(:disabled){color:var(--text)}
.step-btn[aria-current=step]{color:var(--text);background:var(--panel-2);border-color:var(--line)}
.step-btn[aria-current=step] .n{background:var(--accent);color:#fff}
.step-btn:disabled{opacity:.4;cursor:not-allowed}
main{max-width:1060px;margin:0 auto;padding:20px 16px 60px}
.card{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:18px 20px;margin-bottom:16px}
.card h2{margin:0 0 4px;font-size:19px}.card h3{margin:0 0 8px;font-size:15px;color:var(--teal-text)}
.hint,.muted{color:var(--muted)}.hint{margin:0 0 12px}
.row{display:flex;gap:10px;align-items:center;flex-wrap:wrap}.between{justify-content:space-between}
.actions{display:flex;gap:10px;flex-wrap:wrap;margin-top:16px;align-items:center}.actions .grow{flex:1}
input,select{background:var(--bg);color:var(--text);border:1px solid var(--line);border-radius:8px;padding:8px 10px;font:inherit;width:100%;min-width:0}
input:focus,select:focus{border-color:var(--accent-hi)}input:disabled{opacity:.6}
label{display:flex;flex-direction:column;gap:5px;font-size:13px;color:var(--muted)}
label.check{flex-direction:row;align-items:center;gap:8px;color:var(--text);font-size:14px}label.check input{width:auto}
.help{font-size:12px;color:var(--muted)}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(230px,1fr));gap:14px}
.btn{font:inherit;background:var(--panel-2);color:var(--text);border:1px solid var(--line);border-radius:8px;padding:8px 14px;cursor:pointer;text-decoration:none;display:inline-block}
.btn:hover:not(:disabled){border-color:var(--teal-line);background:#30353c}
.btn.primary{background:var(--accent);border-color:var(--accent);color:#fff;font-weight:600}
.btn.primary:hover:not(:disabled){background:var(--accent-hi);border-color:var(--accent-hi)}
.btn.danger{border-color:var(--error);color:var(--error);background:transparent}
.btn.small{padding:4px 10px;font-size:13px}
.btn:disabled{opacity:.45;cursor:not-allowed}
:focus-visible{outline:2px solid var(--accent-hi);outline-offset:2px}
.chips{display:flex;flex-wrap:wrap;gap:8px}
.chip{font:inherit;font-size:13.5px;background:var(--panel-2);color:var(--text);border:1px solid var(--line);border-radius:999px;padding:5px 12px;cursor:pointer}
.chip:hover{border-color:var(--teal-line)}
.chip.on{background:var(--teal);border-color:var(--teal-line);color:#fff}
.chip small{color:var(--muted);margin-left:4px}.chip.on small{color:var(--teal-text)}
#tagList{margin:12px 0;max-height:210px;overflow:auto;padding:2px}
.selrow{display:flex;gap:10px;align-items:flex-start;margin-top:6px}.selrow .label{padding-top:5px;color:var(--muted);white-space:nowrap}
.wrap{overflow-x:auto;border:1px solid var(--line);border-radius:10px}
table{border-collapse:collapse;width:100%}
th{background:var(--teal-dim);color:var(--teal-text);font-weight:600;font-size:13px;text-align:left;white-space:nowrap}
th button{all:unset;cursor:pointer}th button:hover{color:#fff}th button:focus-visible{outline:2px solid var(--accent-hi)}
td,th{padding:8px 10px;border-bottom:1px solid var(--line);vertical-align:middle}
tbody tr:last-child td{border-bottom:0}
tbody tr:hover td{background:var(--panel-2)}tr.off td{opacity:.55}
td.num{text-align:right;white-space:nowrap}
td input[type=checkbox]{width:18px;height:18px;accent-color:var(--accent)}
.gcell{display:flex;gap:10px;align-items:center;min-width:240px}
.thumb{width:92px;height:43px;object-fit:cover;border-radius:4px;background:var(--bg);flex:none}
.gname{font-weight:600}.gname a{color:var(--text);text-decoration:none}.gname a:hover{color:var(--accent-text);text-decoration:underline}
.tagsmall{font-size:12px;color:var(--muted)}
.toolbar{display:flex;gap:10px;flex-wrap:wrap;margin:12px 0}.toolbar input{flex:1;min-width:180px;width:auto}
.job{margin-top:16px;background:var(--teal-dim);border:1px solid var(--teal-line);border-radius:10px;padding:14px}
.bar{height:10px;background:var(--bg);border-radius:6px;overflow:hidden;margin:10px 0 8px}
.bar i{display:block;height:100%;width:0;background:var(--accent-hi);transition:width .4s}
.log{background:var(--bg);border:1px solid var(--line);border-radius:8px;padding:10px;max-height:190px;overflow:auto;font:12px/1.5 ui-monospace,Consolas,monospace;white-space:pre-wrap;margin:10px 0}
.job-msg{margin-top:8px}
.alert{border:1px solid var(--line);border-left:4px solid var(--warn);background:var(--panel-2);padding:10px 14px;border-radius:8px;margin:10px 0}
.alert.err{border-left-color:var(--error)}
.alert .row{margin-top:8px}
details summary{cursor:pointer;color:var(--accent-text);margin:12px 0 8px}
.summary{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:12px;margin-top:8px}
.stat{background:var(--bg);border:1px solid var(--line);border-radius:10px;padding:10px 12px}
.stat b{display:block;font-size:20px}.stat span{font-size:12px;color:var(--muted)}
.presets{display:flex;gap:6px;margin-top:6px;flex-wrap:wrap}
.cachedItem{display:flex;justify-content:space-between;gap:10px;align-items:center;padding:6px 0;border-bottom:1px solid var(--line)}
#rFrame{width:100%;height:calc(100vh - 260px);min-height:480px;border:1px solid var(--line);border-radius:10px;background:var(--bg)}
#toast{position:fixed;left:50%;bottom:22px;transform:translateX(-50%);background:var(--teal);color:#fff;border:1px solid var(--teal-line);padding:10px 18px;border-radius:10px;opacity:0;pointer-events:none;transition:opacity .25s;max-width:90vw;z-index:9}
#toast.show{opacity:1}
[hidden]{display:none!important}
@media(max-width:640px){.card{padding:14px}.thumb{width:64px;height:30px}.step-btn{padding:6px 8px}.selrow{flex-direction:column;gap:4px}}
"""

PAGE_JS = r"""
"use strict";
const $=(s,r=document)=>r.querySelector(s);
const $$=(s,r=document)=>[...r.querySelectorAll(s)];
function h(tag,props,...kids){
  const el=document.createElement(tag);
  for(const [k,v] of Object.entries(props||{})){
    if(v===null||v===undefined||v===false)continue;
    if(k==='class')el.className=v;
    else if(k.startsWith('on'))el.addEventListener(k.slice(2),v);
    else el.setAttribute(k,v===true?'':v);
  }
  for(const kid of kids.flat()){if(kid===null||kid===undefined||kid===false)continue;el.append(kid.nodeType?kid:document.createTextNode(String(kid)))}
  return el;
}
const fmt=n=>Number(n||0).toLocaleString('uk-UA');
const store={get(k,d){try{const v=localStorage.getItem(k);return v===null?d:JSON.parse(v)}catch(e){return d}},
             set(k,v){try{localStorage.setItem(k,JSON.stringify(v))}catch(e){}}};
async function api(path,opts={}){
  const init={method:opts.method||'GET',headers:{}};
  if(opts.body!==undefined){init.method='POST';init.headers['Content-Type']='application/json';init.body=JSON.stringify(opts.body)}
  let res;try{res=await fetch(path,init)}catch(e){throw new Error('Немає зв’язку із застосунком. Чи ще працює вікно з програмою?')}
  let data=null;try{data=await res.json()}catch(e){}
  if(!res.ok)throw new Error((data&&data.error)||('Помилка '+res.status));
  return data;
}
let toastTimer=null;
function toast(msg){const t=$('#toast');t.textContent=msg;t.classList.add('show');clearTimeout(toastTimer);toastTimer=setTimeout(()=>t.classList.remove('show'),4200)}

const DEF={want:24,min:500,order:'topsellers',strict:'strict',per:100,sort:'recent',model:'',pause:1.5,ollama:'',key:'',refresh:false};
const S={P:Object.assign({},DEF,store.get('ra.params',{})),sel:store.get('ra.sel',[]),picked:new Set(store.get('ra.picked',[])),
  found:[],extra:store.get('ra.extra',[]),allTags:[],tagMap:new Map(),cache:{},speed:null,job:null,reports:[],
  ollama:{ok:false,models:[]},defaults:{},step:1,sortKey:'order',sortDir:1,prog:null,cachedList:[]};
function save(){store.set('ra.params',S.P);store.set('ra.sel',S.sel);store.set('ra.picked',[...S.picked]);store.set('ra.extra',S.extra)}
const tagName=id=>(S.tagMap.get(id)||{}).en||('#'+id);

/* ---------- кроки ---------- */
function canGo(n){return n===1||(n===2&&S.found.length>0)||(n===3&&S.picked.size>0)||(n===4&&S.reports.length>0)}
function go(n){
  if(!canGo(n))return;
  S.step=n;
  $$('.view').forEach(v=>v.hidden=v.id!=='s'+n);
  $$('.step-btn').forEach(b=>{const k=+b.dataset.step;b.disabled=!canGo(k);if(k===n)b.setAttribute('aria-current','step');else b.removeAttribute('aria-current')});
  if(n===2){renderGames();refreshCache();loadCached()}
  if(n===3){syncParams();refreshCache();renderSummary();checkModel()}
  if(n===4)renderReports();
  window.scrollTo(0,0);
}
function refreshSteps(){$$('.step-btn').forEach(b=>{b.disabled=!canGo(+b.dataset.step)})}

/* ---------- теги ---------- */
async function loadTags(force){
  $('#tagError').hidden=true;
  try{
    let q='/api/tags?';if(force)q+='force=1&';if(S.P.key)q+='key='+encodeURIComponent(S.P.key);
    const r=await api(q);
    S.allTags=r.tags;S.tagMap=new Map(r.tags.map(t=>[t.id,t]));
    renderTags();renderGames();
  }catch(e){
    const box=$('#tagError');box.hidden=false;
    $('#tagErrorText').textContent=e.message;
    $('#keyInput').value=S.P.key||'';
    renderTags();
  }
}
function tagLabel(t){const uk=t.uk&&t.uk.toLowerCase()!==t.en.toLowerCase()?t.uk:'';return [t.en,uk]}
function renderTags(){
  const q=$('#tagSearch').value.trim().toLowerCase();
  let list=q?S.allTags.filter(t=>t.en.toLowerCase().includes(q)||(t.uk||'').toLowerCase().includes(q)).slice(0,80):S.allTags.slice(0,48);
  if(/^\d+$/.test(q))list=[{id:+q,en:'Тег з ID '+q,uk:''},...list];
  const box=$('#tagList');box.replaceChildren();
  if(!list.length)box.append(h('span',{class:'muted'},S.allTags.length?'Нічого не знайдено.':'Список тегів ще не завантажено.'));
  for(const t of list){
    const on=S.sel.some(s=>s.id===t.id);const [en,uk]=tagLabel(t);
    box.append(h('button',{type:'button',class:'chip'+(on?' on':''),'aria-pressed':String(on),onclick:()=>toggleTag(t)},en,uk&&h('small',null,uk)));
  }
  $('#tagHeading').textContent=q?'Результати пошуку':'Популярні теги';
}
function toggleTag(t){
  const i=S.sel.findIndex(s=>s.id===t.id);
  if(i>=0)S.sel.splice(i,1);else S.sel.push({id:t.id,en:t.en,uk:t.uk||''});
  save();renderTags();renderSel();
}
function renderSel(){
  const box=$('#tagSel');box.replaceChildren();
  if(!S.sel.length)box.append(h('span',{class:'muted'},'ще нічого не обрано'));
  for(const t of S.sel)box.append(h('button',{type:'button',class:'chip on',title:'Прибрати',onclick:()=>toggleTag(t)},t.en+' ×'));
  $('#btnFind').disabled=!S.sel.length||jobRunning();
}

/* ---------- завдання ---------- */
let timer=null;
const jobRunning=()=>!!(S.job&&S.job.state==='running');
function watchJob(){if(timer)return;tick();timer=setInterval(tick,1000)}
async function tick(){
  let j;
  try{j=await api('/api/job')}catch(e){$('#job1-msg')&&0;return}
  S.job=j;if(j.state==='idle'){stopWatch();return}
  renderJob(j);
  if(j.state!=='running'){stopWatch();await onFinished(j)}
  updateButtons();
}
function stopWatch(){clearInterval(timer);timer=null;updateButtons()}
function updateButtons(){
  const run=jobRunning();
  $('#btnFind').disabled=run||!S.sel.length;
  $('#btnRun').disabled=run||!S.picked.size||!S.ollama.ok;
  $('#btnCache').disabled=run||!S.picked.size;
}
function mountJob(p){
  if(p.dataset.mounted)return;p.dataset.mounted='1';
  const id=p.id;
  p.replaceChildren(
    h('div',{id:id+'-phase',class:'job-phase'}),
    h('div',{class:'bar'},h('i',{id:id+'-fill'})),
    h('div',{class:'row between'},h('span',{id:id+'-label'}),h('span',{id:id+'-eta',class:'muted'})),
    h('pre',{class:'log',id:id+'-log','aria-live':'polite'}),
    h('div',{class:'row'},h('button',{class:'btn danger',id:id+'-stop',type:'button',onclick:cancelJob},'Зупинити')),
    h('div',{id:id+'-msg',class:'job-msg'}));
}
function renderJob(j){
  const p=j.kind==='find'?$('#job1'):$('#job3');if(!p)return;
  mountJob(p);p.hidden=false;
  const q=s=>$('#'+p.id+'-'+s);const run=j.state==='running';
  q('phase').textContent=j.phase?`Етап ${j.phase_idx} з ${j.phase_count}: ${j.phase}`:(j.kind==='find'?'Пошук ігор у магазині Steam':'');
  const pct=j.total>0?Math.min(100,Math.round(100*j.done/j.total)):(run?0:(j.state==='done'?100:0));
  q('fill').style.width=pct+'%';
  q('label').textContent=run?(j.total>0?`${j.label?j.label+' · ':''}${fmt(j.done)} з ${fmt(j.total)}`:(j.label||'Працюю…')):'';
  const key=j.id+':'+j.phase_idx;
  if(!S.prog||S.prog.key!==key||j.done<S.prog.d0)S.prog={key,t0:Date.now(),d0:j.done};
  let eta='';
  if(run&&j.total>0&&j.done>S.prog.d0){
    const el=(Date.now()-S.prog.t0)/1000;
    if(el>6){const left=(j.total-j.done)*el/(j.done-S.prog.d0);eta='залишилось ≈ '+(left<90?Math.round(left)+' с':Math.round(left/60)+' хв')}
  }
  q('eta').textContent=eta;
  const log=q('log');const atEnd=log.scrollTop+log.clientHeight>=log.scrollHeight-8;
  log.textContent=j.log.join('\n');if(atEnd)log.scrollTop=log.scrollHeight;
  q('stop').hidden=!run;
  const msg=q('msg');msg.replaceChildren();
  if(j.state==='error')msg.append(h('div',{class:'alert err'},j.error));
  if(j.state==='cancelled')msg.append(h('div',{class:'alert'},'Зупинено. Усе завантажене й розібране збережено, наступний запуск продовжить з цього місця.'));
}
async function cancelJob(){try{await api('/api/cancel',{body:{}})}catch(e){toast(e.message)}}
async function onFinished(j){
  if(j.state!=='done')return;
  if(j.kind==='find'){
    const fresh=j.result.games.map(g=>Object.assign({},g,{src:'search'}));
    const keep=S.found.filter(g=>g.src!=='search'&&S.picked.has(g.appid));
    S.found=[...fresh,...keep];S.picked=new Set(S.found.map(g=>g.appid));
    save();refreshSteps();toast(`Знайдено ігор: ${fresh.length}. Приберіть зайві й переходьте далі.`);go(2);
  }else{
    await loadReports();
    if(S.reports.length){S.curReport=j.result.report;go(4)}
  }
}
function syncParams(){
  const P=S.P;
  $('#pWant').value=P.want;$('#pMin').value=P.min;$('#pOrder').value=P.order;$('#pStrict').value=P.strict;
  $('#aPer').value=P.per;$('#aSort').value=P.sort;$('#aModel').value=P.model||S.defaults.model||'';
  $('#aPause').value=P.pause;$('#aOllama').value=P.ollama||S.defaults.ollama||'';$('#aRefresh').checked=!!P.refresh;
}
function readParams(){
  const num=(id,d,lo,hi)=>{const v=parseFloat($(id).value);return Number.isFinite(v)?Math.max(lo,Math.min(hi,v)):d};
  const P=S.P;
  P.want=Math.round(num('#pWant',P.want,1,100));P.min=Math.round(num('#pMin',P.min,0,1e7));
  P.order=$('#pOrder').value;P.strict=$('#pStrict').value;
  P.per=Math.round(num('#aPer',P.per,5,1000));P.sort=$('#aSort').value;P.model=$('#aModel').value.trim();
  P.pause=num('#aPause',P.pause,0,30);P.ollama=$('#aOllama').value.trim();P.refresh=$('#aRefresh').checked;
  save();
}
async function startFind(){
  readParams();
  if(!S.sel.length)return toast('Оберіть хоча б один тег.');
  try{
    await api('/api/find',{body:{tags:S.sel.map(t=>t.id),tag_names:S.sel.map(t=>t.en),want:S.P.want,min_reviews:S.P.min,
      strict:S.P.strict==='strict',order:S.P.order,pause:S.P.pause}});
    const p=$('#job1');p.dataset.mounted='';p.hidden=false;S.job={state:'running'};updateButtons();watchJob();
  }catch(e){toast(e.message)}
}
async function startAnalyze(mode){
  readParams();
  const ids=S.found.filter(g=>S.picked.has(g.appid)).map(g=>g.appid);
  if(!ids.length)return toast('Виберіть хоча б одну гру.');
  try{
    await api('/api/analyze',{body:{appids:ids,per_type:S.P.per,sort:S.P.sort,model:S.P.model||S.defaults.model,refresh:S.P.refresh&&mode==='full',
      mode,pause:S.P.pause,ollama:S.P.ollama,tags:S.sel.map(t=>t.en)}});
    const p=$('#job3');p.dataset.mounted='';p.hidden=false;S.job={state:'running'};updateButtons();watchJob();
  }catch(e){toast(e.message)}
}

/* ---------- ігри ---------- */
const gTotal=g=>(g.pos||0)+(g.neg||0);
const gPct=g=>gTotal(g)?Math.round(100*g.pos/gTotal(g)):0;
function cacheText(g){
  const c=S.cache[g.appid];
  if(!c||!c.fetched)return h('span',{class:'muted'},'—');
  return h('span',{title:'Розібрано моделлю з завантажених відгуків (за поточними параметрами кроку 3)'},`${fmt(c.analyzed)} з ${fmt(c.fetched)} розібрано`);
}
function renderGames(){
  const body=$('#gBody');body.replaceChildren();
  const f=$('#gFilter').value.trim().toLowerCase();
  const key=S.sortKey,dir=S.sortDir;
  const idx=new Map(S.found.map((g,i)=>[g.appid,i]));
  let list=S.found.filter(g=>!f||g.name.toLowerCase().includes(f));
  const val={name:g=>g.name.toLowerCase(),total:gTotal,pct:gPct,order:g=>idx.get(g.appid),cache:g=>(S.cache[g.appid]||{}).analyzed||0}[key];
  list.sort((a,b)=>{const x=val(a),y=val(b);return (x<y?-1:x>y?1:0)*dir});
  for(const g of list){
    const on=S.picked.has(g.appid);
    const tags=(g.tags||[]).slice(0,5).map(tagName).join(' · ');
    body.append(h('tr',{class:on?'':'off'},
      h('td',null,h('input',{type:'checkbox','aria-label':'Аналізувати '+g.name,checked:on,onchange:e=>{e.target.checked?S.picked.add(g.appid):S.picked.delete(g.appid);save();renderGames();refreshSteps();renderSummary()}})),
      h('td',null,h('div',{class:'gcell'},
        h('img',{class:'thumb',loading:'lazy',alt:'',src:`https://cdn.akamai.steamstatic.com/steam/apps/${g.appid}/header.jpg`,onerror:e=>{e.target.style.display='none'}}),
        h('div',null,h('div',{class:'gname'},h('a',{href:`https://store.steampowered.com/app/${g.appid}/`,target:'_blank',rel:'noopener'},g.name)),
          h('div',{class:'tagsmall'},[g.released,tags].filter(Boolean).join(' · ')||('ID '+g.appid))))),
      h('td',{class:'num'},fmt(gTotal(g))),
      h('td',{class:'num'},gTotal(g)?gPct(g)+'%':'—'),
      h('td',null,cacheText(g))));
  }
  $('#gEmpty').hidden=S.found.length>0;
  $('#pickCount').textContent=`Вибрано ${S.picked.size} з ${S.found.length}`;
  $$('#gHead th[data-key]').forEach(th=>{const b=$('button',th);b.textContent=b.dataset.t+(S.sortKey===th.dataset.key?(S.sortDir>0?' ▲':' ▼'):'')});
  $('#btnNext2').disabled=!S.picked.size;
}
function sortBy(key){if(S.sortKey===key)S.sortDir*=-1;else{S.sortKey=key;S.sortDir=key==='name'||key==='order'?1:-1}renderGames()}
let cacheTimer=null;
function scheduleCache(){clearTimeout(cacheTimer);cacheTimer=setTimeout(refreshCache,250)}
async function refreshCache(){
  const ids=S.found.map(g=>g.appid);if(!ids.length)return;
  try{
    const r=await api('/api/cache-status',{body:{appids:ids,model:S.P.model||S.defaults.model,per_type:S.P.per}});
    S.cache=r.status;S.speed=r.speed;
  }catch(e){return}
  renderGames();renderSummary();
}
async function loadCached(){
  try{
    const r=await api('/api/cached?model='+encodeURIComponent(S.P.model||S.defaults.model||''));
    S.cachedList=r.games;
  }catch(e){return}
  const box=$('#cachedList');box.replaceChildren();
  const have=new Set(S.found.map(g=>g.appid));
  const rest=S.cachedList.filter(g=>!have.has(g.appid));
  $('#cachedCount').textContent=rest.length?` (${rest.length})`:'';
  if(!rest.length)box.append(h('div',{class:'muted'},'Інших ігор у кеші немає.'));
  for(const g of rest)box.append(h('div',{class:'cachedItem'},h('span',null,g.name+' ',h('span',{class:'muted'},'· відгуків у Steam: '+fmt(gTotal(g)))),
    h('button',{class:'btn small',type:'button',onclick:()=>{S.found.push(Object.assign({},g,{src:'cache'}));S.picked.add(g.appid);save();refreshSteps();renderGames();loadCached();refreshCache()}},'Додати до списку')));
}
async function addGame(){
  const q=$('#addQ').value.trim();if(!q)return;
  const btn=$('#btnAdd');btn.disabled=true;$('#addMsg').textContent='Запитую Steam…';
  try{
    const r=await api('/api/addgame',{body:{query:q}});const g=Object.assign({},r.game,{src:'manual'});
    if(!S.found.some(x=>x.appid===g.appid))S.found.push(g);
    S.extra=S.extra.filter(x=>x.appid!==g.appid);S.extra.push(g);S.picked.add(g.appid);
    save();refreshSteps();renderGames();refreshCache();$('#addQ').value='';$('#addMsg').textContent=`Додано: ${g.name}`;
  }catch(e){$('#addMsg').textContent=e.message}
  btn.disabled=false;
}

/* ---------- крок 3 ---------- */
function renderSummary(){
  const box=$('#summary');if(!box)return;box.replaceChildren();
  const ids=S.found.filter(g=>S.picked.has(g.appid));
  const per=Math.round(parseFloat($('#aPer').value))||S.P.per,sort=$('#aSort').value,refresh=$('#aRefresh').checked;
  let download=0,analyze=0;
  for(const g of ids){
    const c=S.cache[g.appid]||{fetched:0,analyzed:0,stored:0,sort:null};
    const reuse=!refresh&&c.sort===sort&&c.stored>=per;
    if(reuse)analyze+=Math.max(0,c.fetched-c.analyzed);else{download++;analyze+=2*per}
  }
  const secs=analyze*(S.speed||0)+download*(2*Math.ceil(per/100)+1)*(parseFloat($('#aPause').value)||0);
  const time=S.speed?(secs<90?Math.round(secs)+' с':'≈ '+Math.round(secs/60)+' хв'):'залежить від комп’ютера';
  const stat=(v,l)=>h('div',{class:'stat'},h('b',null,v),h('span',null,l));
  box.append(stat(fmt(ids.length),'ігор у звіті'),stat(fmt(download),'завантажити зі Steam (решта в кеші)'),
    stat((download?'до ':'')+fmt(analyze),'відгуків розібрати моделлю'),stat(time,'орієнтовний час'));
  updateButtons();
}
function checkModel(){
  const m=($('#aModel').value||'').trim();const el=$('#modelHint');
  el.replaceChildren();
  if(!S.ollama.ok){el.append('Ollama не запущена: повний аналіз недоступний, але звіт з кешу можна створити.');return}
  const ok=S.ollama.models.includes(m)||S.ollama.models.includes(m+':latest');
  if(!ok)el.append(`Моделі «${m}» немає. Виконайте в терміналі: ollama pull ${m}`);
  else el.append('Модель встановлена.');
}
async function checkOllama(){
  const pill=$('#ollamaPill');pill.replaceChildren(h('span',{class:'dot'}),'Ollama: перевіряю…');
  try{S.ollama=await api('/api/ollama?url='+encodeURIComponent(S.P.ollama||''))}catch(e){S.ollama={ok:false,models:[]}}
  setOllama();
}
function setOllama(){
  const pill=$('#ollamaPill'),o=S.ollama;
  pill.replaceChildren(h('span',{class:'dot '+(o.ok?'ok':'bad')}),o.ok?`Ollama працює · моделей: ${o.models.length}`:'Ollama не знайдено');
  pill.title=o.ok?'Натисніть, щоб перевірити знову':'Встановіть Ollama з ollama.com і запустіть її. Натисніть, щоб перевірити знову.';
  const dl=$('#modelList');dl.replaceChildren(...o.models.map(m=>h('option',{value:m})));
  updateButtons();if(S.step===3)checkModel();
}

/* ---------- звіти ---------- */
async function loadReports(){try{S.reports=(await api('/api/reports')).reports}catch(e){}refreshSteps()}
function reportLabel(r){
  const d=new Date(r.time*1000);
  return `${(r.tags&&r.tags.length?r.tags.join(' + '):'Звіт')} · ${r.games} ігор · ${d.toLocaleString('uk-UA',{day:'numeric',month:'short',hour:'2-digit',minute:'2-digit'})}`;
}
function renderReports(){
  const sel=$('#rSel');sel.replaceChildren(...S.reports.map(r=>h('option',{value:r.name},reportLabel(r))));
  if(!S.curReport||!S.reports.some(r=>r.name===S.curReport))S.curReport=S.reports[0]&&S.reports[0].name;
  sel.value=S.curReport||'';showReport();
}
function showReport(){
  const name=$('#rSel').value;S.curReport=name;
  const r=S.reports.find(x=>x.name===name);if(!r)return;
  $('#rFrame').src='/report/'+encodeURIComponent(name);
  $('#rOpen').href='/report/'+encodeURIComponent(name);
  $('#rDl').href='/report/'+encodeURIComponent(name)+'?download=1';
  const c=$('#rCsv');c.hidden=!r.csv;c.href='/report/'+encodeURIComponent(name.replace(/\.html$/,'.csv'));
}

/* ---------- запуск ---------- */
function bind(){
  $$('.step-btn').forEach(b=>b.addEventListener('click',()=>go(+b.dataset.step)));
  $$('[data-go]').forEach(b=>b.addEventListener('click',()=>go(+b.dataset.go)));
  $('#tagSearch').addEventListener('input',renderTags);
  $('#btnFind').addEventListener('click',startFind);
  $('#btnRetryTags').addEventListener('click',()=>{S.P.key=$('#keyInput').value.trim();save();loadTags(true)});
  $('#gFilter').addEventListener('input',renderGames);
  $('#gAll').addEventListener('click',()=>{S.found.forEach(g=>S.picked.add(g.appid));save();refreshSteps();renderGames()});
  $('#gNone').addEventListener('click',()=>{S.picked.clear();save();refreshSteps();renderGames()});
  $$('#gHead th[data-key]').forEach(th=>$('button',th).addEventListener('click',()=>sortBy(th.dataset.key)));
  $('#btnAdd').addEventListener('click',addGame);
  $('#addQ').addEventListener('keydown',e=>{if(e.key==='Enter')addGame()});
  $('#btnNext2').addEventListener('click',()=>go(3));
  $('#btnRun').addEventListener('click',()=>startAnalyze('full'));
  $('#btnCache').addEventListener('click',()=>startAnalyze('cache'));
  $$('.preset').forEach(b=>b.addEventListener('click',()=>{$('#aPer').value=b.dataset.v;onParam()}));
  ['#aPer','#aSort','#aModel','#aRefresh','#aPause'].forEach(s=>$(s).addEventListener('input',onParam));
  $('#aOllama').addEventListener('change',()=>{readParams();checkOllama()});
  $('#ollamaPill').addEventListener('click',checkOllama);
  $('#rSel').addEventListener('change',showReport);
}
function onParam(){readParams();checkModel();renderSummary();scheduleCache()}
async function init(){
  bind();syncParams();renderSel();
  for(const g of S.extra)if(!S.found.some(x=>x.appid===g.appid))S.found.push(g);
  let st=null;
  try{st=await api('/api/state')}catch(e){toast(e.message)}
  if(st){
    S.defaults=st.defaults;S.ollama=st.ollama;S.reports=st.reports;
    if(st.last_search&&st.last_search.games){
      const have=new Set(S.found.map(g=>g.appid));
      S.found=[...st.last_search.games.filter(g=>!have.has(g.appid)).map(g=>Object.assign({},g,{src:'search'})),...S.found];
      if(!store.get('ra.picked',null))S.found.forEach(g=>S.picked.add(g.appid));
    }
    S.picked=new Set([...S.picked].filter(id=>S.found.some(g=>g.appid===id)));
    syncParams();setOllama();
    if(st.job&&st.job.state==='running'){S.job=st.job;renderJob(st.job);watchJob()}
  }
  await loadTags(false);
  refreshSteps();
  go(S.found.length?2:1);
}
init();
"""

PAGE_HTML = r"""<!doctype html>
<html lang="uk"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Аналізатор відгуків Steam</title>
<style>/*THEME*/</style></head><body>
<header class="top">
  <div class="brand"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4 19V9M10 19V4M16 19v-7M22 19H2"/></svg>Аналізатор відгуків Steam</div>
  <button id="ollamaPill" class="pill" type="button"><span class="dot"></span>Ollama: перевіряю…</button>
</header>
<nav class="steps" aria-label="Кроки">
  <button class="step-btn" data-step="1" type="button"><span class="n">1</span>Теги</button>
  <button class="step-btn" data-step="2" type="button"><span class="n">2</span>Ігри</button>
  <button class="step-btn" data-step="3" type="button"><span class="n">3</span>Аналіз</button>
  <button class="step-btn" data-step="4" type="button"><span class="n">4</span>Звіт</button>
</nav>
<main>
<section id="s1" class="view">
  <div class="card">
    <h2>Оберіть теги жанру</h2>
    <p class="hint">Буде знайдено ігри, що мають <b>усі</b> обрані теги. Шукати можна англійською або українською.</p>
    <div id="tagError" class="alert err" hidden>
      <div id="tagErrorText"></div>
      <div class="row"><input id="keyInput" placeholder="Ключ Steam Web API (необов’язково)" style="max-width:340px"><button id="btnRetryTags" class="btn" type="button">Спробувати знову</button></div>
      <div class="help">Ключ безкоштовний: steamcommunity.com/dev/apikey. Також у полі пошуку нижче можна ввести числовий ID тегу.</div>
    </div>
    <input id="tagSearch" type="search" placeholder="Пошук тегу: Horror, Жахи, Roguelike, Co-op…" autocomplete="off">
    <h3 id="tagHeading" style="margin-top:14px">Популярні теги</h3>
    <div id="tagList" class="chips" role="group" aria-label="Теги"></div>
    <div class="selrow"><span class="label">Обрано:</span><div id="tagSel" class="chips"></div></div>
  </div>
  <div class="card">
    <h2>Параметри пошуку ігор</h2>
    <div class="grid" style="margin-top:12px">
      <label>Скільки ігор знайти<input id="pWant" type="number" min="1" max="100"></label>
      <label>Мінімум відгуків у гри<input id="pMin" type="number" min="0" step="50"></label>
      <label>Порядок у пошуку<select id="pOrder"><option value="topsellers">Топ продажів</option><option value="reviews">Найбільше відгуків</option><option value="newest">Найновіші</option></select></label>
      <label>Збіг тегів<select id="pStrict"><option value="strict">Теги серед основних тегів гри (точніше)</option><option value="loose">Будь-які теги (більше ігор)</option></select></label>
    </div>
    <div class="actions"><button id="btnFind" class="btn primary" type="button" disabled>Знайти ігри</button></div>
    <div id="job1" class="job" hidden></div>
  </div>
</section>

<section id="s2" class="view" hidden>
  <div class="card">
    <div class="row between"><h2>Знайдені ігри</h2><div id="pickCount" class="muted"></div></div>
    <p class="hint">Приберіть галочки з ігор, які не підходять за жанром. Звіт буде лише за вибраними.</p>
    <div class="toolbar"><input id="gFilter" type="search" placeholder="Фільтр за назвою"><button id="gAll" class="btn" type="button">Вибрати всі</button><button id="gNone" class="btn" type="button">Зняти всі</button></div>
    <div class="wrap"><table>
      <thead><tr id="gHead"><th></th><th data-key="name"><button type="button" data-t="Гра">Гра</button></th><th data-key="total" style="text-align:right"><button type="button" data-t="Відгуків">Відгуків</button></th><th data-key="pct" style="text-align:right"><button type="button" data-t="Позитивних">Позитивних</button></th><th data-key="cache"><button type="button" data-t="У кеші">У кеші</button></th></tr></thead>
      <tbody id="gBody"></tbody></table></div>
    <p id="gEmpty" class="muted" hidden>Список порожній. Поверніться до кроку 1 і знайдіть ігри за тегами або додайте гру вручну нижче.</p>
  </div>
  <div class="card">
    <h3>Додати гру вручну</h3>
    <div class="row"><input id="addQ" placeholder="ID гри або посилання на її сторінку в магазині" style="flex:1;min-width:220px;width:auto"><button id="btnAdd" class="btn" type="button">Додати</button></div>
    <div id="addMsg" class="help" style="margin-top:6px"></div>
    <details><summary>Раніше завантажені ігри (кеш)<span id="cachedCount"></span></summary><div id="cachedList"></div></details>
  </div>
  <div class="actions"><button class="btn" type="button" data-go="1">← До тегів</button><span class="grow"></span><button id="btnNext2" class="btn primary" type="button">Далі: параметри аналізу →</button></div>
</section>

<section id="s3" class="view" hidden>
  <div class="card">
    <h2>Параметри аналізу</h2>
    <div class="grid" style="margin-top:12px">
      <label>Відгуків кожного типу на гру
        <input id="aPer" type="number" min="5" max="1000" step="5">
        <span class="help">стільки позитивних і стільки ж негативних</span>
        <span class="presets"><button class="btn small preset" data-v="20" type="button">20 · проба</button><button class="btn small preset" data-v="100" type="button">100</button><button class="btn small preset" data-v="250" type="button">250</button><button class="btn small preset" data-v="500" type="button">500</button></span></label>
      <label>Які відгуки брати<select id="aSort"><option value="recent">Найновіші</option><option value="helpful">Найкорисніші</option></select></label>
      <label>Модель Ollama<input id="aModel" list="modelList" autocomplete="off"><datalist id="modelList"></datalist><span id="modelHint" class="help"></span></label>
      <label>Мова відгуків<input value="English" disabled><span class="help">модель найкраще працює з англійською</span></label>
    </div>
    <label class="check" style="margin-top:14px"><input type="checkbox" id="aRefresh">Завантажити відгуки заново (ігнорувати збережені)</label>
    <details><summary>Додатково</summary>
      <div class="grid">
        <label>Пауза між запитами до Steam, с<input id="aPause" type="number" min="0" max="30" step="0.5"></label>
        <label>Адреса Ollama<input id="aOllama"></label>
      </div></details>
  </div>
  <div class="card"><h3>Що буде зроблено</h3><div id="summary" class="summary"></div>
    <p class="help" style="margin-top:10px">Уже завантажені й розібрані відгуки беруться з кешу, їх повторно не читає ні Steam, ні модель.</p></div>
  <div class="actions"><button class="btn" type="button" data-go="2">← До списку ігор</button><span class="grow"></span>
    <button id="btnCache" class="btn" type="button" title="Без завантаження й без моделі: лише з того, що вже розібрано">Звіт лише з кешу</button>
    <button id="btnRun" class="btn primary" type="button">Запустити аналіз</button></div>
  <div id="job3" class="job" hidden></div>
</section>

<section id="s4" class="view" hidden>
  <div class="card">
    <div class="row between"><h2>Звіт</h2>
      <div class="row"><select id="rSel" style="max-width:340px" aria-label="Звіт"></select>
        <a id="rOpen" class="btn" target="_blank" rel="noopener">Відкрити окремо</a><a id="rDl" class="btn">Завантажити</a><a id="rCsv" class="btn" title="Файл для ручної перевірки якості: впишіть «так» або «ні»">CSV для перевірки</a></div></div>
    <div style="height:12px"></div>
    <iframe id="rFrame" title="Звіт"></iframe>
  </div>
</section>
</main>
<div id="toast" role="status"></div>
<script>/*JS*/</script>
</body></html>
"""

PAGE = PAGE_HTML.replace("/*THEME*/", engine.THEME_CSS + PAGE_CSS).replace("/*JS*/", PAGE_JS)


def main():
    global PORT
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    engine.connect().close()          # створює або оновлює базу з кешем
    server = None
    for port in range(args.port, args.port + 20):
        try:
            server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
            PORT = port
            break
        except OSError:
            continue
    if not server:
        sys.exit("Не вдалося відкрити жодного порту. Закрийте інші копії програми.")
    url = f"http://127.0.0.1:{PORT}/"
    print(f"Застосунок працює: {url}")
    print("Не закривайте це вікно, поки користуєтесь програмою. Зупинити: Ctrl+C.")
    if not args.no_browser:
        threading.Timer(0.8, webbrowser.open, [url]).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nЗупиняю…")
        if JOB and JOB.state == "running":
            JOB.cancel_event.set()
            time.sleep(1)
        server.shutdown()


if __name__ == "__main__":
    main()
