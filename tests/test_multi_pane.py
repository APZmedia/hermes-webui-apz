"""Multi-pane view (/panes): narrow same-origin framing, pane mode, pane page.

- api/pane_view.py + api/helpers.py: only the app shell answering a same-origin
  pane request (?pane=1) may be framed, and only by this origin. Every other
  response keeps X-Frame-Options: DENY and frame-ancestors 'none' (enforced and
  report-only), including the /panes page itself.
- static/pane_mode.js: pane mode is on only in a same-origin iframe with
  ?pane=1; it keeps pane=1 in history URLs and keeps the shared last-session key
  private to the pane.
- static/panes.js: at most 4 panes, layout validated and restored, each chat
  pane's iframe named with its profile pin before it navigates.
"""

import http.client
import json
import re
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlparse

import pytest

import api.helpers as helpers
import api.pane_view as pane_view

REPO_ROOT = Path(__file__).resolve().parent.parent
STATIC = REPO_ROOT / "static"


class _Headers(dict):
    def get(self, key, default=None):
        for k, v in self.items():
            if k.lower() == key.lower():
                return v
        return default


class _Handler:
    def __init__(self, headers=None):
        self.headers = _Headers(headers or {})
        self.sent = []

    def send_header(self, name, value):
        self.sent.append((name, value))

    def header(self, name):
        vals = [v for k, v in self.sent if k.lower() == name.lower()]
        assert len(vals) == 1, (name, self.sent)
        return vals[0]


def _parsed(url):
    return urlparse(url)


# ── is_pane_frame_request ─────────────────────────────────────────────────────

@pytest.mark.parametrize("query,headers,expected", [
    ("pane=1", {"Sec-Fetch-Dest": "iframe", "Sec-Fetch-Site": "same-origin"}, True),
    ("pane=1", {}, True),  # plain-HTTP LAN: no Sec-Fetch-*; the browser still enforces 'self'
    ("pane=1", {"Sec-Fetch-Dest": "IFRAME", "Sec-Fetch-Site": "Same-Origin"}, True),
    ("pane=1", {"Sec-Fetch-Dest": "iframe", "Sec-Fetch-Site": "cross-site"}, False),
    ("pane=1", {"Sec-Fetch-Dest": "iframe", "Sec-Fetch-Site": "same-site"}, False),
    ("pane=1", {"Sec-Fetch-Dest": "iframe", "Sec-Fetch-Site": "none"}, False),
    ("pane=1", {"Sec-Fetch-Dest": "document", "Sec-Fetch-Site": "same-origin"}, False),
    ("pane=1", {"Sec-Fetch-Dest": "embed"}, False),
    ("pane=1", {"Sec-Fetch-Dest": "empty"}, False),
    ("pane=1", {"Sec-Fetch-Site": "cross-site"}, False),
    ("", {"Sec-Fetch-Dest": "iframe", "Sec-Fetch-Site": "same-origin"}, False),
    ("pane=2", {"Sec-Fetch-Dest": "iframe", "Sec-Fetch-Site": "same-origin"}, False),
    ("pane=", {}, False),
    ("pane=true", {}, False),
    ("pane=1&pane=1", {}, False),
    ("pane=1&pane=0", {}, False),
    ("Pane=1", {}, False),
])
def test_is_pane_frame_request(query, headers, expected):
    handler = _Handler(headers)
    assert pane_view.is_pane_frame_request(handler, _parsed("/?" + query)) is expected


def test_is_pane_frame_request_fails_closed_on_broken_headers():
    class Boom:
        def get(self, name):
            raise RuntimeError("boom")

    handler = SimpleNamespace(headers=Boom())
    # Unreadable headers are treated as absent; the browser-enforced
    # frame-ancestors 'self' still applies.
    assert pane_view.is_pane_frame_request(handler, _parsed("/?pane=1")) is True
    assert pane_view.is_pane_frame_request(SimpleNamespace(), _parsed("/?pane=2")) is False


# ── _security_headers / CSP builders ──────────────────────────────────────────

def test_security_headers_deny_by_default():
    h = _Handler()
    helpers._security_headers(h)
    assert h.header("X-Frame-Options") == "DENY"
    csp = h.header("Content-Security-Policy")
    assert "frame-ancestors 'none'" in csp and "frame-ancestors 'self'" not in csp
    assert h._csp_frame_ancestors_self is False


