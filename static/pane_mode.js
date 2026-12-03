// Pane mode: this window is one pane of the multi-pane view (/panes, see
// static/panes.js and api/pane_view.py).
//
// A pane is the full app in a same-origin <iframe> whose URL has ?pane=1. Its
// profile is the iframe's own window.name pin (static/window_profile.js), so it
// needs nothing else to stay on its profile. Pane mode only changes what would
// otherwise leak between panes or exhaust the browser's connection pool:
//   - the shared last-session key ('hermes-webui-session') is private to the
//     pane: it neither restores the session another window or pane wrote last
//     (it opens the session in its URL, or a new chat) nor overwrites the one
//     the single view restores on its next load;
//   - the sidebar's live SSE streams stay closed, so 4 panes streaming at once
//     plus the pane page fit the ~6 connections per origin of HTTP/1.1
//     (static/sessions.js _sidebarSseBackgrounded);
//   - every URL the app writes into history keeps pane=1, so an in-pane reload
//     is still a pane request the server lets this origin frame.
// Pane mode is off unless the URL asks for it AND the parent is this origin.
(function(){
  'use strict';
  if(typeof window==='undefined') return;
  var on=false;
  try{
    var q=new URLSearchParams(window.location.search);
    on=q.get('pane')==='1'
      && window.top!==window.self
      && window.parent.location.origin===window.location.origin;
  }catch(_){on=false;}
  window.hermesPaneMode=function(){ return on; };
  if(!on) return;
  try{ document.documentElement.classList.add('hermes-pane'); }catch(_){}

  // One guard for every reader and writer of the last-session key (boot,
  // sessions, messages, commands, ui): in a pane it lives in memory only.
  var SESSION_KEY='hermes-webui-session';
  var paneSession=null;
  try{
    var store=window.localStorage;
    var proto=window.Storage&&window.Storage.prototype;
    if(store&&proto){
      var nativeGet=proto.getItem, nativeSet=proto.setItem, nativeRemove=proto.removeItem;
      proto.getItem=function(key){
        if(this===store&&String(key)===SESSION_KEY) return paneSession;
        return nativeGet.apply(this,arguments);
      };
      proto.setItem=function(key,value){
        if(this===store&&String(key)===SESSION_KEY){ paneSession=String(value); return; }
        return nativeSet.apply(this,arguments);
      };
      proto.removeItem=function(key){
        if(this===store&&String(key)===SESSION_KEY){ paneSession=null; return; }
        return nativeRemove.apply(this,arguments);
      };
    }
  }catch(_){}

  function keepPaneParam(url){
    try{
      var u=new URL(String(url),document.baseURI||window.location.href);
      if(u.origin!==window.location.origin||u.searchParams.get('pane')==='1') return url;
      u.searchParams.set('pane','1');
      return u.pathname+u.search+u.hash;
    }catch(_){return url;}
  }
  var hist=window.history;
  if(!hist) return;
  ['pushState','replaceState'].forEach(function(method){
    var native=hist[method];
    if(typeof native!=='function') return;
    hist[method]=function(state,title,url){
      if(url===undefined||url===null) return native.call(this,state,title);
      return native.call(this,state,title,keepPaneParam(url));
    };
  });
})();
