// Multi-pane view (/panes, api/pane_view.py): up to MAX_PANES copies of the app
// side by side, desktop only.
//
// A chat pane is the full app in a same-origin <iframe>:
//   - its name is 'hermes-profile:<profile>', the per-window profile pin of
//     static/window_profile.js, so every request the pane makes carries its own
//     profile and panes never re-scope each other;
//   - its URL has ?pane=1 (static/pane_mode.js), the only page the server lets
//     this origin frame.
// A delegates pane is a read-only view of the delegates of the chat open in
// another pane (GET /api/session/delegates, polled; no SSE connection).
//
// The layout (pane kind, profile, open session) is kept in localStorage and
// restored on reload. This page reads each pane's current session and profile
// from the pane itself (same origin) and never writes into a pane.
(function(){
  'use strict';
  const MAX_PANES=Math.max(1,Math.min(8,Number(window.__HERMES_MAX_PANES__)||4));
  const STORAGE_KEY='hermes-webui-panes-v1';
  const NAME_PREFIX='hermes-profile:';
  const PROFILE_RE=/^(?:default|[a-z0-9][a-z0-9_-]{0,63})$/;
  const SESSION_RE=/^[A-Za-z0-9][A-Za-z0-9_.:-]{0,199}$/;
  const PANE_ID_RE=/^p[0-9a-z]{1,16}$/;
  const TRACK_MS=2000;
  const DELEGATES_RUNNING_MS=3000;
  const DELEGATES_IDLE_MS=15000;
  const TAIL_LINES=40;

  const tr=(key,...args)=>{
    const val=(typeof t==='function')?t(key,...args):key;
    return val===key?key:val;
  };
  const $=(id)=>document.getElementById(id);
  const el=(tag,cls,text)=>{
    const node=document.createElement(tag);
    if(cls) node.className=cls;
    if(text!=null) node.textContent=String(text);
    return node;
  };

  let panes=[];
  let layout='auto'; // 'auto' (grid when narrow) or 'columns' (one row)
  let profiles=[];
  const views=new Map(); // pane id -> {root, kind, ...}

  // ── Layout ───────────────────────────────────────────────────────────────
  function newPaneId(){
    let id='';
    do{ id='p'+Math.random().toString(36).slice(2,10); }while(panes.some(p=>p.id===id));
    return id;
  }
  function cleanPane(raw){
    if(!raw||typeof raw!=='object') return null;
    const id=PANE_ID_RE.test(String(raw.id||''))?String(raw.id):null;
    const kind=raw.kind==='delegates'?'delegates':(raw.kind==='chat'?'chat':null);
    if(!id||!kind) return null;
    if(kind==='chat'){
      const profile=String(raw.profile||'');
      if(!PROFILE_RE.test(profile)) return null;
      const session=SESSION_RE.test(String(raw.session||''))?String(raw.session):'';
      return {id,kind,profile,session};
    }
    const watch=PANE_ID_RE.test(String(raw.watch||''))?String(raw.watch):'';
    return {id,kind,watch};
  }
  function loadLayout(){
    let parsed=null;
    try{ parsed=JSON.parse(localStorage.getItem(STORAGE_KEY)||'null'); }catch(_){ parsed=null; }
    const list=(parsed&&Array.isArray(parsed.panes))?parsed.panes:[];
    layout=(parsed&&parsed.layout==='columns')?'columns':'auto';
    const out=[];
    const seen=new Set();
    for(const raw of list){
      const pane=cleanPane(raw);
      if(!pane||seen.has(pane.id)) continue;
      seen.add(pane.id);
      out.push(pane);
      if(out.length>=MAX_PANES) break;
    }
    return out;
  }
  function saveLayout(){
    try{ localStorage.setItem(STORAGE_KEY,JSON.stringify({version:1,layout,panes})); }catch(_){}
  }

  // Returns the new pane, or null when refused (limit reached or invalid).
  function addPane(kind,opts){
    if(panes.length>=MAX_PANES) return null;
    const pane=cleanPane(Object.assign({id:newPaneId(),kind},opts||{}));
    if(!pane) return null;
    if(pane.kind==='chat'&&profiles.length&&!profiles.includes(pane.profile)) return null;
    panes.push(pane);
    saveLayout();
    render();
    return pane;
  }
  function removePane(id){
    const before=panes.length;
    panes=panes.filter(p=>p.id!==id);
    if(panes.length===before) return;
    saveLayout();
    render();
  }

  // ── Chat panes ───────────────────────────────────────────────────────────
  function paneUrl(pane){
    return pane.session?('session/'+encodeURIComponent(pane.session)+'?pane=1'):'./?pane=1';
  }
  function paneNumber(id){ return panes.findIndex(p=>p.id===id)+1; }

  function buildChatView(pane){
    const root=el('section','pane pane-chat');
    root.dataset.paneId=pane.id;
    const head=el('div','pane-head');
    const num=el('span','pane-num');
    const profile=el('span','pane-profile');
    const title=el('span','pane-session');
    const open=el('a','pane-act',tr('panes_open_full'));
    open.target='_blank';
    open.rel='noopener';
    const reload=el('button','pane-act',tr('panes_reload'));
    reload.type='button';
    const close=el('button','pane-act pane-close','×');
    close.type='button';
    close.title=tr('panes_close');
    close.setAttribute('aria-label',tr('panes_close'));
    head.append(num,profile,title,open,reload,close);
    const frameWrap=el('div','pane-frame');
    const frame=document.createElement('iframe');
    // The name must be set before the frame navigates: it is this pane's
    // profile pin from its very first request.
    frame.name=NAME_PREFIX+pane.profile;
    frame.title=pane.profile;
    frame.setAttribute('allow','microphone; clipboard-write');
    frame.src=paneUrl(pane);
    const failed=el('div','pane-failed');
    failed.hidden=true;
    failed.append(el('p',null,tr('panes_load_failed')));
    const retry=el('button','panes-btn',tr('panes_reload'));
    retry.type='button';
    failed.append(retry);
    frameWrap.append(frame,failed);
    root.append(head,frameWrap);
    const view={root,kind:'chat',frame,num,profile,title,open,failed};
    const reloadPane=()=>{
      failed.hidden=true;
      try{ frame.contentWindow.location.reload(); }
      catch(_){ frame.src=paneUrl(currentPane(pane.id)||pane); }
    };
    reload.onclick=reloadPane;
    retry.onclick=()=>{ frame.src=paneUrl(currentPane(pane.id)||pane); failed.hidden=true; };
    close.onclick=()=>removePane(pane.id);
    frame.addEventListener('load',()=>trackPane(pane.id));
    return view;
  }
  function currentPane(id){ return panes.find(p=>p.id===id)||null; }

  // Read the pane's live session and profile (same origin, read-only).
  function trackPane(id){
    const pane=currentPane(id);
    const view=views.get(id);
    if(!pane||!view||view.kind!=='chat') return;
    let w=null, path='';
    try{
      w=view.frame.contentWindow;
      path=String(w.location.pathname||'');
      if(String(w.location.href)==='about:blank') return;
    }catch(_){
      // An error page (e.g. a login redirect the server refused to frame) is
      // not same-origin: show the reload hint instead of a blank pane.
      view.failed.hidden=false;
      return;
    }
    if(/\/login$/.test(path)){ view.failed.hidden=false; return; }
    view.failed.hidden=true;
    let changed=false;
    const m=path.match(/\/session\/([^/?#]+)/);
    let sid='';
    if(m){ try{ sid=decodeURIComponent(m[1]); }catch(_){ sid=''; } }
    if(!SESSION_RE.test(sid)) sid='';
    if(sid!==pane.session){ pane.session=sid; changed=true; }
    try{
      const raw=String(w.name||'');
      const name=raw.indexOf(NAME_PREFIX)===0?raw.slice(NAME_PREFIX.length):'';
      if(PROFILE_RE.test(name)&&name!==pane.profile){ pane.profile=name; changed=true; }
    }catch(_){}
    let docTitle='';
    try{ docTitle=String((w.document&&w.document.title)||''); }catch(_){}
    // The app titles a chat '<session title> — <assistant name>'.
    view.title.textContent=sid?docTitle.replace(/\s+—\s+[^—]*$/,''):'';
    view.title.title=view.title.textContent;
    if(changed){ saveLayout(); paintChatHead(pane,view); syncToolbar(); }
  }
  function paintChatHead(pane,view){
    view.num.textContent=String(paneNumber(pane.id));
    view.profile.textContent=pane.profile;
    view.frame.title=pane.profile;
    try{ if(view.frame.name!==NAME_PREFIX+pane.profile) view.frame.name=NAME_PREFIX+pane.profile; }catch(_){}
    view.open.href=pane.session?('session/'+encodeURIComponent(pane.session)+'?profile='+encodeURIComponent(pane.profile)):('./?profile='+encodeURIComponent(pane.profile));
  }

  // ── Delegates panes ──────────────────────────────────────────────────────
  function buildDelegatesView(pane){
    const root=el('section','pane pane-delegates');
    root.dataset.paneId=pane.id;
    const head=el('div','pane-head');
    const num=el('span','pane-num');
    const label=el('span','pane-session');
    const close=el('button','pane-act pane-close','×');
    close.type='button';
    close.title=tr('panes_close');
    close.setAttribute('aria-label',tr('panes_close'));
    close.onclick=()=>removePane(pane.id);
    head.append(num,label,close);
    const body=el('div','pane-delegates-body');
    root.append(head,body);
    const view={root,kind:'delegates',num,label,body,timer:null,inflight:false,key:'',alive:true};
    return view;
  }
  function delegatesTarget(pane){
    const src=currentPane(pane.watch);
    if(!src||src.kind!=='chat'||!src.session) return null;
    return {profile:src.profile,session:src.session,number:paneNumber(src.id)};
  }
  function paintDelegatesHead(pane,view){
    view.num.textContent=String(paneNumber(pane.id));
    const src=currentPane(pane.watch);
    view.label.textContent=src?tr('panes_watching',paneNumber(src.id))+' · '+src.profile:tr('panes_kind_delegates');
  }
  function fmtElapsed(seconds){
    seconds=Math.max(0,Math.floor(Number(seconds)||0));
    if(seconds<60) return seconds+'s';
    const m=Math.floor(seconds/60),s=seconds%60;
    if(m<60) return m+'m '+String(s).padStart(2,'0')+'s';
    return Math.floor(m/60)+'h '+String(m%60).padStart(2,'0')+'m';
  }
  function taskElapsed(task,delegation){
    const now=Date.now()/1000;
    if(task.duration_seconds!=null&&!task.running) return Number(task.duration_seconds);
    const start=Number(task.started_at||delegation.started_at)||0;
    if(!start) return null;
    const end=task.running?now:(Number(delegation.completed_at)||Number(task.last_activity_at)||now);
    return Math.max(0,end-start);
  }
  function statusLabel(status){
    const key='delegates_status_'+String(status||'unknown').replace(/[^a-z_]/g,'');
    const label=tr(key);
    return label!==key?label:String(status||'unknown');
  }
  function renderDelegates(view,data,message){
    const body=view.body;
    const keep={};
    body.querySelectorAll('pre[data-key]').forEach(pre=>{
      if(pre.scrollTop+pre.clientHeight<pre.scrollHeight-4) keep[pre.dataset.key]=pre.scrollTop;
    });
    body.replaceChildren();
    if(message){ body.append(el('p','pane-note',message)); return; }
    const delegations=(data&&Array.isArray(data.delegations))?data.delegations:[];
    if(!delegations.length){ body.append(el('p','pane-note',tr('panes_delegates_none'))); return; }
    for(const d of delegations){
      const group=el('div','pd-group');
      if(d.background) group.append(el('div','pd-meta',tr('delegates_background')+(d.delivery_state?' · '+d.delivery_state:'')));
      for(const task of (d.tasks||[])){
        const row=el('div','pd-task');
        row.dataset.status=String(task.status||'unknown');
        const head=el('div','pd-head');
        head.append(el('span','pd-dot'));
        const goal=el('span','pd-goal',task.goal||('#'+(Number(task.index)+1)));
        goal.title=task.goal||'';
        head.append(goal);
        if(task.profile) head.append(el('span','pd-badge',tr('delegates_ran_as',task.profile)));
        else if(task.route_label) head.append(el('span','pd-badge',tr('delegates_route',task.route_label)));
        head.append(el('span','pd-status',statusLabel(task.status)));
        const elapsed=taskElapsed(task,d);
        if(elapsed!=null) head.append(el('span','pd-elapsed',fmtElapsed(elapsed)));
        row.append(head);
        if(task.tail&&task.tail.text){
          const lines=String(task.tail.text).replace(/\s+$/,'').split('\n').slice(-TAIL_LINES).join('\n');
          const pre=el('pre','pd-tail',lines);
          pre.dataset.key=d.delegation_id+':'+task.index;
          row.append(pre);
        }
        group.append(row);
      }
      body.append(group);
    }
    body.querySelectorAll('pre[data-key]').forEach(pre=>{
      const k=pre.dataset.key;
      pre.scrollTop=(k in keep)?keep[k]:pre.scrollHeight;
    });
  }
  function scheduleDelegates(id,ms){
    const view=views.get(id);
    if(!view||!view.alive) return;
    if(view.timer) clearTimeout(view.timer);
    view.timer=setTimeout(()=>{ view.timer=null; pollDelegates(id); },ms);
  }
  async function pollDelegates(id){
    const pane=currentPane(id);
    const view=views.get(id);
    if(!pane||!view||!view.alive||view.inflight) return;
    paintDelegatesHead(pane,view);
    const target=delegatesTarget(pane);
    if(!target){
      view.key='';
      renderDelegates(view,null,tr('panes_delegates_no_session'));
      scheduleDelegates(id,TRACK_MS);
      return;
    }
    const key=target.profile+'\n'+target.session;
    if(key!==view.key){ view.key=key; view.body.replaceChildren(); }
    view.inflight=true;
    let data=null;
    try{
      const res=await fetch('api/session/delegates?session_id='+encodeURIComponent(target.session),{
        credentials:'same-origin',
        headers:{'X-Hermes-Profile':target.profile,'Accept':'application/json'},
      });
      if(res.ok) data=await res.json();
    }catch(_){ data=null; }
    finally{ view.inflight=false; }
    if(!view.alive||view.key!==key) return;
    if(data&&Array.isArray(data.delegations)) renderDelegates(view,data,null);
    scheduleDelegates(id,(data&&Number(data.running)>0)?DELEGATES_RUNNING_MS:DELEGATES_IDLE_MS);
  }

  // ── Rendering ────────────────────────────────────────────────────────────
  function render(){
    const grid=$('panesGrid');
    for(const [id,view] of views){
      if(!currentPane(id)){
        view.alive=false;
        if(view.timer) clearTimeout(view.timer);
        view.root.remove();
        views.delete(id);
      }
    }
    for(const pane of panes){
      let view=views.get(pane.id);
      if(!view){
        view=pane.kind==='chat'?buildChatView(pane):buildDelegatesView(pane);
        views.set(pane.id,view);
        grid.append(view.root);
        if(pane.kind==='delegates') setTimeout(()=>pollDelegates(pane.id),0);
      }
      if(pane.kind==='chat') paintChatHead(pane,view);
      else paintDelegatesHead(pane,view);
    }
    grid.dataset.count=String(panes.length);
    grid.dataset.layout=layout;
    $('panesLayoutBtn').setAttribute('aria-pressed',layout==='columns'?'true':'false');
    $('panesEmpty').hidden=panes.length>0;
    syncToolbar();
  }
  function syncToolbar(){
    const kind=$('panesKind').value;
    const full=panes.length>=MAX_PANES;
    $('panesProfileField').hidden=kind!=='chat';
    $('panesWatchField').hidden=kind!=='delegates';
    const profileSel=$('panesProfile');
    const used=new Set(panes.filter(p=>p.kind==='chat').map(p=>p.profile));
    const prev=profileSel.value;
    profileSel.replaceChildren();
    for(const name of profiles){
      const opt=el('option',null,name);
      opt.value=name;
      profileSel.append(opt);
    }
    if(prev&&profiles.includes(prev)&&!used.has(prev)) profileSel.value=prev;
    else{
      const free=profiles.find(n=>!used.has(n));
      if(free) profileSel.value=free;
    }
    const watchSel=$('panesWatch');
    const prevWatch=watchSel.value;
    watchSel.replaceChildren();
    for(const p of panes){
      if(p.kind!=='chat') continue;
      const opt=el('option',null,paneNumber(p.id)+' · '+p.profile);
      opt.value=p.id;
      watchSel.append(opt);
    }
    if(prevWatch&&panes.some(p=>p.id===prevWatch)) watchSel.value=prevWatch;
    const canAdd=!full&&(kind==='chat'?profiles.length>0:watchSel.options.length>0);
    $('panesAddBtn').disabled=!canAdd;
    $('panesLimit').textContent=tr('panes_limit',MAX_PANES)+' · '+panes.length+'/'+MAX_PANES;
    $('panesLimit').classList.toggle('is-full',full);
  }

  async function loadProfiles(){
    try{
      const res=await fetch('api/profiles',{credentials:'same-origin',headers:{'Accept':'application/json'}});
      if(res.status===401){ location.href='login?next='+encodeURIComponent(location.pathname); return; }
      const data=res.ok?await res.json():null;
      const list=(data&&Array.isArray(data.profiles))?data.profiles:[];
      profiles=list.map(p=>p&&p.name).filter(n=>typeof n==='string'&&PROFILE_RE.test(n));
      if(!profiles.length&&data&&PROFILE_RE.test(String(data.active||''))) profiles=[String(data.active)];
    }catch(_){ profiles=[]; }
  }

  async function init(){
    if(typeof loadLocale==='function'){ try{ loadLocale(); }catch(_){} }
    if(typeof applyLocaleToDOM==='function'){ try{ applyLocaleToDOM(); }catch(_){} }
    panes=loadLayout();
    $('panesKind').addEventListener('change',syncToolbar);
    $('panesLayoutBtn').addEventListener('click',()=>{
      layout=layout==='columns'?'auto':'columns';
      saveLayout();
      render();
    });
    $('panesAddForm').addEventListener('submit',(ev)=>{
      ev.preventDefault();
      const kind=$('panesKind').value;
      if(kind==='chat') addPane('chat',{profile:$('panesProfile').value});
      else addPane('delegates',{watch:$('panesWatch').value});
    });
    await loadProfiles();
    render();
    setInterval(()=>{ for(const p of panes) if(p.kind==='chat') trackPane(p.id); },TRACK_MS);
  }

  window.HermesPanes={MAX_PANES,addPane,removePane,panes:()=>panes.map(p=>Object.assign({},p)),loadLayout,cleanPane};
  if(document.readyState==='loading') document.addEventListener('DOMContentLoaded',init);
  else init();
})();