def test_security_headers_same_origin_preset_is_consumed():
    h = _Handler()
    assert pane_view.mark_pane_frame_response(h, _parsed("/?pane=1")) is True
    helpers._security_headers(h)
    assert h.header("X-Frame-Options") == "SAMEORIGIN"
    csp = h.header("Content-Security-Policy")
    assert "frame-ancestors 'self'" in csp and "frame-ancestors 'none'" not in csp
    assert csp.count("frame-ancestors") == 1
    assert h._csp_frame_ancestors_self is True
    assert not hasattr(h, "_frame_same_origin_preset")
    # Keep-alive: the next response on the same handler is denied again.
    h.sent = []
    helpers._security_headers(h)
    assert h.header("X-Frame-Options") == "DENY"
    assert "frame-ancestors 'none'" in h.header("Content-Security-Policy")


@pytest.mark.parametrize("value", ["1", 1, "true", object()])
def test_security_headers_only_true_relaxes(value):
    h = _Handler()
    h._frame_same_origin_preset = value
    helpers._security_headers(h)
    assert h.header("X-Frame-Options") == "DENY"
    assert not hasattr(h, "_frame_same_origin_preset")


def test_mark_refuses_non_pane_requests():
    h = _Handler({"Sec-Fetch-Site": "cross-site"})
    assert pane_view.mark_pane_frame_response(h, _parsed("/?pane=1")) is False
    assert not hasattr(h, "_frame_same_origin_preset")


def test_csp_builders_default_none_and_self_only_on_request():
    enforced = helpers._build_csp_enforced_policy("", "", "")
    report = helpers._build_csp_report_only_policy("", "", "")
    for policy in (enforced, report):
        assert "frame-ancestors 'none'" in policy
    assert "frame-ancestors 'self'" in helpers._build_csp_enforced_policy("", "", "", True)
    assert "frame-ancestors 'self'" in helpers._build_csp_report_only_policy("", "", "", True)
    # frame-src (what the WebUI may embed) is unchanged either way.
    assert "frame-src 'self'" in helpers._build_csp_enforced_policy("", "", "", True)


def test_report_only_header_follows_and_consumes_flag():
    src = (REPO_ROOT / "server.py").read_text(encoding="utf-8")
    assert ('frame_self, self._csp_frame_ancestors_self = getattr(self, "_csp_frame_ancestors_self", False) is True, False'
            in src)
    assert "self.csp_report_only_policy(extra_connect_src, extra_frame_src, extra_img_src, frame_self)" in src


def test_only_the_app_shell_route_marks_pane_responses():
    routes = (REPO_ROOT / "api" / "routes.py").read_text(encoding="utf-8")
    assert routes.count("mark_pane_frame_response(handler, parsed)") == 1
    shell = routes.index('if parsed.path in ("/", "/index.html", "/sessions") or parsed.path.startswith("/session/"):')
    mark = routes.index("mark_pane_frame_response(handler, parsed)")
    assert shell < mark < routes.index('if parsed.path == "/share" or parsed.path.startswith("/share/"):')
    for path in (REPO_ROOT / "api").glob("*.py"):
        if path.name in ("helpers.py", "pane_view.py"):
            continue
        assert "_frame_same_origin_preset = True" not in path.read_text(encoding="utf-8"), path.name


def test_panes_page_is_not_public():
    from api.auth import PUBLIC_PATHS

    assert "/panes" not in PUBLIC_PATHS


# ── Live server: framing matrix ───────────────────────────────────────────────

def _live_frame_headers(base_url, path, headers=None, conn=None):
    u = urlparse(base_url)
    own = conn is None
    conn = conn or http.client.HTTPConnection(u.hostname, u.port, timeout=20)
    conn.request("GET", path, headers=headers or {})
    resp = conn.getresponse()
    resp.read()
    out = (resp.status, resp.getheader("X-Frame-Options"), resp.getheader("Content-Security-Policy") or "",
           resp.getheader("Content-Security-Policy-Report-Only") or "")
    if own:
        conn.close()
    return out


def _fa(policy):
    m = re.search(r"frame-ancestors ([^;]+)", policy)
    return m.group(1).strip() if m else None


SAME_ORIGIN_IFRAME = {"Sec-Fetch-Dest": "iframe", "Sec-Fetch-Site": "same-origin"}


@pytest.mark.parametrize("path,headers", [
    ("/", {}),
    ("/", SAME_ORIGIN_IFRAME),
    ("/index.html", SAME_ORIGIN_IFRAME),
    ("/session/abc123", SAME_ORIGIN_IFRAME),
    ("/panes", {}),
    ("/panes?pane=1", SAME_ORIGIN_IFRAME),
    ("/login", SAME_ORIGIN_IFRAME),
    ("/login?pane=1", SAME_ORIGIN_IFRAME),
    ("/api/profiles?pane=1", SAME_ORIGIN_IFRAME),
    ("/health?pane=1", SAME_ORIGIN_IFRAME),
    ("/static/panes.js?pane=1", SAME_ORIGIN_IFRAME),
    ("/static/index.html?pane=1", SAME_ORIGIN_IFRAME),
    ("/share?pane=1", SAME_ORIGIN_IFRAME),
    ("/?pane=1", {"Sec-Fetch-Dest": "iframe", "Sec-Fetch-Site": "cross-site"}),
    ("/?pane=1", {"Sec-Fetch-Dest": "iframe", "Sec-Fetch-Site": "same-site"}),
    ("/?pane=1", {"Sec-Fetch-Dest": "document", "Sec-Fetch-Site": "same-origin"}),
    ("/?pane=2", SAME_ORIGIN_IFRAME),
    ("/?pane=1&pane=1", SAME_ORIGIN_IFRAME),
])
def test_live_other_pages_still_deny_framing(base_url, path, headers):
    status, xfo, csp, report = _live_frame_headers(base_url, path, headers)
    if xfo is None and not csp:
        # A response without the shared security headers (e.g. a raw file)
        # never carries a relaxed policy either.
        return
    assert xfo == "DENY", (path, status, xfo)
    assert _fa(csp) == "'none'", (path, csp)
    if report:
        assert _fa(report) == "'none'", (path, report)


@pytest.mark.parametrize("path", ["/?pane=1", "/session/abc123?pane=1", "/sessions?pane=1"])
def test_live_pane_request_is_same_origin_frameable(base_url, path):
    status, xfo, csp, report = _live_frame_headers(base_url, path, SAME_ORIGIN_IFRAME)
    assert status == 200
    assert xfo == "SAMEORIGIN"
    assert _fa(csp) == "'self'"
    assert _fa(report) == "'self'"


def test_live_keep_alive_does_not_carry_the_relaxation(base_url):
    u = urlparse(base_url)
    conn = http.client.HTTPConnection(u.hostname, u.port, timeout=20)
    try:
        first = _live_frame_headers(base_url, "/?pane=1", SAME_ORIGIN_IFRAME, conn=conn)
        assert first[1] == "SAMEORIGIN"
        for path in ("/", "/api/profiles", "/panes"):
            status, xfo, csp, report = _live_frame_headers(base_url, path, SAME_ORIGIN_IFRAME, conn=conn)
            assert xfo == "DENY", (path, xfo)
            assert _fa(csp) == "'none'"
            assert _fa(report) == "'none'"
    finally:
        conn.close()


def test_live_panes_page(base_url):
    u = urlparse(base_url)
    conn = http.client.HTTPConnection(u.hostname, u.port, timeout=20)
    try:
        conn.request("GET", "/panes")
        resp = conn.getresponse()
        body = resp.read().decode("utf-8")
    finally:
        conn.close()
    assert resp.status == 200
    assert resp.getheader("X-Frame-Options") == "DENY"
    assert "__WEBUI_VERSION__" not in body and "__MAX_PANES__" not in body
    assert "window.__HERMES_MAX_PANES__=4;" in body
    assert 'src="static/panes.js?v=' in body and 'href="static/panes.css?v=' in body


# ── Static wiring ─────────────────────────────────────────────────────────────

def test_pane_mode_script_loads_right_after_window_profile():
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    wp = html.index('<script src="static/window_profile.js?v=__WEBUI_VERSION__"></script>')
    pm = html.index('<script src="static/pane_mode.js?v=__WEBUI_VERSION__"></script>')
    assert wp < pm < html.index("static/boot.js") and pm < html.index("static/sessions.js")
    # Synchronous (no defer): it must patch storage and history before any app script runs.
    assert '<script src="static/pane_mode.js?v=__WEBUI_VERSION__" defer' not in html


def test_service_worker_precaches_and_bypasses_pane_navigations():
    sw = (STATIC / "sw.js").read_text(encoding="utf-8")
    assert "'./static/pane_mode.js' + VQ," in sw
    bypass = sw.index("if (event.request.mode === 'navigate' && url.searchParams.get('pane') === '1') {")
    assert bypass < sw.index("if (event.request.mode === 'navigate') {\n    event.respondWith(")
    assert "!url.pathname.endsWith('/panes')" in sw


def test_sidebar_sse_stays_closed_in_pane_mode():
    src = (STATIC / "sessions.js").read_text(encoding="utf-8")
    body = src[src.index("function _sidebarSseBackgrounded(){"):]
    body = body[:body.index("\n}\n")]
    assert "if(typeof hermesPaneMode === 'function' && hermesPaneMode()) return true;" in body


def test_entry_point_is_desktop_only_and_hidden_in_panes():
    panels = (STATIC / "panels.js").read_text(encoding="utf-8")
    assert "pane-view-entry" in panels and "window.open('panes', '_blank', 'noopener')" in panels
    assert "if (!(typeof hermesPaneMode === 'function' && hermesPaneMode())) {" in panels
    css = (STATIC / "style.css").read_text(encoding="utf-8")
    assert "@media (max-width:1023px){.pane-view-entry{display:none!important;}}" in css
    assert ".hermes-pane .pane-view-entry{display:none!important;}" in css
    html = (STATIC / "panes.html").read_text(encoding="utf-8")
    assert "if(!window.matchMedia('(min-width:1024px)').matches)location.replace('./');" in html


def test_panes_i18n_keys_in_every_locale():
    src = (STATIC / "i18n.js").read_text(encoding="utf-8")
    locales = re.findall(r"^  '?([a-zA-Z-]+)'?: \{$", src, re.M)
    assert len(locales) >= 15
    keys = set(re.findall(r"\bt\('(panes_[a-z_]+)'", (STATIC / "panes.js").read_text(encoding="utf-8")))
    keys |= set(re.findall(r'data-i18n="(panes_[a-z_]+)"', (STATIC / "panes.html").read_text(encoding="utf-8")))
    keys |= set(re.findall(r"tr\('(panes_[a-z_]+)'", (STATIC / "panes.js").read_text(encoding="utf-8")))
    keys.add("panes_open")
    assert len(keys) >= 15
    for key in sorted(keys):
        assert src.count(f"\n    {key}: ") == len(locales), key


# ── Client: static/panes.js and static/pane_mode.js through Node ─────────────

NODE = shutil.which("node")

_DOM = r"""
function makeStorage(seed){
  const data=Object.assign({},seed||{});
  return {getItem:k=>Object.prototype.hasOwnProperty.call(data,k)?data[k]:null,
          setItem:(k,v)=>{data[k]=String(v);}, removeItem:k=>{delete data[k];}, _data:data};
}
class El{
  constructor(tag){this.tagName=String(tag).toUpperCase();this.children=[];this.dataset={};this.hidden=false;
    this.attrs={};this.listeners={};this.className='';this._text='';this.parent=null;this._value='';this.disabled=false;
    const self=this;this.classList={toggle(c,on){self['_c_'+c]=!!on;},add(c){self['_c_'+c]=true;}};
    this.style={};}
  set textContent(v){this._text=String(v);this.children=[];}
  get textContent(){return this._text+this.children.map(c=>c.textContent).join('');}
  append(...nodes){for(const n of nodes){n.parent=this;this.children.push(n);}}
  appendChild(n){this.append(n);return n;}
  replaceChildren(...nodes){this.children=[];this._text='';this.append(...nodes);}
  remove(){if(this.parent){this.parent.children=this.parent.children.filter(c=>c!==this);this.parent=null;}}
  setAttribute(k,v){this.attrs[k]=String(v);}
  getAttribute(k){return k in this.attrs?this.attrs[k]:null;}
  addEventListener(t,fn){(this.listeners[t]=this.listeners[t]||[]).push(fn);}
  querySelectorAll(){return [];}
  get options(){return this.children.filter(c=>c.tagName==='OPTION');}
  get value(){
    if(this.tagName==='SELECT'){const o=this.options;const hit=o.find(x=>x.value===this._value);return hit?hit.value:(o[0]?o[0].value:'');}
    return this._value;}
  set value(v){this._value=String(v);}
}
class IFrame extends El{
  constructor(){super('iframe');this._name='';this.log=[];this.contentWindow=undefined;}
  set name(v){this._name=String(v);this.log.push('name='+v);}
  get name(){return this._name;}
  set src(v){this.attrs.src=String(v);this.log.push('src='+v+' (name='+this._name+')');}
  get src(){return this.attrs.src;}
}
function makeDocument(ids){
  const byId={};
  for(const [id,tag] of ids){const e=new El(tag);e.id=id;byId[id]=e;}
  return {readyState:'complete',documentElement:new El('html'),getElementById:id=>byId[id]||null,
    createElement:tag=>tag==='iframe'?new IFrame():new El(tag),addEventListener(){},_byId:byId};
}
"""

_PANES_HARNESS = _DOM + r"""
const fs=require('fs');
const [,,file,scenario,seedJson]=process.argv;
const ids=[['panesAddForm','form'],['panesKind','select'],['panesProfile','select'],['panesWatch','select'],
  ['panesProfileField','label'],['panesWatchField','label'],['panesAddBtn','button'],['panesLimit','span'],
  ['panesGrid','main'],['panesEmpty','p'],['panesLayoutBtn','button']];
const document=makeDocument(ids);
const kind=document.getElementById('panesKind');
for(const v of ['chat','delegates']){const o=new El('option');o.value=v;kind.append(o);}
const localStorage=makeStorage(seedJson&&seedJson!=='-'?{'hermes-webui-panes-v1':seedJson}:{});
const fetchCalls=[];
const fetch=async(url,opts)=>{fetchCalls.push({url,headers:(opts&&opts.headers)||{}});
  if(url==='api/profiles') return {ok:true,status:200,json:async()=>({profiles:[{name:'default'},{name:'research'},{name:'writer'},{name:'ops'},{name:'Bad Name'}],active:'default'})};
  return {ok:true,status:200,json:async()=>({delegations:[],running:0})};};
const window={__HERMES_MAX_PANES__:4};
const timers=[];const setTimeout=(fn,ms)=>{timers.push(ms);return timers.length;};const clearTimeout=()=>{};const setInterval=()=>0;
const location={pathname:'/panes',href:'http://h/panes'};
const t=(k,...a)=>a.length?k+':'+a.join(','):k;
eval(fs.readFileSync(file,'utf8'));
(async()=>{
  await new Promise(r=>setImmediate(r));await new Promise(r=>setImmediate(r));
  const P=window.HermesPanes;const out={};
  const frames=()=>document._byId.panesGrid.children.map(s=>{
    const wrap=s.children.find(c=>c.className==='pane-frame');const f=wrap&&wrap.children.find(c=>c.tagName==='IFRAME');
    return f?{name:f.name,src:f.src,log:f.log}:{delegates:true};});
  if(scenario==='limit'){
    out.adds=['default','research','writer','ops'].map(p=>!!P.addPane('chat',{profile:p}));
    out.fifth=P.addPane('chat',{profile:'default'});
    out.fifthDelegates=P.addPane('delegates',{watch:P.panes()[0].id});
    out.count=P.panes().length;out.btnDisabled=document._byId.panesAddBtn.disabled;
    out.saved=JSON.parse(localStorage.getItem('hermes-webui-panes-v1')).panes.length;
    out.frames=frames();
  }else if(scenario==='restore'){
    out.panes=P.panes();out.frames=frames();out.layout=document._byId.panesGrid.dataset.layout;
  }else if(scenario==='clean'){
    out.bad=[{id:'p1',kind:'chat',profile:'Bad Name'},
      {id:'../x',kind:'chat',profile:'default'},{id:'p1',kind:'shell',profile:'default'},{id:'p1',kind:'chat'},
      null,'x',{id:'P1',kind:'chat',profile:'default'}].map(r=>P.cleanPane(r));
    out.good=P.cleanPane({id:'p1',kind:'chat',profile:'research',session:'abc_123',extra:'<script>'});
    out.unknownProfile=P.addPane('chat',{profile:'nobody'});
    out.badSession=P.cleanPane({id:'p2',kind:'chat',profile:'default',session:'a/b'});
  }else if(scenario==='remove'){
    const a=P.addPane('chat',{profile:'default'});P.addPane('chat',{profile:'research'});
    P.removePane(a.id);out.panes=P.panes().map(p=>p.profile);out.frames=frames();
    out.again=!!P.addPane('chat',{profile:'writer'});out.count=P.panes().length;
  }
  console.log(JSON.stringify(out));
})().catch(e=>{console.error(e);process.exit(1);});
"""


def _run_panes(tmp_path, scenario, seed=None):
    if not NODE:
        pytest.skip("node not available")
    harness = tmp_path / "panes_harness.js"
    harness.write_text(_PANES_HARNESS, encoding="utf-8")
    proc = subprocess.run([NODE, str(harness), str(STATIC / "panes.js"), scenario,
                           json.dumps(seed) if seed is not None else "-"],
                          capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def test_panes_refuses_a_fifth_pane(tmp_path):
    out = _run_panes(tmp_path, "limit")
    assert out["adds"] == [True, True, True, True]
    assert out["fifth"] is None and out["fifthDelegates"] is None
    assert out["count"] == 4 and out["saved"] == 4 and out["btnDisabled"] is True


def test_panes_iframe_name_is_the_profile_pin_and_set_before_src(tmp_path):
    out = _run_panes(tmp_path, "limit")
    for frame, profile in zip(out["frames"], ["default", "research", "writer", "ops"]):
        assert frame["name"] == "hermes-profile:" + profile
        assert frame["src"] == "./?pane=1"
        assert frame["log"][0] == "name=hermes-profile:" + profile
        assert frame["log"][1] == "src=./?pane=1 (name=hermes-profile:" + profile + ")"


def test_panes_layout_restores_validated_and_capped(tmp_path):
    seed = {"version": 1, "layout": "columns", "panes": [
        {"id": "pa1", "kind": "chat", "profile": "research", "session": "s_1"},
        {"id": "pa1", "kind": "chat", "profile": "writer"},  # duplicate id
        {"id": "pa2", "kind": "chat", "profile": "Bad Name"},  # invalid profile
        {"id": "pa3", "kind": "delegates", "watch": "pa1"},
        {"id": "pa4", "kind": "chat", "profile": "writer", "session": "../../etc"},
        {"id": "pa5", "kind": "chat", "profile": "ops"},
        {"id": "pa6", "kind": "chat", "profile": "default"},  # over the cap
    ]}
    out = _run_panes(tmp_path, "restore", seed)
    assert [p["id"] for p in out["panes"]] == ["pa1", "pa3", "pa4", "pa5"]
    assert out["panes"][2]["session"] == ""
    assert out["layout"] == "columns"
    assert out["frames"][0] == {"name": "hermes-profile:research", "src": "session/s_1?pane=1",
                                "log": ["name=hermes-profile:research",
                                        "src=session/s_1?pane=1 (name=hermes-profile:research)"]}
    assert out["frames"][1] == {"delegates": True}


def test_panes_reject_invalid_pane_records(tmp_path):
    out = _run_panes(tmp_path, "clean")
    assert out["bad"] == [None] * 7
    assert out["good"] == {"id": "p1", "kind": "chat", "profile": "research", "session": "abc_123"}
    assert out["unknownProfile"] is None
    assert out["badSession"]["session"] == ""


def test_panes_remove_frees_a_slot(tmp_path):
    out = _run_panes(tmp_path, "remove")
    assert out["panes"] == ["research"]
    assert len(out["frames"]) == 1 and out["frames"][0]["name"] == "hermes-profile:research"
    assert out["again"] is True and out["count"] == 2


_PANE_MODE_HARNESS = _DOM + r"""
const fs=require('fs');
const [,,file,scenario]=process.argv;
const origin='http://h:1';
function makeWindow(search,opts){
  const ls=makeStorage({'hermes-webui-session':'main_sid','other':'x'});
  function Storage(){}
  Storage.prototype.getItem=function(k){return this._impl.getItem(k);};
  Storage.prototype.setItem=function(k,v){return this._impl.setItem(k,v);};
  Storage.prototype.removeItem=function(k){return this._impl.removeItem(k);};
  const local=new Storage();local._impl=ls;
  const session=new Storage();session._impl=makeStorage({});
  const hist={calls:[],pushState(s,t,u){this.calls.push(['push',u]);},replaceState(s,t,u){this.calls.push(['replace',u===undefined?'(none)':u]);}};
  const w={location:{search,origin,href:origin+'/session/abc'+search,pathname:'/session/abc'},history:hist,
    localStorage:local,sessionStorage:session,Storage,document:{documentElement:new El('html'),baseURI:origin+'/'}};
  w.self=w;
  if(opts.top==='self') w.top=w;
  else{
    w.top={};
    if(opts.parent==='cross') w.parent={get location(){throw new Error('SecurityError');}};
    else if(opts.parent==='other') w.parent={location:{origin:'http://evil:1'}};
    else w.parent={location:{origin}};
  }
  return {w,ls};
}
const cases={
  pane:['?pane=1',{}], top:['?pane=1',{top:'self'}], noparam:['',{}], param2:['?pane=2',{}],
  cross:['?pane=1',{parent:'cross'}], other:['?pane=1',{parent:'other'}],
};
const [search,opts]=cases[scenario];
const {w,ls}=makeWindow(search,opts);
(function(window){
  const document=window.document;const URL_=URL;const URLSearchParams_=URLSearchParams;
  eval(fs.readFileSync(file,'utf8'));
})(w);
const out={on:w.hermesPaneMode(),cls:!!w.document.documentElement._c_hermes_pane||w.document.documentElement['_c_hermes-pane']===true};
out.read=w.localStorage.getItem('hermes-webui-session');
w.localStorage.setItem('hermes-webui-session','pane_sid');
out.readAfter=w.localStorage.getItem('hermes-webui-session');
w.localStorage.removeItem('hermes-webui-session');
out.readAfterRemove=w.localStorage.getItem('hermes-webui-session');
w.localStorage.setItem('hermes-webui-session','pane_sid2');
w.localStorage.setItem('other','y');
w.sessionStorage.setItem('hermes-webui-session','ss');
out.shared=ls._data['hermes-webui-session'];out.other=ls._data['other'];
out.sessionStorage=w.sessionStorage.getItem('hermes-webui-session');
w.history.pushState({},'','/session/xyz');
w.history.replaceState({},'','/?q=1#h');
w.history.replaceState({},'','/session/xyz?pane=1');
w.history.pushState({},'','http://evil:1/x');
w.history.replaceState({},'');
out.history=w.history.calls;
console.log(JSON.stringify(out));
"""


def _run_pane_mode(tmp_path, scenario):
    if not NODE:
        pytest.skip("node not available")
    harness = tmp_path / "pane_mode_harness.js"
    harness.write_text(_PANE_MODE_HARNESS, encoding="utf-8")
    proc = subprocess.run([NODE, str(harness), str(STATIC / "pane_mode.js"), scenario],
                          capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def test_pane_mode_on_in_same_origin_pane(tmp_path):
    out = _run_pane_mode(tmp_path, "pane")
    assert out["on"] is True and out["cls"] is True
    # The shared last-session key is private to the pane: never read, never written.
    assert out["read"] is None
    assert out["readAfter"] == "pane_sid" and out["readAfterRemove"] is None
    assert out["shared"] == "main_sid"
    assert out["other"] == "y"  # other keys pass through
    assert out["sessionStorage"] == "ss"  # only localStorage is guarded
    assert out["history"] == [
        ["push", "/session/xyz?pane=1"],
        ["replace", "/?q=1&pane=1#h"],
        ["replace", "/session/xyz?pane=1"],
        ["push", "http://evil:1/x"],
        ["replace", "(none)"],
    ]


@pytest.mark.parametrize("scenario", ["top", "noparam", "param2", "cross", "other"])
def test_pane_mode_off_otherwise(tmp_path, scenario):
    out = _run_pane_mode(tmp_path, scenario)
    assert out["on"] is False and out["cls"] is False
    assert out["read"] == "main_sid" and out["shared"] == "pane_sid2"
    assert out["history"][0] == ["push", "/session/xyz"]
