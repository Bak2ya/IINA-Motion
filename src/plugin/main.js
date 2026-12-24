// File-local cache and playback telemetry for Motion streams.
// Only tokenized localhost Motion streams receive the streaming cache profile.
// Resume supplements and diagnostics are written separately from source media.
const {core,event,http,console,mpv}=iina;
const PRIVATE_STREAM=/^http:\/\/127\.0\.0\.1:(\d+)\/s\/([0-9a-f]{32})\/(?:master|entry)\.m3u8$/;
const TIMELINE_ERRORS={
  timeline_analysis_required:'원본 프레임의 시간을 확인하지 못해 원본으로 재생합니다.',
  timeline_invalid_pts:'디코딩된 프레임의 시간이 중복되거나 잘못되어 원본으로 재생합니다.',
  timeline_missing_coverage:'보간에 필요한 앞뒤 프레임을 찾지 못해 원본으로 재생합니다.',
  timeline_unsafe_gap:'프레임 간격이 너무 긴 구간은 원본으로 재생합니다.',
  timeline_resource_limit:'영상 조각이 처리 메모리 한도를 넘어 원본으로 재생합니다.'
};
const MATCH=/^http:\/\/127\.0\.0\.1:(\d+)\/master\.m3u8\?[^#]*\btoken=([0-9a-f]{32})(?:&|$)/i;
const OPTIONS=[['cache','yes'],['cache-secs',12],['demuxer-max-bytes','32MiB'],
               ['demuxer-readahead-secs',2],['demuxer-hysteresis-secs',3]];
let tested={},configState='hook_missing',configNote='not_matched',configAccepted=false;
let lastFileURL='',active=null,lastSentAt=0,lastValue=null,acked=false;
let pending=false,pendingSince=0,pendingSeq=0,seekHighUntil=0;
let playerShutDown=false,telemetryLoaded=false,lastTelemetry=null;
let lastCacheWait=null;
let adaptiveFrame=null, onAdaptiveFrame=()=>{};
let stablePosition=null, seekStarted=null, seekRanges=[];
let rangesAt=0;
const seekHistory=[];
const seekTotals={completed:0, superseded:0};
function log(s){try{console.log('[IINA-Motion] '+s)}catch(_){}}
function osd(s){try{if(iina.preferences&&iina.preferences.get('show_status_osd')===false)return;core.osd(s)}catch(_){}}
function identity(raw){const url=String(raw||'');const scoped=PRIVATE_STREAM.exec(url);
  const m=scoped||MATCH.exec(url);
  return m?{base:'http://127.0.0.1:'+m[1]+(scoped?'/s/'+m[2]:''),token:m[2].toLowerCase(),scoped:!!scoped}:null;}
function fileURL(){for(const fn of [()=>mpv.getString('stream-open-filename'),()=>core.status.url,
                                     ()=>mpv.getString('path'),()=>lastFileURL]){
  try{const s=String(fn()||'');if(identity(s))return s;}catch(_){}}
  return '';
}
function errorText(e){
  let a='';try{a=String(e&&e.message||e)}catch(_){}
  return a.replace(/https?:\/\/[^\s"'<>]+/gi,'[URL]')
    .replace(/\b[0-9a-f]{32}\b/gi,'[TOKEN]')
    .replace(/\/(?:Users|home|Volumes|private|tmp)\/[^\s"'<>]+/gi,'[PATH]')
    .replace(/[\r\n]/g,' ').slice(0,160);
}
function read(name){const key='file-local-options/'+name;
  for(const q of [key,'options/'+name,name]){
    try{const value=mpv.getString(q);if(value!==null&&value!==undefined)return String(value)}catch(_){}
  }
  return '(unreadable)';
}
function agrees(name,want,actual){const s=String(actual).trim().toLowerCase();
  if(name==='cache')return ['yes','true','1'].includes(s);
  if(name==='demuxer-max-bytes')return s==='33554432'||s==='32mib';
  const x=Number(s);return Number.isFinite(x)&&Math.abs(x-Number(want))<0.011;
}
function sendCfg(stage,options){const id=identity(fileURL());if(!id)return;
  const body={stage,options};const uri=id.base+'/motion2ucfg?token='+id.token+
   '&payload='+encodeURIComponent(JSON.stringify(body));
  http.get(uri,{}).catch(e=>log('config upload failed '+errorText(e)));
}
function attempt(stage){if(tested[stage]||!identity(fileURL()))return;
  tested[stage]=true;const items={};let w=0,r=0;
  for(const [name,want] of OPTIONS){const key='file-local-options/'+name;
    let ok=false,reason='';let actual=read(name);
    // When earlier stage verified, report readback again; do not write the same
    // option repeatedly unless it is no longer set as intended.
    if(agrees(name,want,actual)){ok=false;} // already matches; no write performed in this stage
    else{
      try{mpv.set(key,want);ok=true}catch(e){reason='mpv.set: '+errorText(e)}
      if(!ok){try{mpv.command('set',[key,String(want)]);ok=true;reason='';}
        catch(e){reason+='; mpv.command: '+errorText(e)}}
      actual=read(name);
    }
    const verified=agrees(name,want,actual);
    if(ok)w++;if(verified)r++;
    items[name]={write_accepted:ok,verified,readback:String(actual).slice(0,40),error:reason};
  }
  configAccepted=w===5;
  configState=r===5?'hook_verified':(w===5?'hook_write_only':(w>0?'hook_partial':'hook_fail'));
  configNote=stage+':w'+w+'/5,r'+r+'/5,failed='+OPTIONS.filter(([n])=>!items[n].verified).map(([n])=>n).join(',');
  log(stage+' '+configNote);
  sendCfg(stage,items);
  lastSentAt=0;
}
function attach(){const found=identity(core.status.url||lastFileURL);if(!found)return false;
  if(active&&active.base===found.base&&active.token===found.token)return false;
  active=found;pending=false;pendingSince=0;seekHighUntil=0;pendingSeq++;lastSentAt=0;lastValue=null;acked=false;
  lastTelemetry=null;lastCacheWait=null;adaptiveFrame=null;log('stream attached');return true;
}
function readNumberSafe(name){try{const n=mpv.getNumber(name);return Number.isFinite(n)?Math.round(n*1000)/1000:null}catch(_){return null}}
function readFlagSafe(name){try{const v=mpv.getFlag(name);return (v===true||v===false)?v:((v===1||v===0)?Boolean(v):null)}catch(_){return null}}
function readMpvValue(name){try{return mpv.getNative(name) ?? null}catch(_){return null}}
function playbackDiagnostics(){const result={};
  for(const [short,name] of [['cache_wait','paused-for-cache'],['vo_configured','vo-configured'],
             ['seeking','seeking'],['demux_idle','demuxer-cache-idle'],
             ['display_sync_active','display-sync-active']]){
    const v=readFlagSafe(name);if(v!==null)result[short]=v;}
  for(const [short,name] of [['cache_pct','cache-buffering-state'],['cache_s','demuxer-cache-duration'],
   ['drops','frame-drop-count'],['decoder_drops','decoder-frame-drop-count'],['avsync_s','avsync'],
   ['container_fps','container-fps'],['estimated_vf_fps','estimated-vf-fps'],
   ['display_fps','display-fps'],['estimated_display_fps','estimated-display-fps'],
   ['vsync_ratio','vsync-ratio'],['mistimed_frames','mistimed-frame-count'],
   ['vo_delayed_frames','vo-delayed-frame-count']]){
    const v=readNumberSafe(name);if(v!==null)result[short]=v;}
  return result;
}
function report(force,cached=false,target=null,cacheHit=false){if(playerShutDown||!active)return;
  let sample=lastTelemetry;
  if(!cached){
    const st=core.status;
    const pos=target===null ? (seekStarted?.target ?? Number(st.position)) : target;
    if(st.idle||!Number.isFinite(pos)||pos<0||pos>(active.scoped?43200.5:300.5))return;
    sample={pos,paused:Boolean(st.paused)};
    lastTelemetry=sample;
  }
  if(!sample)return;
  const {pos,paused}=sample;
  const ms=Date.now();if(pending&&ms-pendingSince<2500&&target===null)return;
  if(pending){pending=false;pendingSeq++;}
  const jump=target!==null||(lastValue!==null&&Math.abs(pos-lastValue)>7);
  if(jump)seekHighUntil=ms+9000;
  const interval=ms<seekHighUntil?220:850;
  if(!force&&!jump&&ms-lastSentAt<interval)return;
  const diag=cached ? (lastCacheWait===null ? {} : {cache_wait:lastCacheWait}) : playbackDiagnostics();
  if(!cached && typeof diag.cache_wait==='boolean')lastCacheWait=diag.cache_wait;
  lastValue=pos;lastSentAt=ms;pending=true;pendingSince=ms;
  const serial=++pendingSeq,stream=active;
  const uri=stream.base+'/motion2e?token='+stream.token+'&pos='+encodeURIComponent(pos.toFixed(3))+
    '&paused='+(paused?'1':'0')+'&jump='+(jump?'1':'0')+
    '&kind='+(target!==null ? (cacheHit?'seek_cached':'seek_native') : force?'hello':'tick')+
    '&diag='+encodeURIComponent(JSON.stringify(diag))+
    '&cfg='+encodeURIComponent(configState)+
    '&cfgnote='+encodeURIComponent(configNote.slice(0,380));
  http.get(uri,{}).then(reply=>{
    if(serial!==pendingSeq||active!==stream||playerShutDown)return;
    pending=false;
    if(!acked){acked=true;log('telemetry acknowledged');}
    try {
      const data=typeof reply.data==='string' ? JSON.parse(reply.data) : reply.data;
      if(reply.statusCode===200 && Number.isInteger(data?.video_index) &&
          ['native','motion','pending','unavailable'].includes(data.video_mode)) {
        const frame={mode:data.video_mode,index:data.video_index,
          error:Object.hasOwn(TIMELINE_ERRORS,data.timeline_error) ? data.timeline_error : ''};
        adaptiveFrame=frame;
        // IINA resolves HTTP promises on URLSession's queue. Its native
        // opener synchronously enters the main queue, so resume on an IINA timer.
        setTimeout(()=>{
          if(!playerShutDown && active===stream && adaptiveFrame===frame) onAdaptiveFrame();
        },0);
      }
    } catch (_) {}
  }).catch(e=>{if(serial===pendingSeq)pending=false;log('telemetry HTTP error '+errorText(e));});
}
function pulse(force=false){if(playerShutDown||!telemetryLoaded)return;
  try{const attached=attach();report(force||attached)}catch(e){log('pulse error '+errorText(e))}}
function cacheWaitChanged(){
  if(playerShutDown||!telemetryLoaded)return;
  const value=readFlagSafe('paused-for-cache');
  if(value===null||value===lastCacheWait)return;
  // Preserve the edge for the next heartbeat even if a request is in flight.
  lastCacheWait=value;
  if(value&&seekStarted)seekStarted.waits++;
  pulse(true);
}
function fileLoaded(u){if(u)lastFileURL=String(u);
  if(playerShutDown)return;
  telemetryLoaded=true;attempt('file_loaded');pulse(true);
}
function rememberSeekContext() {
  if(playerShutDown||!telemetryLoaded||seekStarted)return;
  const pos=Number(core.status.position);
  if(Number.isFinite(pos)&&pos>=0)stablePosition=pos;
}
function updateSeekRanges() {
  if(playerShutDown||!telemetryLoaded)return;
  const now=Date.now();
  if(now-rangesAt<250)return;
  rangesAt=now;
  try {
    const raw=mpv.getNative('demuxer-cache-state');
    const ranges=raw && raw['seekable-ranges'];
    seekRanges=Array.isArray(ranges)?ranges.filter(r=>r&&Number.isFinite(r.start)&&Number.isFinite(r.end)).slice(-12):[];
  } catch (_) { seekRanges=[]; }
}
function seekEvent() {
  if(playerShutDown||!telemetryLoaded||stablePosition===null)return;
  const to=readNumberSafe('time-pos');
  if(to===null)return;
  const from=seekStarted ? seekStarted.target : stablePosition;
  const delta=to-from;
  if(Math.abs(delta)<0.75)return;
  if(seekStarted)seekTotals.superseded++;
  const rounded=Math.round(delta);
  const step=[-10,-5,5,10].includes(rounded)&&Math.abs(delta-rounded)<0.75?rounded:0;
  const hit=seekRanges.length ? seekRanges.some(r=>r.start<=to&&to<=r.end) : null;
  seekStarted={at:Date.now(),target:to,step,cacheHit:hit,mode:active?'motion':'original',waits:0};
  if(active && active.scoped)report(true,false,to,hit===true);
}
function seekFinished() {
  if(playerShutDown||!telemetryLoaded)return;
  if(seekStarted) {
    seekTotals.completed++;
    seekHistory.push({mode:seekStarted.mode,step:seekStarted.step,cacheHit:seekStarted.cacheHit,
      waits:seekStarted.waits,restartMs:Math.max(0,Math.min(120000,Date.now()-seekStarted.at))});
    if(seekHistory.length>120)seekHistory.shift();
    seekStarted=null;
  }
  rememberSeekContext();
  updateSeekRanges();
  pulse(true);
}
function resetTelemetry(){
  adaptiveFrame=null;
  telemetryLoaded=false;active=null;lastTelemetry=null;lastCacheWait=null;lastFileURL='';pending=false;pendingSeq++;acked=false;seekHighUntil=0;
  configAccepted=false;configState='hook_missing';configNote='not_matched';tested={};
  stablePosition=null;seekStarted=null;seekRanges=[];rangesAt=0;
}
try{
  mpv.addHook('on_load',50,()=>{try{if(!playerShutDown)attempt('on_load')}catch(e){log('on_load: '+errorText(e))}});
  try{mpv.addHook('on_preloaded',50,()=>{try{if(!playerShutDown)attempt('on_preloaded')}catch(e){log('on_preloaded: '+errorText(e))}})}
  catch(e){log('no on_preloaded hook: '+errorText(e))}
  event.on('iina.file-loaded',fileLoaded);
  event.on('mpv.file-loaded',()=>fileLoaded());
  event.on('mpv.time-pos.changed',()=>{rememberSeekContext();pulse();});
  event.on('mpv.pause.changed',()=>pulse(true));
  event.on('mpv.paused-for-cache.changed',cacheWaitChanged);
  event.on('mpv.seek',seekEvent);
  event.on('mpv.demuxer-cache-state.changed',updateSeekRanges);
  event.on('mpv.playback-restart',seekFinished);
  event.on('mpv.end-file',resetTelemetry);
  event.on('mpv.shutdown',()=>{playerShutDown=true;resetTelemetry();});
  // AppKit can drain timers after libmpv has destroyed its handle. Heartbeats
  // only reuse an event snapshot so even a queued timer cannot query libmpv.
  setInterval(()=>{if(Date.now()-lastSentAt>=2000)report(false,true);},2000);
  log('ready (file-system permission; 5 file-local cache options; HLS telemetry)');
}catch(e){log('listener setup error: '+errorText(e))}


// The player window owns its process session. State changes are applied only
// after IINA confirms the target has loaded in this window.
(function () {
  const { sidebar, menu, utils } = iina;
  const VERSION = '0.6.0';
  const BRIDGE = '2W.4';
  const BRIDGE_REVISION = '2W.53';
  const ENGINE_DISPLAY_VERSION = '2YA.v02';
  const PROJECT_URL = 'https://github.com/Bak2ya/IINA-Motion';
  const RELEASE_TAG = 'v0.6.0';
  const RELEASE_API = 'https://api.github.com/repos/Bak2ya/IINA-Motion/releases/tags/' + RELEASE_TAG;
  const INSTALLER_ASSET = 'IINA-Motion-v0.6.0_Mac-Installer.zip';
  const BRIDGE_HOME = '~/Library/Application Support/IINA-Motion-Bridge/';
  const RUNTIME = BRIDGE_HOME + 'runtime/';
  const HELPER = RUNTIME + 'bridge_manager_2u.py';
  const INDEXED_STREAM=/^http:\/\/127\.0\.0\.1:\d+\/c\/[0-9a-f]{32}\/motion\.mkv$/;
  const EXTENSIONS = ['mp4', 'mkv', 'mov', 'm4v', 'ts', 'webm'];
  const SUBTITLE_SLOTS = [
    {key:'id', property:'sid', visibility:'sub-visibility'},
    {key:'secondID', property:'secondary-sid', visibility:'secondary-sub-visibility'}
  ];
  // One writer per player. View revisions and media identities have separate lifetimes.
  let mediaGeneration=0, viewRevision=0, intentRevision=0, previousIntent=false;
  function requested() {
    if (operation?.kind==='stop' || operation?.cancelled || native?.stopping) return false;
    return !!(native || loaded || operation?.kind==='start');
  }
  function acceptPlayback(want) {
    if (playerShutDown || typeof want!=='boolean' || want===requested() ||
        operation?.kind==='stop' || operation?.cancelled || native?.stopping) return publish();
    if (!want) {
      if (autoSource) autoSource.attempted=true;
      stopPlayback();
    } else if (!drainingSession && !transition && !foreign) startPlayback();
    publish();
  }
  let phase = 'checking';
  let detail = '보조 엔진 확인 중';
  let installed = false;
  let compatible = false;
  let foreign = false;
  let checking = false;
  let bridgeProblem = '';
  let drainingSession = null;
  let autoSource = null;
  let operation = null;
  let loaded = null;
  let transition = null;
  let sidebarLoaded = false;
  let viewReady = false;
  let fileReady = false;
  let lastSidebarUpdate = 0;
  let sourceInfo = null;
  const mediaCache = new Map();
  const phases = [];
  let metrics = {};
  let outputReading = null;
  let lastOutputSample = 0;
  let outputReconfigurations = 0;
  let outputSeekEvents = 0;
  const outputSamples = [];
  let bridgeRevision = '';
  let indexedAvailable = false;
  let engineState = 'checking';
  let engineError = null;
  let releaseState = 'unchecked';
  let releasePage = '';
  let linkError = '';
  let reportState = '';
  let reportPath = '';
  let reporting = false;
  let reportError = null;
  let shortcutStatus = '';
  let registeredShortcut = null;
  let shortcutRefreshPending = false;
  let lastToggle = -Infinity;
  const REPORT_ERROR_FILE='@data/report-export-errors.json';
  const REPORT_PATTERN=/^IINA-Motion-(?:Plugin-)?Diagnostics-[0-9a-f-]+\.(?:zip|json)$/;
  const REPORT_STAGES=new Set(['input','collect','serialize','privacy','destination','write','verify','response',
    'fallback_write','fallback_verify','reveal','export']);
  const REPORT_CODES=new Set(['invalid_session','invalid_report_data','report_collect_failed','report_serialize_failed',
    'privacy_check','report_destination','report_permissions','report_disk_full','report_zip_write',
    'report_zip_invalid','report_response','report_verify_failed','report_fallback_write','report_fallback_verify',
    'report_reveal_failed','report_export_failed','report_export_exists','bridge_not_installed','python_missing',
    'bridge_response_invalid','bridge_version_mismatch','report_bridge_failed']);
  const CADENCE_FIELDS=['avg_fps','reference_fps','measured_fps','windows','intervals',
    'min_interval_ms','median_interval_ms','max_interval_ms'];
  let lastError = '';
  let lastSession = '';
  let startupTiming = {};
  let resumePending = null;
  let native = null;
  let nativeMetrics = null;

  // HLS starts on the original clock. Store only a local, one-use supplement
  // for playback that cannot update the original's native Watch Later entry.
  function resumeFile(path) {
    let a=2166136261, b=5381;
    for(let n=0;n<path.length;n++) {
      const code=path.charCodeAt(n);
      a=Math.imul(a^code,16777619);
      b=Math.imul(b,33)^code;
    }
    return '@data/resume-'+(a>>>0).toString(16)+'-'+(b>>>0).toString(16)+'.json';
  }

  function resumeSetting() {
    const save=readFlagSafe('options/save-position-on-quit');
    const resume=readFlagSafe('options/resume-playback');
    if(save===false || resume===false) return false;
    return save===true ? true : null;
  }

  function readResume(path) {
    try {
      const text=iina.file.read(resumeFile(path));
      const item=text && JSON.parse(text);
      if(item?.path===path && Number.isFinite(item.pos) && Number.isFinite(item.duration)) return item;
    } catch (_) {}
    return null;
  }

  function clearResume(path) {
    try { if(readResume(path)) iina.file.delete(resumeFile(path)); } catch (_) {}
  }

  function checkpoint(stream, force=false) {
    if(!stream?.resumeEnabled || !stream.validPosition || !Number.isFinite(stream.last.pos)) return;
    const {path,duration}=stream.original;
    const now=Date.now();
    if(!force && now-(stream.savedAt||0)<3000) return;
    stream.savedAt=now;
    const reachedEnd=stream.finished && stream.last.pos>=stream.playableEnd-0.25;
    const pos=reachedEnd || stream.last.pos<1 ? 0 :
      Math.min(stream.last.pos,Math.max(0,duration-0.25));
    try {
      iina.file.write(resumeFile(path),JSON.stringify({path,pos,duration,size:stream.original.size}));
    } catch (_) {}
  }

  function stageOriginalResume() {
    if(playerShutDown || transition || loaded && matches(loaded.url)) return;
    resumePending=null;
    const path=localPath(mpv.getString('stream-open-filename') || mpv.getString('path'));
    if(!path || !EXTENSIONS.includes(path.split('.').pop().toLowerCase())) return;
    const enabled=resumeSetting();
    if(enabled===false) { clearResume(path); return; }
    if(enabled!==true) return;
    const item=readResume(path);
    const duration=readNumberSafe('duration');
    const size=readNumberSafe('file-size');
    if(!item || duration===null || duration<2) return;
    if(Math.abs(duration-item.duration)>1 || item.pos<0 || item.pos>=duration ||
        (item.size>0 && size>0 && item.size!==size)) {
      clearResume(path);
      return;
    }
    // This hook runs after the native Watch Later settings are applied and
    // before the first decoder seek. Only the position is supplemented.
    mpv.set('file-local-options/start',item.pos.toFixed(3));
    resumePending={path,pos:item.pos};
  }

  function playbackRestarted() {
    if(playerShutDown) return;
    if (native?.indexed && fileReady && matches(native.path)) native.indexed.restarted=Date.now();
    recordNativeEvent('playback_restart');
    if (native && native.seekAt!==null && matches(native.path)) {
      nativeMetrics.seek_restarts++;
      nativeMetrics.last_seek_restart_ms=Date.now()-native.seekAt;
      native.seekAt=null;
    }
    if(transition && matches(transition.url)) {
      transition.restarted=true;
      if(PRIVATE_STREAM.test(transition.url)) {
        const now=Date.now();
        startupTiming.bridge_ready_to_mpv_restart_ms=Math.max(0,now-transition.bridgeReadyAt);
        startupTiming.load_to_mpv_restart_ms=Math.max(0,now-transition.began);
        if(operation?.kind==='start') startupTiming.command_to_mpv_restart_ms=Math.max(0,now-operation.began);
      }
    }
    if(resumePending && fileReady && matches(resumePending.path) && !readFlagSafe('seeking')) {
      const pos=readNumberSafe('time-pos') ?? playerPosition(-1);
      if(resumeSetting()===true && Math.abs(pos-resumePending.pos)<0.8) {
        try {
          mpv.command('write-watch-later-config',[]);
          clearResume(resumePending.path);
        } catch (_) {}
      }
      resumePending=null;
    }
    if(fileReady && autoSource && !transition && matches(autoSource.path)) autoSource.resumeChecked=true;
    if (loaded) metrics={...metrics,cache_wait:readFlagSafe('paused-for-cache')};
    if (viewReady) refreshOutputReading();
    playbackChanged();
    if (loaded) publish();
  }

  function currentURL() {
    try { return String(core.status.url || ''); } catch (_) { return ''; }
  }

  function localPath(url) {
    let path = String(url || '');
    if (path.startsWith('file://')) {
      path = path.slice(7).replace(/^localhost\//, '/');
      try { path = decodeURIComponent(path); } catch (_) { return null; }
    }
    return path.startsWith('/') && !/[\x00-\x1f\x7f]/.test(path) ? path : null;
  }

  function sameMedia(a, b) {
    return !!a && !!b && (a === b || (!!localPath(a) && localPath(a) === localPath(b)));
  }

  function capture() {
    if (!fileReady || playerShutDown) return null;
    const st = core.status;
    const path = localPath(currentURL());
    const pos = readNumberSafe('time-pos') ?? Number(st.position);
    const duration = Number(st.duration);
    if (st.idle || st.isNetworkResource || !path ||
        !EXTENSIONS.includes(path.split('.').pop().toLowerCase()) ||
        !Number.isFinite(pos) || !Number.isFinite(duration) || duration < 2) return null;
    return { path, pos, duration, size:readNumberSafe('file-size'),
      paused:paused(), speed:speed(), audioID:trackID('audio','id') };
  }

  function paused() {
    return readFlagSafe('pause') ?? !!core.status.paused;
  }

  function speed() {
    return Number(core.status.speed) || 1;
  }

  function trackID(kind, key) {
    try {
      const value = core[kind][key];
      return Number.isInteger(value) ? value : null;
    } catch (_) { return null; }
  }

  function playerPosition(fallback) {
    const pos = core.status.position;
    return Number.isFinite(pos) && pos >= 0 ? pos : fallback;
  }

  function update(next, message, show = false) {
    if (phases[phases.length-1]!==next) {
      phases.push(next);
      if (phases.length>30) phases.shift();
    }
    phase = next;
    detail = message;
    if (show && fileReady && !playerShutDown) osd(message);
    publish();
  }

  function failPlayback(reason, code = '') {
    lastError = code;
    const unsupported = unsupportedMedia(code);
    const message = '60fps 보간에 실패했습니다. ' + reason;
    update(unsupported ? 'unsupported' : 'failed', unsupported ? reason : message);
    if (fileReady && !playerShutDown) {
      try { core.osd(unsupported ? reason : message); } catch (_) {}
    }
  }

  function unsupportedMedia(code) {
    return /^unsupported_/.test(code) && code!=='unsupported_position' ||
      ['missing_audio','audio_selection_unavailable'].includes(code) || Object.hasOwn(TIMELINE_ERRORS,code);
  }

  function rememberSource(path) {
    if (path === (autoSource && autoSource.path)) return;
    mediaGeneration++;
    if(resumePending?.path!==path) resumePending=null;
    autoSource = path ? {path, attempted:false, endLimit:Infinity, metadataAttempts:0} : null;
    sourceInfo = path ? mediaCache.get(path) || null : null;
    metrics = {};
    outputReading = null;
    outputSamples.length = 0;
    lastOutputSample = outputReconfigurations = outputSeekEvents = 0;
    lastError='';
    lastSession='';
    startupTiming={};
    nativeMetrics=null;
    seekHistory.length=0;
    seekTotals.completed=seekTotals.superseded=0;
    if (!loaded && !operation) {
      if (phase==='failed'||phase==='unsupported'||phase==='finished') update('idle','원본 재생');
    }
  }

  function rememberMedia(details) {
    if (!autoSource || !details || typeof details!=='object') return;
    const clean={};
    for(const key of ['fps','width','height']) {
      if (Number.isFinite(details[key])&&details[key]>0) clean[key]=details[key];
    }
    if (typeof details.codec==='string'&&/^[a-z0-9_]{1,16}$/.test(details.codec)) clean.codec=details.codec;
    if (['constant','variable','unverified'].includes(details.cadence?.status)) {
      const cadence={status:details.cadence.status};
      for(const key of CADENCE_FIELDS) {
        if(Number.isFinite(details.cadence[key])&&details.cadence[key]>=0)cadence[key]=details.cadence[key];
      }
      clean.cadence=cadence;
    }
    if (typeof details.supported==='boolean') clean.supported=details.supported;
    if (typeof details.adaptive_eligible==='boolean') clean.adaptive_eligible=details.adaptive_eligible;
    if (['cfr','pts',null].includes(details.timeline)) clean.timeline=details.timeline;
    if (details.reason===null || typeof details.reason==='string'&&/^[a-z_]{1,40}$/.test(details.reason)) clean.reason=details.reason;
    sourceInfo={...sourceInfo,...clean};
    mediaCache.delete(autoSource.path);
    mediaCache.set(autoSource.path,sourceInfo);
    if(mediaCache.size>12)mediaCache.delete(mediaCache.keys().next().value);
  }

  function captureMedia() {
    if (!autoSource||loaded||transition||playerShutDown||sourceInfo?.fps||
        autoSource.metadataAttempts>=2||!matches(autoSource.path))return;
    autoSource.metadataAttempts++;
    let codec;
    try { codec=mpv.getString('video-format'); } catch (_) {}
    rememberMedia({fps:readNumberSafe('container-fps'),width:readNumberSafe('width'),
      height:readNumberSafe('height'),codec});
  }

  function maybeAutoStart() {
    if (!autoSource || !autoSource.resumeChecked || resumePending || autoSource.attempted || operation || transition || loaded || native || checking || drainingSession ||
        iina.preferences.get('auto_start_60fps') === false) return;
    const source = capture();
    if (!source || source.path !== autoSource.path || source.pos >= Math.min(source.duration - 0.25, autoSource.endLimit)) return;
    autoSource.attempted = true;
    startPlayback();
  }

  function metricScope() {
    if (transition) return null;
    if (loaded && matches(loaded.url)) return 'motion';
    if (native?.confirmed && matches(native.path)) return 'motion';
    return capture() ? 'original' : null;
  }

  function preparedVideoSeconds(source) {
    if (!source || !native?.confirmed || selectedVideoID()!==native.window.track) return null;
    if (native.indexed) return native.indexed.runway;
    return Math.max(0,Math.round((native.window.until_s-source.pos)*1000)/1000);
  }

  function readOutputRate() {
    const rate=readMpvValue('estimated-vf-fps');
    return Number.isFinite(rate) && rate>0 ? rate : null;
  }

  function refreshOutputReading() {
    outputReading = fileReady && !transition ?
      {url:currentURL(),track:selectedVideoID(),fps:readOutputRate()} : null;
  }

  function recordOutputSample(now) {
    if (transition || (now>=lastOutputSample && now-lastOutputSample<1000)) return;
    const scope=metricScope();
    if (!scope) return;
    if (now<lastOutputSample) outputSamples.length=0;
    lastOutputSample=now;
    const sample={at:now,scope,track:selectedVideoID(),reconfigs:outputReconfigurations,seeks:outputSeekEvents,generation:native?.epoch,
      prepared_s:scope==='motion'&&native ? preparedVideoSeconds(capture()) : null};
    for (const [key,prop] of [
      ['estimated_fps','estimated-vf-fps'],['display_fps','display-fps'],['vsync_fps','estimated-display-fps'],
      ['vo_drops','frame-drop-count'],['decoder_drops','decoder-frame-drop-count'],['vo_delayed','vo-delayed-frame-count'],
      ['mistimed','mistimed-frame-count'],['avsync_s','avsync'],['av_correction_s','total-avsync-change'],
      ['audio_speed_correction','audio-speed-correction'],['video_speed_correction','video-speed-correction'],
      ['cache_wait','paused-for-cache'],['paused','pause'],['seeking','seeking'],['display_sync_active','display-sync-active'],
      ['hwdec','hwdec-current'],['codec','video-format'],['vo','current-vo'],['sync','video-sync']]) {
      const value=readMpvValue(prop);
      if (value!==null) sample[key]=value;
    }
    const prior=outputSamples.at(-1);
    if (prior && prior.track===sample.track && prior.scope===scope && prior.reconfigs===sample.reconfigs &&
        prior.seeks===sample.seeks && prior.generation===sample.generation) {
      for (const key of ['vo_drops','decoder_drops']) {
        if (Number.isFinite(sample[key]) && Number.isFinite(prior[key]) && sample[key]>=prior[key]) {
          sample[key+'_delta']=sample[key]-prior[key];
        }
      }
    }
    outputSamples.push(sample);
    while (outputSamples.length>120 || outputSamples[0].at<now-180000) outputSamples.shift();
  }

  function outputTimeline() {
    const first=outputSamples[0]?.at;
    return outputSamples.map(({at,...sample})=>{
      for (const [key,value] of Object.entries(sample)) {
        if (Number.isFinite(value) && !Number.isInteger(value)) sample[key]=Math.round(value*10000)/10000;
      }
      return {...sample,at_ms:at-first};
    });
  }

  function initializePerformanceMode() {
    // Retain the old key for installations that still use supply preferences.
    if (iina.preferences.get('performance_mode')==null) {
      iina.preferences.set('performance_mode','normal');
      iina.preferences.sync();
    }
  }

  function performanceMode() {
    return iina.preferences.get('performance_mode')==='high' ? 'high' : 'normal';
  }

  function performanceAvailable() {
    return engineState==='ready' && bridgeRevision===BRIDGE_REVISION;
  }

  function playbackMode() {
    return bridgeRevision===BRIDGE_REVISION ? 'fast' : 'legacy';
  }

  function appliedPlaybackMode() {
    return native?.mode || (loaded ? 'legacy' : null);
  }

  function publish() {
    if (!viewReady || playerShutDown) return;
    try {
      const source = !loaded && capture();
      const busy = !!transition || !!(operation && operation.kind === 'start');
      const coldSeek=phase==='playing' && !!loaded && !transition &&
        (metrics.cache_wait===true || !!seekStarted && seekStarted.cacheHit!==true);
      const scheduledMode=loaded?.adaptive && !coldSeek && adaptiveFrame?.index===Math.floor(loaded.last.pos/2)
        ? adaptiveFrame.mode : null;
      const status=coldSeek ? 'seek_preparing' : loaded?.adaptive && phase==='playing' ?
        ({native:'source_rate',motion:'playing'})[scheduledMode] || 'adaptive_active' : phase;
      const scope=metricScope();
      const outputFPS=fileReady && !transition && outputReading && outputReading.url===currentURL() &&
        outputReading.track===selectedVideoID() ? outputReading.fps : null;
      const want=requested();
      if (want!==previousIntent) {previousIntent=want;intentRevision++;}
      const restoring=!!(native?.stopping || operation?.kind==='stop' || operation?.cancelled || drainingSession && !want && phase==='idle');
      const actual=!!(native?.confirmed && native.window && matches(native.path) &&
        selectedVideoID()===native.window.track && readNumberSafe('estimated-vf-fps')>=54) ||
        !!(loaded && scope==='motion' && outputFPS>=54);
      const state18=restoring ? 'restoring' : foreign && !want ? 'in_use' :
        want ? (native?.indexed?.tail ? 'tail' : actual ? 'playing' : nativeMetrics?.switches>0 && native ? (native.window && selectedVideoID()!==native.originalTrack ? (native.seekAt!=null?'seek_preparing':'switching') : 'retrying') : 'preparing') :
        (['playing','preparing','switching'].includes(status)?'idle':status);
      sidebar.postMessage('state', {
        generation:mediaGeneration,revision:++viewRevision,intentRevision,
        requested:want,actual,restoring,state18,
        version: VERSION, status,
        detail: coldSeek ? '탐색 위치의 영상과 오디오를 준비하고 있습니다.' :
          scheduledMode==='native' ? '원본 프레임률로 먼저 재생합니다. 보간이 준비된 후속 구간은 60fps로 이어집니다.' :
          scheduledMode==='motion' ? 'MVTools로 보간한 구간을 재생하고 있습니다.' : detail,
        localStream:!!loaded || phase==='switching', originalFirst:!!native, installed, compatible,
        position: loaded ? loaded.last.pos : source ? source.pos : null,
        duration: loaded ? loaded.original.duration : source ? source.duration : null,
        media:sourceInfo, outputFPS, adaptive:loaded?.adaptive===true,
        metricScope:scope, cacheSeconds:scope?metrics.cache_s:null,
        preparedVideoSeconds:scope==='motion'&&native?preparedVideoSeconds(source):null,
        drops:scope?metrics.drops:null,
        decoderDrops:scope?metrics.decoder_drops:null,
        displayFPS:metrics.display_fps, bridgeRevision:bridgeRevision===BRIDGE_REVISION ? ENGINE_DISPLAY_VERSION : bridgeRevision, reportState, reportReady:!!reportPath,
        engineState, releaseState, linkError, checking,
        canReport:!reporting, shortcutStatus,
        autoStart:iina.preferences.get('auto_start_60fps')!==false,
        performanceMode:performanceMode(), performanceAvailable:performanceAvailable(),
        activePerformanceMode:native?.performance ?? (loaded?'legacy':null),
        videoSupply:native?.indexed ? (native.confirmed?'indexed_matroska':'original') :
          native ? 'bounded_windows' : loaded ? 'hls' : null,
        shortcutLabel:configuredShortcutLabel(),
        active: !!loaded || !!native, busy, canStart: installed && compatible && !foreign && !drainingSession && !busy && !resumePending && !native && !!source,
        canChoose: installed && compatible && !foreign && !drainingSession && !busy && !loaded && !native,
        canStop: !!loaded || !!native || !!(operation && operation.kind === 'start')
      });
    } catch (_) {}
  }

  function python() {
    return ['/opt/homebrew/bin/python3','/usr/local/bin/python3','/usr/bin/python3'].find(p => utils.fileInPath(p));
  }

  async function command(kind, args = []) {
    const helper = utils.resolvePath(HELPER);
    if (!utils.fileInPath(helper)) throw Error('bridge_not_installed');
    const executable = python();
    if (!executable) throw Error('python_missing');
    // Isolated interpreter, then explicitly add the installed runtime directory.
    const bootstrap = 'import os,runpy,sys; p=sys.argv.pop(1); sys.path.insert(0,os.path.dirname(p)); runpy.run_path(p,run_name="__main__")';
    const result = await utils.exec(executable, ['-I','-c',bootstrap,helper,kind,...args]);
    let answer;
    try { answer = JSON.parse(result.stdout); } catch (_) { throw Error('bridge_response_invalid'); }
    if (!answer || typeof answer !== 'object') throw Error('bridge_response_invalid');
    if (!answer.ok || result.status !== 0) {
      const code = String(answer.error || 'bridge_error');
      const error=Error(/^[a-z0-9_:]+$/.test(code) ? code : 'bridge_error');
      error.media=answer.media;
      error.stage=answer.stage;
      throw error;
    }
    if (answer.version !== BRIDGE) {
      const error = Error('bridge_version_mismatch');
      error.revision = answer.revision;
      throw error;
    }
    return answer;
  }

  function failure(error) {
    const code = String(error && error.message || '').split(':').pop();
    if (Object.hasOwn(TIMELINE_ERRORS,code)) return TIMELINE_ERRORS[code];
    return ({
      bridge_not_installed: '보조 엔진을 설치해 주세요.',
      bridge_version_mismatch: '플러그인과 보조 엔진 버전이 다릅니다. 같은 배포본으로 업데이트해 주세요.',
      python_missing: 'Python 3 실행 파일을 찾지 못했습니다.',
      bridge_incomplete: '보조 엔진 파일 일부가 빠져 있습니다. 설치 파일을 다시 실행해 주세요.',
      bridge_response_invalid: '보조 엔진 연결 응답을 읽지 못했습니다. 설치 파일을 다시 실행해 주세요.',
      vsscript_python_config: 'VapourSynth의 Python 실행 환경을 준비하지 못했습니다.',
      python_dependency: 'VapourSynth의 Python 모듈을 불러오지 못했습니다.',
      ffms2_plugin: 'FFMS2 플러그인을 불러오지 못했습니다.',
      mvtools_encoding: 'MVTools 영상 조각 생성에 실패했습니다.',
      another_session_running: '다른 창에서 IINA-Motion을 사용 중입니다.',
      source_file_unavailable: '보조 엔진에서 원본 파일을 열 수 없습니다.',
      unsupported_media: '이 영상의 코덱, 해상도 또는 오디오를 보간할 수 없습니다.',
      unsupported_tracks: '현재 영상·음성 트랙 구성이나 픽셀 형식을 지원하지 않습니다.',
      unsupported_fps: (sourceInfo?.fps ? '원본 ' + Number(sourceInfo.fps.toFixed(3)) + ' fps · ' : '') +
        '45 fps 이상의 일정한 프레임률은 원본으로 재생합니다.',
      unsupported_codec: 'H.264, HEVC 또는 지원 조건의 AV1·VP9 영상이 필요합니다.',
      unsupported_pixel_format: sourceInfo?.codec==='av1'
        ? 'AV1 보간은 BT.709 제한 범위의 8비트 SDR 4:2:0 영상을 지원합니다.'
        : '지원하지 않는 비트 심도, 픽셀 형식 또는 색 범위입니다. 원본으로 재생합니다.',
      unsupported_hdr: '이 HDR 형식은 보간을 지원하지 않아 원본으로 재생합니다.',
      unsupported_performance: '60fps 보간 준비가 재생 속도를 따라가지 못해 원본으로 재생합니다.',
      unsupported_resolution: '원본의 픽셀 수 또는 영상 크기가 보간 지원 범위를 벗어났습니다. 원본으로 재생합니다.',
      missing_audio: '보간에 사용할 내장 음성 트랙이 없습니다.',
      audio_selection_unavailable: '선택한 내장 음성 트랙을 확인할 수 없습니다. 다른 음성 트랙을 선택한 뒤 다시 시도해 주세요.',
      audio_selection_changed: '준비 중 음성 트랙이 바뀌었습니다. 60fps를 다시 켜 주세요.',
      subtitle_unavailable: '선택한 자막을 보간 재생에 연결할 수 없습니다.',
      unsupported_cadence: sourceInfo?.cadence?.status==='variable'
        ? '영상의 프레임 간격이 서로 달라 원본으로 계속 재생합니다.'
        : '영상의 프레임 간격이 일정한지 확인하지 못해 원본으로 계속 재생합니다.',
      unsupported_duration: '2초 이상 12시간 이하의 영상만 지원합니다.',
      unsupported_position: '보간할 수 있는 위치로 조금 앞쪽으로 이동해 주세요.',
      loopback_unavailable: '보조 엔진에서 Mac의 로컬 재생 포트를 열지 못했습니다.',
      stream_load_failed: 'IINA에서 보간 영상을 시작하지 못했습니다.',
      startup_target_moved: '현재 위치의 영상과 오디오를 제때 준비하지 못해 원본을 이어서 재생합니다.',
      backend_startup_timeout_requested_stop: '첫 영상과 오디오 준비 시간이 초과됐습니다.'
    })[code] || '보간 스트림을 준비할 수 없습니다.';
  }

  function cleanRevision(value) {
    return typeof value==='string' && /^2W\.\d{1,3}$/.test(value) ? value : '';
  }

  function needsInstallation() {
    return engineState!=='checking' && engineState!=='ready';
  }

  async function checkRelease(retry=false) {
    if(!viewReady || playerShutDown || !needsInstallation() ||
       releaseState==='checking' || (!retry && releaseState!=='unchecked')) return;
    releaseState='checking';
    releasePage='';
    publish();
    try {
      const reply=await http.get(RELEASE_API,{headers:{Accept:'application/vnd.github+json'}});
      const release=reply.statusCode===200 && typeof reply.data==='string' ? JSON.parse(reply.data) : reply.data;
      const page=PROJECT_URL+'/releases/tag/'+RELEASE_TAG;
      const prefix=PROJECT_URL+'/releases/download/'+RELEASE_TAG+'/';
      if(reply.statusCode===404) {
        releaseState='unpublished';
      } else if(reply.statusCode!==200 || !release || !Array.isArray(release.assets)) {
        releaseState='unavailable';
      } else if(release.tag_name===RELEASE_TAG && release.draft===false && release.published_at &&
        release.html_url===page && release.assets.some(asset=>asset && asset.name===INSTALLER_ASSET &&
          asset.state==='uploaded' && Number.isSafeInteger(asset.size) && asset.size>0 &&
          asset.browser_download_url===prefix+INSTALLER_ASSET)) {
        releasePage=release.html_url;
        releaseState='available';
      } else {
        releaseState='unpublished';
      }
    } catch(error) {
      releaseState=error?.statusCode===404?'unpublished':'unavailable';
    }
    publish();
  }

  async function refresh(manual=false) {
    if (playerShutDown || checking || operation || transition) return;
    checking = true;
    if(manual)publish();
    try {
      const data = await command('status');
      if (playerShutDown || operation || transition) return;
      if (typeof data.installed!=='boolean' ||
          !['not_running','starting','running','stopping'].includes(data.status)) throw Error('bridge_response_invalid');
      if (!data.installed) throw Error('bridge_incomplete');
      const recovered = !installed || !compatible;
      installed = true;
      bridgeRevision = cleanRevision(data.revision);
      indexedAvailable = data.indexed_video===true;
      if (bridgeRevision===BRIDGE_REVISION &&
          ['experiment2u_integrated.py','bridge_long_audio.py','bridge_video_windows.py','bridge_indexed_video.py','motion_diagnostics.py','source_cadence.py','frame_timeline.py'].some(
            name=>!utils.fileInPath(utils.resolvePath(RUNTIME+name)))) throw Error('bridge_incomplete');
      compatible = true;
      engineState = bridgeRevision===BRIDGE_REVISION ? 'ready' : 'outdated';
      if (performanceAvailable()) initializePerformanceMode();
      engineError = null;
      bridgeProblem = '';
      if (drainingSession && (data.status === 'not_running' || data.session !== drainingSession)) drainingSession = null;
      const owner=loaded || native;
      foreign = data.status !== 'not_running' && data.session !== drainingSession && (!owner || data.session !== owner.id);
      const keepDisplayFallback = !foreign && phase==='source_rate' && lastError==='display_sync_unstable';
      if (loaded && (data.session !== loaded.id || data.status !== 'running')) {
        await stopPlayback('보조 엔진이 재생 중에 종료됐습니다.');
      } else if (native && (data.session !== native.id || data.status !== 'running')) {
        scheduleNativeDisconnect();
      } else if (!owner && !keepDisplayFallback && phase!=='finished' &&
                 (recovered || (phase !== 'failed' && phase !== 'unsupported'))) {
        update(foreign ? 'in_use' : 'idle', foreign ? '다른 창에서 보간을 사용 중입니다.' :
          installed ? '원본 재생 중 60fps 보간을 켤 수 있습니다.' : '보조 엔진을 설치해 주세요.');
      }
    } catch (error) {
      if (playerShutDown || operation || transition) return;
      engineError=['bridge_not_installed','bridge_incomplete','bridge_version_mismatch','python_missing',
                   'bridge_response_invalid'].includes(error.message) ? error.message : 'bridge_error';
      installed = engineError !== 'bridge_not_installed';
      compatible = false;
      bridgeRevision = cleanRevision(error.revision);
      engineState = ({bridge_not_installed:'missing',bridge_version_mismatch:'mismatch',
                      python_missing:'dependency'})[engineError] || 'damaged';
      drainingSession = null;
      bridgeProblem = failure(error);
      if (loaded) await stopPlayback('보조 엔진 연결이 끊겼습니다.');
      else if (native) scheduleNativeDisconnect();
      else update('failed', bridgeProblem);
    } finally {
      checking = false;
      maybeAutoStart();
      publish();
      checkRelease(manual);
    }
  }

  function makeID() {
    const part = () => Math.floor(Math.random() * 0x100000000).toString(16).padStart(8,'0');
    return part() + part() + part();
  }

  async function stopBridge(id) {
    try {
      const reply = await command('stop', ['--session',id]);
      if (reply.status === 'stop_requested') drainingSession = id;
      return true;
    }
    catch (_) { return false; }
  }

  function matches(url) {
    return sameMedia(currentURL(), url);
  }

  function restoreAudio(id) {
    try {
      if (id === 0 || core.audio.tracks.some(track => track.id === id)) core.audio.id = id;
    } catch (_) {}
  }

  function selectedAudioStream(id) {
    if (id === 0) return -1;
    if (id === null) return null;
    const tracks = mpv.getNative('track-list');
    const track = Array.isArray(tracks) && tracks.find(item => item.type === 'audio' && item.id === id);
    if (track && track.external) throw Error('audio_selection_unavailable');
    return track && trackIndex(track['ff-index']) ? track['ff-index'] : null;
  }

  function subtitleTracks() {
    const tracks = mpv.getNative('track-list');
    return Array.isArray(tracks) ? tracks.filter(track => track.type === 'sub') : [];
  }

  function externalSubtitlePath(track) {
    return track.external ? localPath(track['external-filename']) : null;
  }

  function trackIndex(value) {
    return Number.isInteger(value) && value >= 0;
  }

  function captureSubtitles(source) {
    const tracks = subtitleTracks();
    const slots = SUBTITLE_SLOTS.map(({key, visibility}) => {
      const id = trackID('subtitle', key);
      const visible = readFlagSafe(visibility);
      if (!(id > 0)) return {visible};
      const track = tracks.find(item => item.id === id);
      const file = track && (track.external ? externalSubtitlePath(track) : source);
      if (!file) throw Error('subtitle_unavailable');
      return {visible, file, index:track['ff-index'], demuxID:track['src-id']};
    });
    return {source, slots, embedded:tracks.some(track => !track.external)};
  }

  function applySubtitles(selection, stream) {
    const files = new Set(selection.slots.map(slot => slot.file).filter(file => file && file !== selection.source));
    if (stream && (selection.embedded || selection.slots.some(slot => slot.file === selection.source))) files.add(selection.source);
    const existing = subtitleTracks();
    for (const file of files) {
      if (!existing.some(track => sameMedia(externalSubtitlePath(track), file))) mpv.command('sub-add',[file,'auto']);
    }
    const tracks = subtitleTracks();
    const ids = selection.slots.map(slot => {
      if (!slot.file) return 'no';
      const candidates = tracks.filter(track => !stream && slot.file === selection.source ? !track.external :
        sameMedia(externalSubtitlePath(track), slot.file));
      const match = candidates.find(track => trackIndex(slot.index) && track['ff-index'] === slot.index) ||
        candidates.find(track => trackIndex(slot.demuxID) && track['src-id'] === slot.demuxID);
      const single = candidates.length === 1 ? candidates[0] : null;
      if (!match && single && !(trackIndex(slot.index) && trackIndex(single['ff-index'])) &&
          !(trackIndex(slot.demuxID) && trackIndex(single['src-id']))) return String(single.id);
      if (!match) throw Error('subtitle_unavailable');
      return String(match.id);
    });
    mpv.command('set',['secondary-sid','no']);
    SUBTITLE_SLOTS.forEach(({property,visibility}, index) => {
      mpv.command('set',[property,ids[index]]);
      const visible = selection.slots[index].visible;
      if (visible !== null) mpv.command('set',[visibility,visible ? 'yes' : 'no']);
    });
  }

  function loadMedia(url, desired, {replace = false, original = null, beforeResume = null,
    confirmRestart = false, bridgeReadyAt = null, recovering = false} = {}) {
    if (playerShutDown) return Promise.reject(Error('player_closed'));
    if (replace && !fileReady && !recovering) return Promise.reject(Error('player_closed'));
    return new Promise((resolve, reject) => {
      const directStart = replace && (PRIVATE_STREAM.test(url) || !!original);
      const pending = {url, from:currentURL(), desired, original, beforeResume, resolve, reject,
        directStart, confirmRestart:confirmRestart || !!original, bridgeReadyAt, began:Date.now(),
        loaded:false, hostLoaded:false, applied:false, restarted:false};
      transition = pending;
      pending.timeout = setTimeout(() => finishLoad(pending, Error('load_timeout')), 20000);
      try {
        if (replace && !original) {
          // Opening a network URL through IINA would show a separate loading window.
          let options = directStart ? 'pause=yes,start=' + desired.pos.toFixed(3) : 'pause=yes';
          if (PRIVATE_STREAM.test(url) && url.endsWith('/entry.m3u8')) options+=',demuxer-lavf-o-append=prefer_x_start=1';
          mpv.command('loadfile',[url,'replace','-1',options]);
        } else {
          // The local IINA opener resets the native network buffering indicator.
          // The on_preloaded hook supplies the original position before decoding.
          core.open(url);
        }
      } catch (error) { finishLoad(pending, error); }
    });
  }

  function finishLoad(pending, error) {
    if (transition !== pending) return;
    transition = null;
    clearTimeout(pending.timeout);
    if (error) pending.reject(error);
    else {
      if (viewReady && !playerShutDown) refreshOutputReading();
      pending.resolve();
    }
  }

  function applyLoaded(pending) {
    if (playerShutDown || !fileReady || transition !== pending || !pending.loaded || !matches(pending.url)) return;
    if (operation?.kind==='start' && operation.cancelled && pending.url===operation.stream?.url) {
      finishLoad(pending,Error('cancelled'));
      return;
    }
    try {
      const desired = pending.desired;
      // The file-loaded event can arrive while mpv is still seeking to start=.
      // Let that seek finish before restoring tracks or requesting a correction.
      if ((pending.directStart && readFlagSafe('seeking')) ||
          (pending.confirmRestart && !pending.restarted) ||
          ((pending.original || desired.paused) && !pending.hostLoaded)) return;
      const currentPosition = () => (pending.directStart ? readNumberSafe('time-pos') : null) ?? playerPosition(-1);
      if (!pending.applied) {
        pending.applied = true;
        core.pause();
        core.setSpeed(desired.speed);
        if (pending.original) restoreAudio(pending.original.audioID);
        else if (desired.audioID === 0) restoreAudio(0);
        if (desired.subtitles) applySubtitles(desired.subtitles, !pending.original);
        if (Math.abs(currentPosition() - desired.pos) > 0.15) {
          if (pending.directStart) log('stream start position correction');
          pending.restarted=false;
          mpv.command('seek',[String(desired.pos),'absolute+exact']);
          return;
        }
      }
      const position = currentPosition();
      if (readFlagSafe('seeking') || Math.abs(position - desired.pos) > 0.8) return;
      if (pending.beforeResume) pending.beforeResume();
      if (desired.paused) core.pause();
      else core.resume();
      if (PRIVATE_STREAM.test(pending.url)) log('stream loaded at current position in ' + (Date.now() - pending.began) + 'ms');
      finishLoad(pending);
    } catch (error) { finishLoad(pending, error); }
  }

  const preparationStages = {
    engine:['engine_preparing','보간 엔진을 준비하고 있습니다. 원본은 계속 재생됩니다.'],
    source:['source_analyzing','원본 영상의 형식과 프레임 속도를 확인하고 있습니다.'],
    first_av:['first_av','현재 위치의 첫 영상과 오디오를 만들고 있습니다.']
  };

  function showPreparation(stage) {
    if(preparationStages[stage]) update(...preparationStages[stage]);
  }

  function monitorPreparation(request) {
    if(operation!==request || request.cancelled || request.engineReady || playerShutDown) return;
    try {
      const path=utils.resolvePath(BRIDGE_HOME+'sessions/'+request.id+'/progress.json');
      const data=JSON.parse(iina.file.read(path));
      showPreparation(data.stage);
    } catch (_) {}
    setTimeout(()=>monitorPreparation(request),400);
  }

  function preparationCoverage(value,duration) {
    return value && Number.isFinite(value.from_s) && Number.isFinite(value.until_s) &&
      value.from_s>=0 && value.until_s>value.from_s && value.until_s<=duration+0.001 &&
      Number.isFinite(value.av_delta_s) && Math.abs(value.av_delta_s)<=0.065;
  }

  async function latestPreparedPosition(request,data,original) {
    let prepared=data.prepared;
    let lastCost=(Date.now()-request.began)/1000;
    const url=data.url.replace(/master\.m3u8$/,'motion-prepare');
    for(let attempt=0;attempt<=2;attempt++) {
      // An interval prepared ahead of a playing source can still be reached
      // naturally. Give the source a bounded wait without pausing or rewinding.
      const limit=Date.now()+4500;
      while(true) {
        if(request.cancelled || playerShutDown || !matches(request.initialURL)) throw Error('cancelled');
        const now=capture();
        if(!now || now.pos>=data.duration_s-0.1) throw Error('unsupported_position');
        if(now.audioID!==original.audioID) throw Error('audio_selection_changed');
        const seeking=readFlagSafe('seeking')===true;
        const end=prepared.until_s-(now.paused ? 0 : 0.1);
        if(!seeking && now.pos>=prepared.from_s && now.pos<end) return now;
        if(Date.now()>=limit || !seeking && (now.paused || now.pos>=prepared.from_s)) break;
        if(!seeking && prepared.from_s-now.pos>Math.max(0.5,now.speed*4)) break;
        await new Promise(resolve=>setTimeout(resolve,80));
      }
      if(attempt===2) break;
      const now=capture();
      if(!now || readFlagSafe('seeking')) break;
      const correction=now.paused ? 0 : Math.min(6,Math.max(.15,lastCost)*now.speed);
      const target=Math.max(0,Math.min(data.duration_s-0.15,now.pos+correction));
      showPreparation('first_av');
      const began=Date.now();
      const reply=await http.get(url+'?pos='+target.toFixed(3),{});
      prepared=reply.statusCode===200 && typeof reply.data==='string' ? JSON.parse(reply.data) : reply.data;
      if(reply.statusCode!==200 || !preparationCoverage(prepared,data.duration_s)) throw Error('startup_target_moved');
      lastCost=(Date.now()-began)/1000;
      startupTiming.retarget_count=(startupTiming.retarget_count||0)+1;
    }
    throw Error('startup_target_moved');
  }

  const NATIVE_POLL_MS=180;
  const NATIVE_TAIL_S=1;

  function recordNativeEvent(kind) {
    if (!native || !nativeMetrics) return;
    const events=nativeMetrics.events;
    const elapsed=Math.max(events.at(-1)?.[1] || 0,Date.now()-native.began);
    events.push([kind,elapsed]);
    if (events.length>48) events.shift();
  }

  function removeNativeVideo(track) {
    recordNativeEvent('remove_begin');
    mpv.command('video-remove',[String(track)]);
    recordNativeEvent('remove_return');
  }

  function nativeAdmission(session, now) {
    const previous=session.stabilitySample;
    const time=Date.now();
    const drops=readNumberSafe('frame-drop-count');
    session.stabilitySample={position:now.pos,time,drops,speed:now.speed};
    if (now.paused) {
      session.healthySamples=0;
      return 'paused';
    }
    const seconds=previous && (time-previous.time)/1000;
    const progress=previous && now.pos-previous.position;
    if (!previous || seconds<=0 || seconds>.75 || now.speed!==previous.speed ||
        progress<seconds*now.speed*.4 || progress>seconds*now.speed*1.8+.05 ||
        drops!==null && previous.drops!==null && drops>previous.drops ||
        readFlagSafe('vo-configured')===false) {
      session.healthySamples=0;
    } else {
      session.healthySamples++;
    }
    return session.healthySamples < session.requiredSamples ? 'source_stabilizing' : null;
  }

  function resetNativeAdmission(session, samples) {
    session.stabilitySample=null;
    session.healthySamples=0;
    session.requiredSamples=samples;
  }

  function selectedVideoID() { return readNumberSafe('vid'); }

  const WATCH_LATER_VIDEO='file-local-options/watch-later-options';
  const REBASE_EXTERNAL='file-local-options/rebase-start-time';
  const FAST_VIDEO_SYNC='file-local-options/video-sync';

  function fixed60Display(display) {
    return Number.isFinite(display) &&
      (Math.abs(display-60)<=.025 || Math.abs(display-60000/1001)<=.025);
  }

  function fastVideoSyncEligible(session, speed) {
    if (speed!==1 || readMpvValue('current-vo')!=='libmpv') return false;
    const display=readMpvValue('display-fps');
    return session.fixed60 ? fixed60Display(display) :
      Number.isFinite(display) && Math.abs(display-120)<=.6;
  }

  function applyFastVideoSync(session, speed) {
    release20(clock20,'reentry');
    if (session.mode!=='fast' || session.fastVideoSync || !fastVideoSyncEligible(session,speed) ||
        mpv.getString(FAST_VIDEO_SYNC)!=='audio') return false;
    mpv.set(FAST_VIDEO_SYNC,'display-resample');
    session.fastVideoSync=mpv.getString(FAST_VIDEO_SYNC)==='display-resample';
    return session.fastVideoSync;
  }

  function restoreFastVideoSync(session) {
    if (!session.fastVideoSync) return;
    // mpv restores file-local options itself at the end of the file.
    if (fileReady && !playerShutDown && matches(session.path) &&
        mpv.getString(FAST_VIDEO_SYNC)==='display-resample') mpv.set(FAST_VIDEO_SYNC,'audio');
    session.fastVideoSync=false;
    session.fastDisplaySample=null;
  }

  function fastDisplaySyncUnstable(session) {
    const track=session.window.track;
    const previous=session.fastDisplaySample;
    const nominal=readNumberSafe('display-fps');
    const observed=readNumberSafe('estimated-display-fps');
    const drops=readNumberSafe('frame-drop-count');
    // IINA can retain the previous nominal rate after a display mode change.
    // Require a measured mismatch and increasing drops on the same track.
    const mismatch=nominal>0 && observed>0 &&
      (observed<nominal*.95 || session.fixed60 && observed>nominal*1.05);
    const struggling=previous?.track===track && previous.drops!==null && drops!==null &&
      drops-previous.drops>=2;
    const count=mismatch && struggling ? previous.count+1 : 0;
    session.fastDisplaySample={track,drops,count};
    return count>=2;
  }

  function addTimedVideo(file) {
    // mpv normally rebases each external demuxer independently. Its first
    // packet is already on the original clock, so keep that clock on attach.
    // Restore the original player's option before any track selection.
    if (mpv.getString(REBASE_EXTERNAL)!=='yes') return false;
    mpv.set(REBASE_EXTERNAL,'no');
    try {
      if (mpv.getString(REBASE_EXTERNAL)!=='no') return false;
      mpv.command('video-add',[file,'auto','IINA-Motion · 60fps']);
    } finally {
      mpv.set(REBASE_EXTERNAL,'yes');
    }
    return mpv.getString(REBASE_EXTERNAL)==='yes';
  }

  function protectResumeTrack(session) {
    if (session.watchLater) return true;
    const current=mpv.getString(WATCH_LATER_VIDEO);
    if (typeof current!=='string') return false;
    const names=current.split(',');
    if (!names.includes('vid')) return true;
    const safe=names.filter(name=>name!=='vid').join(',');
    mpv.set(WATCH_LATER_VIDEO,safe);
    if (mpv.getString(WATCH_LATER_VIDEO)!==safe) return false;
    session.watchLater={current,safe};
    return true;
  }

  function restoreResumeTrack(session) {
    if (!session.watchLater || playerShutDown || !fileReady || !matches(session.path)) return;
    if (mpv.getString(WATCH_LATER_VIDEO)===session.watchLater.safe) {
      mpv.set(WATCH_LATER_VIDEO,session.watchLater.current);
    }
  }

  const INDEXED_OPTIONS=[['file-local-options/cache-secs','10'],
    ['file-local-options/demuxer-max-bytes','16777216'],
    ['file-local-options/demuxer-max-back-bytes','8388608']];

  function restoreIndexedOptions(session) {
    const options=session.indexed.options;
    session.indexed.options=[];
    if (!fileReady || playerShutDown || !matches(session.path)) return;
    for (const [key,previous,set] of options) {
      if (Number(mpv.getString(key))===Number(set)) mpv.set(key,previous);
    }
  }

  function limitIndexedOptions(session) {
    for (const [key,value] of INDEXED_OPTIONS) {
      const previous=mpv.getString(key);
      if (typeof previous!=='string') break;
      mpv.set(key,value);
      if (Number(mpv.getString(key))!==Number(value)) break;
      session.indexed.options.push([key,previous,value]);
    }
    if (session.indexed.options.length===INDEXED_OPTIONS.length) return true;
    restoreIndexedOptions(session);
    return false;
  }

  function writeIndexedCursor(session,now,seeking,completed=false) {
    const active=!!session.window && !session.indexed.retiring;
    const payload=JSON.stringify({epoch:session.epoch,position:Math.min(now.pos,session.duration-.001),
      paused:now.paused,speed:Math.min(4,Math.max(.01,now.speed)),seeking,active,completed,until:0,
      fps:readNumberSafe('estimated-vf-fps'),video: selectedVideoID(),audio:now.audioID,
      cacheWait:readFlagSafe('paused-for-cache'),drops:readNumberSafe('frame-drop-count'),
      state:session.indexed.state,confirmations:nativeMetrics.switches,
      fallback:nativeMetrics.last_fallback??null});
    if (payload!==session.cursorValue || Date.now()-(session.cursorWritten||0)>500) {
      iina.file.write(session.cursor,payload);
      session.cursorValue=payload;
      session.cursorWritten=Date.now();
    }
  }

  function indexedState(session,state) {
    const current=session.indexed;
    if (current.state===state) return;
    current.state=state;
    recordNativeEvent(state);
  }

  function indexedFallback(session,reason,now) {
    const state=session.indexed;
    const track=session.window?.track;
    if (!track || state.retiring) return;
    if (selectedVideoID()===track) {
      recordNativeEvent('original_select_begin');
      mpv.set('vid',String(session.originalTrack));
      recordNativeEvent('original_select_return');
    }
    if (selectedVideoID()===track) {
      stopNative(reason,'원본 영상 트랙을 복구하고 있습니다.');
      return;
    }
    state.retiring=Date.now();
    state.restoreReason=reason;
    session.confirmed=false;
    session.retryAt=Date.now()+(reason==='indexed_unsafe_gap'?440:1800);
    if (reason==='indexed_tail') state.tail=true;
    nativeMetrics.selected_path='original';
    indexedState(session,'indexed_restoring');
    writeIndexedCursor(session,now,false);
    update('source_rate',reason==='indexed_tail' ? '영상 끝부분은 원본으로 재생합니다.' :
      '원본 재생 중 · 연속 보간을 준비하고 있습니다.');
  }

  function attachIndexed(session,now) {
    const state=session.indexed;
    const epoch=session.epoch;
    if (selectedVideoID()!==session.originalTrack || !limitIndexedOptions(session)) {
      stopNative('switch_failed','연속 보간에 필요한 재생 상태를 적용할 수 없습니다.');
      return;
    }
    recordNativeEvent('add_begin');
    const route=state.url;
    const added=addTimedVideo(route);
    recordNativeEvent('add_return');
    const id=mpv.getNative('track-list')?.find(track=>track.type==='video' && track.external &&
      track['external-filename']===route)?.id;
    if (!added || !Number.isSafeInteger(id)) {
      if (Number.isSafeInteger(id)) removeNativeVideo(id);
      restoreIndexedOptions(session);
      stopNative('switch_failed','연속 보간 영상 트랙을 열 수 없습니다.');
      return;
    }
    const latest=capture();
    const ranFor=(Date.now()-state.attachRequested)/1000;
    if (native!==session || !latest || !matches(session.path) || session.epoch!==epoch ||
        latest.paused || readFlagSafe('seeking') || latest.pos>=session.duration-.4 ||
        Math.abs(latest.pos-now.pos)>ranFor*now.speed+.45) {
      removeNativeVideo(id);
      restoreIndexedOptions(session);
      session.retryAt=Date.now()+400;
      return;
    }
    if (!protectResumeTrack(session)) {
      removeNativeVideo(id);
      restoreIndexedOptions(session);
      stopNative('switch_failed','이어보기 보호를 적용할 수 없어 원본으로 재생합니다.');
      return;
    }
    const time=Date.now();
    session.window={track:id,began:time,position:latest.pos,until_s:session.duration};
    state.progress=null;
    state.restarted=0;
    state.base=0;
    state.initial={pos:latest.pos,at:time};
    state.seekBegan=0;
    state.failures=0;
    state.epochStartedAt=time;
    indexedState(session,'indexed_attaching');
    mpv.set('vid',String(id));
    if (selectedVideoID()!==id) {
      stopNative('switch_failed','연속 보간 트랙 선택을 확인하지 못했습니다.');
      return;
    }
    // The external demuxer loads independently. Align it once to the fresh
    // original clock. Native user seeks use the same track and run normally.
    mpv.command('seek',[String(latest.pos),'absolute+exact']);
    recordNativeEvent('indexed_align');
  }

  function indexedTick(session) {
    const now=capture();
    if (!now || !matches(session.path)) return;
    const state=session.indexed;
    const time=Date.now();
    if (readFlagSafe('eof-reached')===true && !readFlagSafe('seeking') &&
        now.pos>=state.sourceDuration-.25) {
      stopNative('completed');
      return;
    }
    const prior=state.progress;
    const seeking=readFlagSafe('seeking')===true;
    const cacheWait=readFlagSafe('paused-for-cache')===true;
    const fps=readNumberSafe('estimated-vf-fps')??0;
    const video=selectedVideoID();
    const advance=prior ? now.pos-prior.pos : 0;
    const advancing=advance>.004 && advance<Math.max(.35,now.speed*(time-prior.time)/1000*2.2);
    state.progress={pos:now.pos,time};
    session.lastPosition=now.pos;
    if (advancing) nativeMetrics[session.confirmed?'motion_s':'original_s']+=advance;
    writeIndexedCursor(session,now,seeking);
    if (state.retiring) {
      if (video===session.originalTrack && (advancing || now.paused || time-state.retiring>600)) {
        restoreNativeTrack(session,state.restoreReason);
        restoreResumeTrack(session);
        session.watchLater=null;
        state.retiring=0;
        state.progress=null;
      }
      return;
    }
    if (now.paused) {
      if (session.window) session.window.began=time;
      indexedState(session,'indexed_paused');
      return;
    }
    let status;
    try { status=JSON.parse(iina.file.read(session.folder+'indexed-status.json')); } catch (_) {}
    const same=status?.epoch===session.epoch && Array.isArray(status.ready) && Array.isArray(status.sent);
    const index=Math.floor(now.pos/2);
    if (same && (status.errors?.[index]==='unsupported_performance' ||
                 status.errors?.[index+1]==='unsupported_performance')) {
      const code='unsupported_performance';
      stopNative('engine_unavailable',failure(Error(code)),code);
      return;
    }
    if (!session.window) {
      if (state.tail && now.pos<session.duration-6) state.tail=false;
      if (seeking || cacheWait || !same || time<session.retryAt || state.tail ||
          now.pos>=session.duration-2 || !advancing) return;
      const need=Math.min(3,Math.ceil(session.duration/2)-index);
      if (need<2 || !Array.from({length:need},(_,i)=>index+i).every(i=>status.ready.includes(i))) return;
      nativeMetrics.first_ready_ms??=time-session.began;
      state.attachRequested=time;
      attachIndexed(session,now);
      return;
    }
    const ready=status?.ready??[];
    const sent=same?status.sent:[];
    if (video!==session.window.track) {
      stopNative('indexed_video_changed');
      return;
    }
    if (seeking) {
      indexedState(session,'indexed_seeking');
      if (time-(state.seekBegan||session.window.began)>4100) {
        indexedFallback(session,'indexed_seek_timeout',now);
      }
      return;
    }
    if (!session.confirmed) {
      if (fps>=54 && advancing && (state.restarted>=session.window.began ||
          readNumberSafe('container-fps')>=59)) {
        session.confirmed=true;
        nativeMetrics.switches++;
        nativeMetrics.selected_path='motion_video_track';
        nativeMetrics.last_confirmation_ms=time-session.window.began;
        recordNativeEvent('fps_confirmed');
        if (nativeMetrics.switches>1) recordNativeEvent('indexed_reapplied');
        update('playing','60fps 연속 보간 중');
      } else if (time-session.window.began>2850) {
        nativeMetrics.switch_failures++;
        if (nativeMetrics.switch_failures>=2) stopNative('switch_failed','60fps 연속 보간을 확인할 수 없습니다.');
        else indexedFallback(session,'switch_failed',now);
      }
      return;
    }
    if (fps>=54 && advancing) {
      state.failures=0;
      if (state.seekBegan && state.restarted>=state.seekBegan) state.seekBegan=0;
      indexedState(session,'indexed_active');
    } else {
      state.failures++;
      if (state.seekBegan && time-state.seekBegan<1000) {
        indexedState(session,'indexed_decoding');
        return;
      }
    }
    if (now.pos>=session.duration-.25*now.speed) {
      indexedFallback(session,'indexed_tail',now);
      return;
    }
    const error=same?(status.errors?.[index]||status.errors?.[index+1]):null;
    const hasNext=ready.includes(index+1)||sent.includes(index+1);
    state.runway=hasNext?(index+2)*2-now.pos:(index+1)*2-now.pos;
    // When the worker stops responding its cache list cannot tell us whether
    // anything else can leave the server. Only complete sends are trusted.
    // Wait until the last known delivered video is almost consumed.
    if (same && Number.isFinite(status.updated_ms) && time-status.updated_ms>1500) {
      const delivered=new Set(sent);
      let end=index;
      while (delivered.has(end+1)) end++;
      if ((end+1)*2-now.pos<=.65*now.speed) {
        indexedFallback(session,'indexed_starvation',now);
        return;
      }
    }
    if (error && (status.errors[index] || state.runway<.42*now.speed)) {
      indexedFallback(session,error==='timeline_unsafe_gap'?'indexed_unsafe_gap':'engine_unavailable',now);
      return;
    }
    // A cache miss alone is not evidence of starvation. An active decoder
    // can own frames already delivered by a retired HTTP connection.
    if (state.failures>=4 && (cacheWait || !advancing || fps<50)) {
      indexedFallback(session,'indexed_starvation',now);
    } else if (same && !hasNext && state.runway<.85*now.speed &&
        state.state!=='indexed_supply_wait') {
      indexedState(session,'indexed_supply_wait');
    }
  }

  function finishNativeAtEOF(session) {
    if (!session || native!==session || playerShutDown || !matches(session.path) ||
        readFlagSafe('eof-reached')!==true || readFlagSafe('seeking')===true) return false;
    const position=readNumberSafe('time-pos') ?? session.lastPosition;
    // The external clip can hit its own end before the original file does.
    if (!Number.isFinite(position) || position<session.duration-.25) return false;
    stopNative('completed');
    return true;
  }

  function scheduleNativeDisconnect() {
    const session=native;
    setTimeout(()=>{
      if (native===session && !playerShutDown && !finishNativeAtEOF(session)) {
        stopNative('engine_disconnected','보조 엔진 연결이 끊겨 원본으로 재생합니다.');
      }
    },0);
  }

  // Only the owner of an eligible fast-mode display override
  // may smooth the audio clock estimate while the video chain rebuilds.
  const clock20Enabled=true;
  const localClock20='file-local-options/autosync';
  let clock20=null;
  function converged20(history,x) {
    if (!Number.isFinite(x.pts)||!Number.isFinite(x.change)||!Number.isFinite(x.av)||
        !Number.isFinite(x.audio)||Math.abs(x.av)>.042||Math.abs(x.pts-x.audio)>.095) {
      history.length=0;return false;
    }
    const last=history[history.length-1];
    if (last && (x.audio<=last.audio || x.pts<=last.pts || x.pts-last.pts>.24)) history.length=0;
    history.push(x);
    while (history.length>2 && x.pts-history[1].pts>=.36) history.shift();
    const first=history[0];
    if (history.length<4 || x.pts-first.pts<.36 || Math.abs(x.change)<.008) return false;
    const values=history.map(s=>s.change);
    return Math.max(...values)-Math.min(...values)<.0035;
  }
  function release20(lease,why) {
    if (!lease || clock20!==lease) return;
    clearInterval(lease.timer);
    clock20=null;
    if (playerShutDown || !fileReady || mediaGeneration!==lease.gen || !matches(lease.path)) return;
    try {
      if (mpv.getString(localClock20)==='1000') mpv.set(localClock20,'0');
    } catch (_) {}
  }
  function begin20(session,reason) {
    if (!clock20Enabled || !session.fastVideoSync || session.indexed || !session.window ||
        !fileReady || playerShutDown || !matches(session.path) ||
        !['manual','engine_disconnected','engine_unavailable','runway_end'].includes(reason)) return;
    try {
      if (clock20 || selectedVideoID()!==session.window.track || readFlagSafe('pause')!==false ||
          readFlagSafe('seeking')!==false || !fastVideoSyncEligible(session,readNumberSafe('speed')) ||
          mpv.getString(FAST_VIDEO_SYNC)!=='display-resample' || mpv.getString(localClock20)!=='0' ||
          readNumberSafe('audio-delay')!==0 || !Number.isFinite(mpv.getNumber('total-avsync-change'))) return;
      const lease={gen:mediaGeneration,path:session.path,history:[],ticks:0,original:session.originalTrack};
      clock20=lease;
      mpv.set(localClock20,'1000');
      if (mpv.getString(localClock20)!=='1000') return release20(lease,'unavailable');
      lease.timer=setInterval(()=>{
        if (clock20!==lease) return;
        try {
          if (playerShutDown || !fileReady || lease.gen!==mediaGeneration || !matches(lease.path) ||
              mpv.getString(localClock20)!=='1000' || selectedVideoID()!==lease.original ||
              mpv.getString(FAST_VIDEO_SYNC)!=='audio' || readFlagSafe('pause')!==false ||
              readFlagSafe('seeking')!==false || readNumberSafe('speed')!==1 || ++lease.ticks>=65)
            return release20(lease,'boundary');
          const x={pts:mpv.getNumber('time-pos'),audio:mpv.getNumber('audio-pts'),
            av:mpv.getNumber('avsync'),change:mpv.getNumber('total-avsync-change')};
          if (converged20(lease.history,x)) release20(lease,'settled');
        } catch (_) {release20(lease,'error');}
      },90);
    } catch (_) { release20(clock20,'setup'); }
  }

  // Only the single local source verified at startup can supply the second segment.
  function sourceTailEligible(path,id) {
    if (!path || localPath(path)!==path || !matches(path)) return false;
    try {
      const videos=mpv.getNative('track-list').filter(t=>t.type==='video');
      return videos.length===1 && videos[0].id===id && !videos[0].external &&
        !videos[0].albumart && !videos[0].image && readNumberSafe('speed')===1;
    } catch (_) { return false; }
  }

  // File-local queue only for software decoding. Restore only values we own.
  const decodeQueue=[
    ['vd-queue-max-samples','5'],
    ['vd-queue-max-bytes','33554432'],
    ['vd-queue-max-secs','0.18'],
    ['vd-queue-enable','yes']
  ];
  function readQueueOption(n){return mpv.getString('file-local-options/'+n);}
  function sameQueueValue(v,n){return v===n || (n!=='yes' && v!=null && Number(v)===Number(n));}
  function releaseDecodeQueue(session){
    const saved=session.decodeQueue;
    session.decodeQueue=null;
    if(!saved || playerShutDown || !fileReady || !matches(session.path))return;
    for(const [n,value,old] of saved.slice().reverse()){
      try{ if(sameQueueValue(readQueueOption(n),value))mpv.set('file-local-options/'+n,old); }catch(_){}
    }
  }
  function enableDecodeQueue(session){
    if(session.decodeQueue || !session.sourceTail || playerShutDown || !matches(session.path))return;
    const stamp={hw:mpv.getString('hwdec'),current:mpv.getString('hwdec-current')};
    try {
      if(stamp.hw!=='no'||stamp.current!=='no'||readQueueOption('vd-queue-enable')!=='no')return;
      const old=decodeQueue.map(([n,v])=>[n,v,readQueueOption(n)]);
      if(old.some(x=>typeof x[2]!=='string' || !x[2]))return;
      session.decodeQueue=[];
      for (const [n,v,prev] of old){
        session.decodeQueue.push([n,v,prev]);
        mpv.set('file-local-options/'+n,v);
        if(!sameQueueValue(readQueueOption(n),v))throw Error(n);
      }
    } catch (_) { releaseDecodeQueue(session); }
  }

  function discardPendingTrack(session) {
    const w=session?.pendingTrack;
    if (!w) return;
    session.pendingTrack=null;
    if (!playerShutDown && fileReady && w.gen===mediaGeneration && matches(session.path) &&
        w.track!==selectedVideoID() && ownsWindow(w)) removeNativeVideo(w.track);
  }
  function restoreNativeTrack(session, reason) {
    discardPendingTrack(session);
    releaseDecodeQueue(session);
    if (session.sourceSegment) { session.window=session.sourceSegment; session.sourceSegment=null; }
    begin20(session,reason);
    restoreFastVideoSync(session);
    const window=session.window;
    if (!window) return true;
    if (fileReady && matches(session.path) && !playerShutDown &&
        (!window.sourceCut || ownsWindow(window))) {
      if (selectedVideoID()===window.track) {
        recordNativeEvent('original_select_begin');
        mpv.set('vid',String(session.originalTrack));
        recordNativeEvent('original_select_return');
        if (selectedVideoID()===window.track) {
          return false;
        }
      }
      removeNativeVideo(window.track);
    }
    if (session.indexed) restoreIndexedOptions(session);
    session.retainedSeek=null;
    session.window=null;
    session.confirmed=false;
    nativeMetrics.selected_path='original';
    nativeMetrics.last_fallback=reason;
    nativeMetrics.fallbacks++;
    nativeMetrics.fallback_reasons[reason]=(nativeMetrics.fallback_reasons[reason]||0)+1;
    return true;
  }

  // A published window is immutable. Its second EDL segment reads this same
  // local source directly. The producer need not survive until that boundary.
  let localOriginal = null;
  function completedVideo(session, reason, code) {
    const w=session.window || session.sourceSegment;
    if (native!==session || !session.qhdWindow || session.indexed || session.mode!=='fast' ||
        !w || !Number.isFinite(w.sourceCut) || !Number.isFinite(w.from_s) ||
        !Number.isFinite(w.until_s) || !Number.isFinite(session.duration) ||
        !session.sourceTail || w.epoch!==session.epoch && !session.sourceSegment ||
        w.sourceCut<=w.from_s || w.sourceCut>w.until_s-1+.0001 || w.until_s>session.duration+.001 ||
        !Number.isSafeInteger(w.track) || w.track===session.originalTrack || !w.address ||
        (session.window && !session.confirmed) || session.stopping || playerShutDown ||
        !fileReady || !matches(session.path) || !['engine_disconnected','engine_unavailable'].includes(reason) ||
        code || session.seekRestorePending || session.retainedSeek || session.repairTarget ||
        selectedVideoID()!==w.track) return false;
    if (session.exhausted) return session.exhausted.generation===mediaGeneration && ownsWindow(w);
    const pos=readNumberSafe('time-pos');
    if (pos===null || pos<w.from_s || pos>=session.duration || w.until_s-w.from_s>12.001 ||
        readFlagSafe('seeking')!==false || readFlagSafe('paused-for-cache')!==false ||
        readNumberSafe('speed')!==1 || !ownsWindow(w)) return false;
    session.exhausted={generation:mediaGeneration,track:w.track,cut:w.sourceCut,
      since:Date.now(),last:pos,reason};
    if (autoSource) autoSource.attempted=true;
    discardPendingTrack(session);
    recordNativeEvent('producer_ended');
    try { if (iina.file.exists(session.cursor)) iina.file.delete(session.cursor); } catch (_) {}
    // Do not issue additional cursor writes, jobs or startup requests.
    if (session.sourceSegment) finishCompletedVideo(session,w);
    else update('playing','준비된 보간 구간이 끝나면 원본으로 이어집니다.');
    return true;
  }
  function ownsWindow(w) {
    const tracks=mpv.getNative('track-list');
    return Array.isArray(tracks) && tracks.some(t=>t.type==='video' && t.external &&
      t.id===w.track && t['external-filename']===w.address);
  }
  function finishCompletedVideo(session,w) {
    if (native!==session) return;
    session.sourceSegment=w;
    session.window=null;
    session.confirmed=false;
    restoreFastVideoSync(session);
    recordNativeEvent('same_track_original');
    nativeMetrics.selected_path='original';
    nativeMetrics.last_fallback=session.exhausted.reason;
    const reasons=nativeMetrics.fallback_reasons;
    reasons[session.exhausted.reason]=(reasons[session.exhausted.reason]||0)+1;
    nativeMetrics.fallbacks++;
    clearInterval(session.timer);
    native=null;
    localOriginal=session;
    session.timer=setInterval(()=>observeOriginal(session),NATIVE_POLL_MS);
    update('source_rate','보간 공급이 끝나 원본으로 재생합니다.');
  }
  function releaseOriginal(session) {
    if (!session || localOriginal!==session) return true;
    if (!session.sourceSegment && session.window) {session.sourceSegment=session.window;session.window=null;}
    if (!playerShutDown && fileReady && mediaGeneration===session.exhausted.generation && matches(session.path)) {
      const w=session.sourceSegment;
      if (ownsWindow(w)) {
        if (!restoreNativeTrack(session,'source_only')) return false;
      } else releaseDecodeQueue(session);
      restoreResumeTrack(session);
    }
    clearInterval(session.timer);
    localOriginal=null;
    return true;
  }
  function playbackProgress(state,paused,pos) {
    if (!Number.isFinite(pos)) return false;
    if (paused || pos>state.last+.001) state.since=Date.now();
    state.last=pos;
    return Date.now()-state.since<450;
  }
  function observeOriginal(session) {
    if (session!==localOriginal) return;
    try {
      const p=session.exhausted;
      if (playerShutDown || !fileReady || p.generation!==mediaGeneration || !matches(session.path) ||
          selectedVideoID()!==p.track) return releaseOriginal(session);
      if (readFlagSafe('seeking') || readFlagSafe('eof-reached')) return;
      if (!session.sourceSegment || !ownsWindow(session.sourceSegment) || readNumberSafe('speed')!==1) return releaseOriginal(session);
      const pos=readNumberSafe('time-pos');
      if (pos<p.cut-.05 || readFlagSafe('paused-for-cache') ||
          !playbackProgress(p,paused(),pos)) releaseOriginal(session);
    } catch (_) {releaseOriginal(session);}
  }
  function tickCompletedVideo(session) {
    const p=session.exhausted, w=session.window;
    try {
      const pos=readNumberSafe('time-pos');
      if (!w || !fileReady || !ownsWindow(w) || readFlagSafe('eof-reached') ||
          p.generation!==mediaGeneration || !matches(session.path) ||
          selectedVideoID()!==p.track || readNumberSafe('speed')!==1 ||
          readFlagSafe('paused-for-cache') || readFlagSafe('seeking') ||
          pos<w.from_s || !playbackProgress(p,paused(),pos))
        return stopNative('source_only','원본 영상으로 복귀합니다.');
      if (paused() || pos<p.cut) return;
      // The reported fps is a rolling estimate. Check the timeline boundary,
      // forward progress and departure from 60, not an immediate exact 24.
      const rate=readNumberSafe('estimated-vf-fps');
      if (rate && rate<59 && rate>22 && pos>p.cut && ownsWindow(w))
        return finishCompletedVideo(session,w);
      if (pos>=p.cut+.35) stopNative('source_only','원본 영상으로 복귀합니다.');
    } catch (_) { stopNative('source_only','원본 영상으로 복귀합니다.'); }
  }
  function completedSeek() {
    const session=localOriginal || (native?.exhausted ? native : null);
    if (!session) return false;
    const p=session.exhausted;
    const window=session.sourceSegment || session.window;
    if(!window || !fileReady || playerShutDown || !matches(session.path) ||
        p.generation!==mediaGeneration || !ownsWindow(window)) return false;
    const pos=readNumberSafe('time-pos');
    if (pos!==null && pos>=p.cut && pos<session.duration && selectedVideoID()===p.track) {
      p.last=pos;p.since=Date.now();
      if (session===native && session.window) finishCompletedVideo(session,session.window);
    } else if (session===localOriginal) releaseOriginal(session);
    else stopNative('seek');
    return true;
  }

  async function stopNative(reason = 'manual', notice = '', code = '') {
    const session=native;
    if (!session) return;
    try { if (completedVideo(session,reason,code)) return; } catch (_) {}
    if (reason==='manual' && !session.stopping) {
      session.stopping={reason,notice,code};
      // The bridge is stopped after the original track has been restored.
      if (autoSource) autoSource.attempted=true;
      publish();
    }
    if (!restoreNativeTrack(session,reason)) {
      // Auto selection is a recovery path if the saved built-in track changed.
      mpv.set('vid','auto');
      if (!restoreNativeTrack(session,reason)) {
        session.stopping={reason,notice,code};
        update('source_rate','원본 영상 트랙을 복구하고 있습니다.');
        return;
      }
    }
    if (session.indexed) {
      restoreIndexedOptions(session);
      if (reason==='completed') {
        const point=Math.max(0,Math.min(session.duration-.001,session.lastPosition??0));
        if (!playerShutDown && fileReady) {
          try { writeIndexedCursor(session,{pos:point,paused:true,speed:1},false,true); } catch (_) {}
        } else if (!playerShutDown) {
          try { iina.file.write(session.cursor,JSON.stringify({epoch:session.epoch,position:point,
            paused:true,speed:1,seeking:false,active:false,completed:true,until:0})); } catch (_) {}
        }
      }
    }
    native=null;
    clearInterval(session.timer);
    restoreResumeTrack(session);
    if (!session.indexed || reason!=='completed') {
      try { if (iina.file.exists(session.cursor)) iina.file.delete(session.cursor); } catch (_) {}
    }
    lastError=code || (notice?reason:'');
    drainingSession=session.id;
    if (reason==='completed') {
      update('finished','원본 재생을 마쳤습니다.');
    } else if (reason==='display_sync_unstable') {
      update('source_rate',notice);
    } else {
      update(notice ? (unsupportedMedia(code)?'unsupported':'failed') : 'idle', notice || '원본 재생 중');
    }
    const generation=mediaGeneration;
    await stopBridge(session.id);
    refresh();
    if (reason==='manual') recheckNativeStop(session.id,generation,session.path);
  }

  function recheckNativeStop(id,generation,path) {
    // An immediate status read can still see the worker winding down.
    // Only the bridge may release ownership. Never replay an input.
    for (const delay of [450,1250]) {
      setTimeout(()=>{
        if (playerShutDown || !fileReady || mediaGeneration!==generation ||
            drainingSession!==id || native || loaded || operation || transition ||
            checking || foreign || !matches(path)) return;
        refresh();
      },delay);
    }
  }

  function writeNativeCursor(session, {pos,paused,speed}, seeking = false, defer = null) {
    if (pos<0 || pos>=session.duration) return;
    const cursor=JSON.stringify({
      epoch:session.epoch,position:pos,paused,speed,seeking,until:session.window?.until_s || 0,
      ...(defer ? {defer} : {})
    });
    if (session.mode==='smooth' && nativeMetrics.last_deferral!==defer) {
      if (defer) nativeMetrics.deferrals[defer]=(nativeMetrics.deferrals[defer]||0)+1;
      else if (nativeMetrics.last_deferral) nativeMetrics.admissions++;
      nativeMetrics.last_deferral=defer;
    }
    if (cursor!==session.cursorValue || Date.now()-session.cursorWritten>=1500) {
      iina.file.write(session.cursor,cursor);
      session.cursorValue=cursor;
      session.cursorWritten=Date.now();
    }
  }

  function nativeSeek() {
    discardPendingTrack(native);
    if (completedSeek()) return;
    const session=native;
    if (session?.indexed) {
      if (playerShutDown || !fileReady || !matches(session.path)) return;
      const state=session.indexed;
      if (state.initial && Date.now()-state.initial.at<650 &&
          Math.abs((readNumberSafe('time-pos')??-100)-state.initial.pos)<.12) {
        state.initial=null;
        return;
      }
      state.initial=null;
      session.epoch++;
      state.seekBegan=Date.now();
      state.progress=null;
      state.failures=0;
      nativeMetrics.seeks++;
      session.seekAt=state.seekBegan;
      const current=capture();
      if (current) writeIndexedCursor(session,current,true);
      if (current && session.confirmed && session.window && !state.retiring &&
          Math.abs(current.pos-(session.lastPosition??current.pos))>.5) {
        let before=null;
        try { before=JSON.parse(iina.file.read(session.folder+'indexed-status.json')); } catch (_) {}
        const k=Math.floor(current.pos/2);
        const warm=Array.isArray(before?.ready)&&before.ready.includes(k)&&before.ready.includes(k+1);
        if (!warm || k<(state.base||0)) indexedFallback(session,'indexed_cold_seek',current);
      }
      return;
    }
    if (!session || playerShutDown || !matches(session.path)) return;
    recordNativeEvent('seek_event');
    if (session.seekAt===null) session.seekAt=Date.now();
    else if (session.seekRestorePending) nativeMetrics.coalesced_seeks++;
    nativeMetrics.seeks++;
    if(session.sourceSegment) {
      session.window=session.sourceSegment;
      session.sourceSegment=null;
    }
    const window=session.window;
    const position=readNumberSafe('time-pos');
    if(window && session.qhdWindow && session.mode==='fast' && session.sourceTail &&
       selectedVideoID()===window.track && !session.seekRestorePending &&
       position!==null && position>window.until_s+.35 && position<session.duration) {
      session.retainedSeek=null;
      session.epoch++;
      session.published=0;
      session.seekTarget=null;
      session.seekUncertain=false;
      session.sourceSegment=window;
      session.window=null;
      session.confirmed=false;
      restoreFastVideoSync(session);
      nativeMetrics.outside_window_seeks++;
      nativeMetrics.selected_path='original';
      try { const now=capture(); if(now)writeNativeCursor(session,now,true); } catch (_) {}
      update('source_rate','탐색 후 원본 재생 · 보간 준비 중');
      return;
    }
    if (session.mode==='fast' && window && session.confirmed && !session.seekRestorePending &&
        position!==null && Math.abs(position-(session.lastPosition ?? position))>=.35 &&
        position>=window.from_s+.35 && position<window.until_s-2.5) {
      session.retainedSeek={position,at:Date.now()};
      nativeMetrics.observed_inside_window_seeks++;
      recordNativeEvent('seek_retain_begin');
      try {
        const now=capture();
        if (now) writeNativeCursor(session,now,true);
      } catch (_) {}
      return;
    }
    session.retainedSeek=null;
    session.epoch++;
    session.published=0;
    if (session.mode==='smooth') {
      const at=Date.now();
      const burst=at-(session.lastNativeSeek ?? -Infinity)<650;
      const distant=position!==null && Math.abs(position-(session.lastPosition??position))>12;
      resetNativeAdmission(session,burst ? 5 : distant ? 3 : 2);
      session.lastNativeSeek=at;
    }
    if (window) {
      // While seeking, time-pos exposes the requested target. Once mpv
      // prerolls an external track, it can move back to that file's edge.
      session.seekTarget=position!==null && position>=0 && position<session.duration &&
        (position<window.from_s || position>=window.until_s) ? position : null;
      if (session.seekTarget!==null) nativeMetrics.outside_window_seeks++;
      session.seekUncertain=session.seekTarget===null && (position===null ||
        Math.abs(position-(session.lastPosition ?? position))<.35 ||
        Math.abs(position-window.from_s)<.04 || Math.abs(position-window.until_s)<.04);
      if (session.seekUncertain) nativeMetrics.ambiguous_seeks++;
      else if (session.seekTarget===null) nativeMetrics.observed_inside_window_seeks++;
    } else if (session.seekUncertain && position!==null && session.lastPosition!==undefined &&
               Math.abs(position-session.lastPosition)>=.35) {
      // The next native seek runs with the built-in video track selected.
      session.seekUncertain=false;
    }
    if (!window && session.repairTarget===null) nativeMetrics.original_seeks++;
    scheduleNativeSeekRestore(session);
  }

  function scheduleNativeSeekRestore(session) {
    if (session.seekRestorePending) return;
    session.seekRestorePending=true;
    setTimeout(()=>{
      session.seekRestorePending=false;
      if (native!==session || playerShutDown || !matches(session.path)) return;
      try {
        const source=capture();
        if (source) writeNativeCursor(session,source,true,session.mode==='smooth' ? 'seeking' : null);
      } catch (_) {}
      if (!restoreNativeTrack(session,'seek')) {
        stopNative('switch_failed','원본 영상 트랙을 복구하고 있습니다.');
        return;
      }
      const target=session.seekTarget;
      session.seekTarget=null;
      if (target!==null && target!==undefined && matches(session.path)) {
        const actual=readNumberSafe('time-pos');
        if (actual===null || Math.abs(actual-target)>.35) {
          nativeMetrics.seek_repairs++;
          session.repairTarget={position:target,at:Date.now()};
          mpv.command('seek',[target.toFixed(3),'absolute+exact']);
        }
      }
      update('source_rate',session.seekUncertain ?
        '탐색 위치를 확인할 수 없어 원본으로 재생합니다. 다시 이동하면 보간을 준비합니다.' :
        '탐색 후 원본 재생 · 보간 준비 중');
    },0);
  }

  function recheckWindowStart(session, next, now) {
    if (!session.qhdWindow || now.paused || now.speed!==1 || !next ||
        next.epoch!==session.epoch || !Number.isSafeInteger(next.serial) ||
        next.serial<=session.published || session.recheckedSerial===next.serial ||
        !Number.isFinite(next.from_s) || !Number.isFinite(now.pos)) return;
    const wait=(next.from_s-now.pos)*1000;
    if (wait<=0 || wait>NATIVE_POLL_MS+60) return;
    // The ordinary timer can arrive several frames after the start. Re-read
    // the live cursor and status once at the boundary. Never seek to it.
    session.recheckedSerial=next.serial;
    setTimeout(()=>{
      if (native!==session || playerShutDown || !fileReady || session.stopping ||
          session.epoch!==next.epoch || session.published>=next.serial ||
          session.seekRestorePending || session.retainedSeek || !matches(session.path) ||
          readFlagSafe('pause')!==false || readFlagSafe('seeking')!==false) return;
      nativeTick(session);
    },Math.ceil(wait)+8);
  }

  function nativeTick(session) {
    if (native!==session || playerShutDown) return;
    if (session.indexed) {
      try { indexedTick(session); }
      catch (_) { stopNative('engine_unavailable','연속 보간을 계속할 수 없어 원본으로 재생합니다.'); }
      return;
    }
    if (!matches(session.path)) {
      stopNative('media_changed');
      return;
    }
    if (session.stopping) {
      const {reason,notice,code}=session.stopping;
      stopNative(reason,notice,code);
      return;
    }
    if (finishNativeAtEOF(session)) return;
    if (session.exhausted) return tickCompletedVideo(session);
    const now=capture();
    if (!now || session.seekRestorePending) return;
    if (session.fastVideoSync) {
      const nominal=readNumberSafe('display-fps');
      const target=session.fixed60 ? 60 : 120;
      // A move between 120 Hz screens may briefly report about 119.3 Hz.
      // The narrower entry test does not apply to already-owned sync.
      if (now.speed===1 && nominal>0 && Math.abs(nominal-target)>target*.05) {
        stopNative('display_sync_unstable','화면 동기가 불안정해 원본으로 재생합니다.');
        return;
      }
      if (now.speed!==1) restoreFastVideoSync(session);
    }
    if (session.retainedSeek) {
      const {position,at}=session.retainedSeek;
      const elapsed=(Date.now()-at)/1000;
      const onTarget=now.pos>=position-.20 &&
        now.pos<=position+.20+(now.paused?0:Math.max(0,elapsed)*now.speed);
      if (onTarget && selectedVideoID()===session.window.track &&
          !readFlagSafe('seeking') && !readFlagSafe('paused-for-cache')) {
        session.retainedSeek=null;
        session.seekAt=null;
        nativeMetrics.retained_seeks++;
        recordNativeEvent('seek_retain_confirmed');
      } else {
        if (elapsed<.45) return;
        session.retainedSeek=null;
        session.epoch++;
        session.published=0;
        session.seekTarget=position;
        nativeMetrics.retained_seek_fallbacks++;
        scheduleNativeSeekRestore(session);
        return;
      }
    }
    if (readFlagSafe('seeking')===true) {
      session.fastDisplaySample=null;
      try { writeNativeCursor(session,now,true,session.mode==='smooth' ? 'seeking' : null); } catch (_) {}
      return;
    }
    const cacheWait=readFlagSafe('paused-for-cache')===true;
    if (cacheWait!==Boolean(session.cacheWait)) {
      recordNativeEvent(cacheWait ? 'cache_begin' : 'cache_end');
      session.cacheWait=cacheWait;
    }
    if (cacheWait) {
      session.fastDisplaySample=null;
      if (session.mode==='smooth') {
        resetNativeAdmission(session,3);
        if (!restoreNativeTrack(session,'cache_wait')) {
          stopNative('cache_wait','재생 준비가 지연되어 원본으로 재생합니다.');
          return;
        }
        try { writeNativeCursor(session,now,false,'cache_wait'); } catch (_) {}
        if (phase!=='source_rate') update('source_rate','원본 재생 중 · 보간 준비 대기');
      } else if (session.window) stopNative('cache_wait','재생 준비가 지연되어 원본으로 재생합니다.');
      return;
    }
    const position=now.pos;
    if (session.repairTarget) {
      const {position:target,at}=session.repairTarget;
      const elapsed=(Date.now()-at)/1000;
      if (elapsed<=.75 && position>=target-.35 &&
          position<=target+.35+(now.paused?0:now.speed*elapsed)) {
        nativeMetrics.confirmed_seek_repairs++;
      }
      session.repairTarget=null;
    }
    if (session.lastPosition!==undefined && !now.paused) {
      const advance=position-session.lastPosition;
      if (advance>0 && advance<2) nativeMetrics[session.confirmed?'motion_s':'original_s']+=advance;
    }
    session.lastPosition=position;
    if (session.sourceSegment && selectedVideoID()!==session.sourceSegment.track) {
      stopNative('track_changed');
      return;
    }
    if (session.window && selectedVideoID()!==session.window.track) {
      stopNative('track_changed');
      return;
    }
    if(!now.paused && session.window && session.confirmed && session.mode==='fast' && session.qhdWindow &&
       session.sourceTail && position>=session.window.until_s-1 && selectedVideoID()===session.window.track){
      const fps=readNumberSafe('estimated-vf-fps');
      // Pin the transition to the original timeline.
      // Observe the cadence externally. The mpv fps average can span the cut.
      if(fps && fps<59 && fps>22 && position>=session.window.until_s-1) {
        session.sourceSegment=session.window;
        session.window=null;
        session.confirmed=false;
        restoreFastVideoSync(session);
        nativeMetrics.selected_path='original';
        update('source_rate','원본 재생 중');
      } else if(position>=session.window.until_s-.65) {
        stopNative('switch_failed','원본 영상 트랙을 복구하고 있습니다.');
        return;
      }
    }
    if (session.fastVideoSync && session.confirmed && session.window && !now.paused &&
        readFlagSafe('display-sync-active')===true) {
      if (fastDisplaySyncUnstable(session)) {
        stopNative('display_sync_unstable','화면 동기가 불안정해 원본으로 재생합니다.');
        return;
      }
    } else {
      session.fastDisplaySample=null;
    }
    if (session.window && (position<session.window.from_s ||
        position+Math.max(NATIVE_TAIL_S,now.speed*.5)>=session.window.until_s &&
         !(session.qhdWindow && session.confirmed && !now.paused && now.speed===1 &&
           session.sourceTail && position>=session.window.until_s-1 && position<session.window.until_s-.65))) {
      restoreNativeTrack(session,'runway_end');
      if (session.mode==='smooth') resetNativeAdmission(session,3);
      update('source_rate','원본 재생 중 · 보간 준비 중');
    }
    try {
      const deferred=session.mode==='smooth' && !session.window ? nativeAdmission(session,now) : null;
      writeNativeCursor(session,now,false,deferred);
      const status=JSON.parse(iina.file.read(session.folder+'window-status.json'));
      if (status.state==='unavailable' || status.state==='stopped') {
        const code=status.error;
        stopNative('engine_unavailable',code==='unsupported_performance' ? failure(Error(code)) :
          (TIMELINE_ERRORS[code] || '보간을 준비할 수 없어 원본으로 재생합니다.'),code);
        return;
      }
      if (status.state==='ready' && nativeMetrics.first_ready_ms===undefined) {
        nativeMetrics.first_ready_ms=Date.now()-session.began;
      }
      if (status.window && status.window.serial!==session.observedSerial) {
        session.observedSerial=status.window.serial;
        recordNativeEvent('window_seen');
      }
      if (session.window && !session.confirmed) {
        if (now.paused) {
          session.window.confirmDeadline=Date.now()+1200;
          return;
        }
        const guess=readNumberSafe('estimated-vf-fps');
        if (readNumberSafe('container-fps')>=59 && guess>=54) {
          session.confirmed=true;
          session.failedSwitches=0;
          nativeMetrics.selected_path='motion_video_track';
          nativeMetrics.switches++;
          nativeMetrics.last_confirmation_ms=Date.now()-session.window.began;
          recordNativeEvent('fps_confirmed');
          const delta=position-session.window.position-(now.paused ? 0 : (Date.now()-session.window.began)*now.speed/1000);
          nativeMetrics.last_position_delta_ms=Math.round(delta*1000);
          update('playing','60fps 보간 중');
        } else if (Date.now()>session.window.confirmDeadline) {
          nativeMetrics.switch_failures++;
          session.failedSwitches++;
          if (session.failedSwitches>=3 || !restoreNativeTrack(session,'switch_failed')) {
            stopNative('switch_failed','영상 트랙 전환을 확인할 수 없어 원본으로 재생합니다.');
          } else {
            session.epoch++;
            session.retryAt=Date.now()+2500;
            update('source_rate','원본 재생 중 · 보간 준비 중');
          }
        }
        return;
      }
      const next=status.window;
      const held=session.pendingTrack;
      if (held && (held.epoch!==session.epoch || held.gen!==mediaGeneration ||
          !next || held.serial!==next.serial || held.from!==next.from_s ||
          held.end!==next.until_s || !ownsWindow(held))) discardPendingTrack(session);
      const registerEarly=next && position<next.from_s;
      if (registerEarly && (session.pendingTrack || !session.sourceTail || now.speed!==1 ||
          session.seekRestorePending || session.retainedSeek || session.sourceSegment ||
          readFlagSafe('seeking')!==false || readFlagSafe('paused-for-cache')!==false ||
          session.window && !session.confirmed)) return;
      if (!deferred) recheckWindowStart(session,next,now);
      const runway=session.mode==='smooth' ? Math.max(4,now.speed*3) : Math.max(2.5,now.speed*2);
      if (deferred || now.paused || session.seekUncertain || Date.now()<session.retryAt ||
          !next || next.epoch!==session.epoch ||
          !Number.isSafeInteger(next.serial) || next.serial<=session.published ||
          !(next.from_s>=0 && position>=next.from_s-.45 && next.until_s<=session.duration+.001) ||
          next.until_s-position<runway ||
          session.window && session.window.until_s-position>3.5) return;
      const file=session.folder+'window-'+next.serial+'.mkv';
      if (!iina.file.exists(file)) return;
      const previous=session.window || session.sourceSegment;
      if (!registerEarly) session.published=next.serial;
      const before=selectedVideoID();
      if (before!==(previous?.track || session.originalTrack)) {
        stopNative('track_changed');
        return;
      }
      recordNativeEvent('register_begin');
      // mpv EDL fields are prefixed by their UTF-8 byte length. Paths may
      // contain separators, percent signs, spaces or non-ASCII characters.
      const encodeSegmentPath=x=>'%'+encodeURIComponent(x).replace(/%[0-9A-F]{2}/g,'.').length+'%'+x;
      const sourceBoundary=session.sourceTail ? Math.floor((next.until_s-1)*12)/12 : null;
      if (session.sourceTail && (!matches(session.path) || !Number.isFinite(sourceBoundary) ||
          sourceBoundary<next.from_s+3 || next.until_s-next.from_s>12.001)) return;
      const videoAddress=session.sourceTail ?
        'edl://!no_chapters;'+encodeSegmentPath(file)+',0,'+sourceBoundary+',layout=this;'+encodeSegmentPath(session.path)+','+sourceBoundary : file;
      const reservedTrack=session.pendingTrack;
      if (reservedTrack && reservedTrack.address!==videoAddress) discardPendingTrack(session);
      const onOriginalClock=!!session.pendingTrack || addTimedVideo(videoAddress);
      recordNativeEvent('register_return');
      const tracks=mpv.getNative('track-list');
      const track=Array.isArray(tracks) && tracks.find(t => t.type==='video' &&
        t.external && sameMedia(t['external-filename'],videoAddress));
      const latest=readNumberSafe('time-pos') ?? position;
      if (registerEarly && onOriginalClock && track && Number.isSafeInteger(track.id) &&
          selectedVideoID()===before && matches(session.path) && !readFlagSafe('seeking') &&
          track['external-filename']===videoAddress && track.id!==before) {
        session.pendingTrack={gen:mediaGeneration,epoch:next.epoch,serial:next.serial,
          track:track.id,address:videoAddress,from:next.from_s,end:next.until_s};
        return;
      }
      session.pendingTrack=null;
      if (!onOriginalClock || !track || !Number.isSafeInteger(track.id) || !matches(session.path) ||
          readFlagSafe('seeking') || latest<next.from_s || next.until_s-latest<Math.max(2,now.speed*1.5)) {
        if (track) removeNativeVideo(track.id);
        nativeMetrics.switch_failures++;
        if (!onOriginalClock) {
          stopNative('switch_failed','외부 영상의 시작 시각을 맞출 수 없어 원본으로 재생합니다.');
        }
        return;
      }
      if (!protectResumeTrack(session)) {
        removeNativeVideo(track.id);
        nativeMetrics.switch_failures++;
        stopNative('switch_failed','원본 영상의 이어보기 설정을 확인할 수 없어 원본으로 재생합니다.');
        return;
      }
      const began=Date.now();
      recordNativeEvent('select_begin');
      const syncRequired=session.fixed60 && now.speed===1 && mpv.getString(FAST_VIDEO_SYNC)==='audio';
      const syncApplied=applyFastVideoSync(session,now.speed);
      if (syncRequired && !syncApplied && !session.fastVideoSync) {
        removeNativeVideo(track.id);
        stopNative('display_sync_unstable','화면 동기를 확인할 수 없어 원본으로 재생합니다.');
        return;
      }
      if (session.qhdWindow && session.sourceTail)enableDecodeQueue(session);
      try { mpv.set('vid',String(track.id)); }
      finally { if (syncApplied && selectedVideoID()!==track.id) restoreFastVideoSync(session); }
      recordNativeEvent('select_return');
      if (selectedVideoID()!==track.id) {
        releaseDecodeQueue(session);
        removeNativeVideo(track.id);
        nativeMetrics.switch_failures++;
        return;
      }
      session.sourceSegment=null;
      session.window={...next,track:track.id,address:videoAddress,sourceCut:sourceBoundary,began,position:latest,confirmDeadline:began+1200};
      session.confirmed=false;
      nativeMetrics.selected_path='transition';
      if (previous && previous.track!==track.id && (!previous.sourceCut || ownsWindow(previous))) removeNativeVideo(previous.track);
      update('preparing','준비된 60fps 영상 적용 중');
    } catch (error) {
      if (!session.window) restoreFastVideoSync(session);
      // Selection remains gated on a completed window with a current epoch.
      if (!session.window && !session.warned) {
        session.warned=true;
        log('original-first status: '+errorText(error));
      }
    }
  }

  async function startPlayback(choose = false) {
    if (localOriginal && !releaseOriginal(localOriginal)) return;
    if (playerShutDown || operation || transition || resumePending || loaded || native || drainingSession || (checking && !compatible)) return;
    if (!installed || !compatible || foreign) {
      failPlayback(foreign ? '다른 창에서 IINA-Motion을 사용 중입니다.' : bridgeProblem || '보조 엔진을 설치해 주세요.');
      return;
    }
    if (choose) {
      const path = localPath(utils.chooseFile('보간할 원본 영상 선택', {allowedFileTypes:EXTENSIONS}));
      if (!path) return;
      if (!matches(path)) {
        try { await loadMedia(path,{pos:0,paused:false,speed:1}); }
        catch (error) {
          if (error.message !== 'other_media_loaded') failPlayback('선택한 원본 영상을 열지 못했습니다.');
          return;
        }
      }
      rememberSource(path);
    }
    const initialURL = currentURL();
    let original = capture();
    if (!original) {
      update('idle','먼저 지원되는 원본 영상을 열어 주세요.',true);
      return;
    }
    if (autoSource && autoSource.path === original.path) autoSource.attempted = true;
    if (original.pos >= original.duration - 0.25) {
      if (autoSource && autoSource.path === original.path) autoSource.attempted = false;
      failPlayback(failure(Error('unsupported_position')));
      return;
    }
    const currentEngine=bridgeRevision===BRIDGE_REVISION;
    const mode=playbackMode();
    const performance=currentEngine ? performanceMode() : null;
    const requestIndexed=mode==='smooth' && indexedAvailable;
    const originalFirst=mode!=='legacy';
    // Capture the startup mode before preparing or attaching an external track.
    const fixed60=originalFirst && fixed60Display(readMpvValue('display-fps'));
    if (originalFirst && !currentEngine) {
      const label=mode==='smooth' ? '부드러운 재생 우선' : '빠른 보간 우선';
      failPlayback(label+' 방식에는 보간 엔진 '+BRIDGE_REVISION+'이 필요합니다.');
      return;
    }
    const request = {kind:'start', id:makeID(), cancelled:false, initialURL, began:Date.now()};
    operation = request;
    lastSession=request.id;
    startupTiming={};
    nativeMetrics=null;
    if(currentEngine) {
      showPreparation('engine');
      setTimeout(()=>monitorPreparation(request),400);
    } else {
      update('preparing','첫 영상과 오디오를 준비하고 있습니다. 원본은 계속 재생됩니다.');
    }
    try {
      const audioStream = selectedAudioStream(original.audioID);
      const args = ['--session',request.id,'--source',original.path,'--position',String(original.pos)];
      if (audioStream !== null) args.push('--audio-stream-index',String(audioStream));
      if (originalFirst) args.push('--original-first');
      else if (currentEngine && iina.preferences.get('adaptive_fps_preview')===true) args.push('--adaptive-fps');
      if (performance==='high') args.push('--high-performance');
      if (mode==='smooth') args.push('--smooth-playback');
      if (requestIndexed) args.push('--indexed-video');
      const data = await command('start', args);
      request.engineReady=true;
      const bridgeReadyAt=Date.now();
      startupTiming={...data.timing,command_to_ready_ms:bridgeReadyAt-request.began};
      if (matches(initialURL)) rememberMedia(data.media);
      if (playerShutDown || request.cancelled || data.status === 'cancelled') {
        await stopBridge(request.id);
        update('idle','60fps 준비를 취소했습니다.');
        return;
      }
      if (originalFirst) {
        const indexed=data.presentation==='indexed_track';
        const expectedIndexed=requestIndexed || (mode==='fast' && indexedAvailable && data.media?.timeline==='pts');
        if (data.presentation!==(expectedIndexed?'indexed_track':'native_track') || data.session!==request.id ||
            !Number.isFinite(data.duration_s) || !matches(initialURL)) throw Error('bridge_response_invalid');
        if (indexed && (!INDEXED_STREAM.test(String(data.url)) ||
            !Number.isFinite(data.source_duration_s))) throw Error('bridge_response_invalid');
        const originalTrack=selectedVideoID();
        if (!Number.isSafeInteger(originalTrack) || originalTrack<=0) throw Error('unsupported_tracks');
        const folder=localPath(utils.resolvePath(BRIDGE_HOME+'sessions/'+request.id+'/'));
        if (!folder) throw Error('bridge_response_invalid');
        native={mode,performance,fixed60,id:request.id,path:original.path,originalTrack,folder:folder.replace(/\/+$/,'')+'/',
          cursor:'@data/motion-cursor-'+request.id+'.json',
          duration:data.duration_s,began:request.began,epoch:0,seekAt:null,published:0,
          window:null,confirmed:false,failedSwitches:0,retryAt:0,repairTarget:null};
        native.qhdWindow=!indexed && mode==='fast' && performance==='high' &&
          data.media?.width===2560 && data.media?.height===1440 && data.media?.fps===24;
        if (indexed) native.indexed={url:data.url,sourceDuration:data.source_duration_s,
          options:[],initial:null,restarted:0,seekBegan:0,progress:null,failures:0,runway:null,
          state:'original'};
        native.sourceTail=native.qhdWindow && sourceTailEligible(original.path,originalTrack);
        nativeMetrics={switches:0,switch_failures:0,fallbacks:0,seeks:0,
          seek_restarts:0,outside_window_seeks:0,seek_repairs:0,confirmed_seek_repairs:0,
          ambiguous_seeks:0,observed_inside_window_seeks:0,original_seeks:0,coalesced_seeks:0,
          original_s:0,motion_s:0,selected_path:'original',fallback_reasons:{},
          mode,video_supply:indexed?'indexed_matroska':'bounded_windows',deferrals:{},admissions:0,last_deferral:null,events:[],
          retained_seeks:0,retained_seek_fallbacks:0};
        update('source_rate','원본 재생 중 · 보간 준비 중');
        const session=native;
        if (mode==='smooth') resetNativeAdmission(session,2);
        // Start the heartbeat as soon as the ready response is accepted.
        if (indexed) {
          const now=capture();
          if (now && now.pos<session.duration) {
            try { writeIndexedCursor(session,now,readFlagSafe('seeking')===true); } catch (_) {}
          }
        }
        session.timer=setInterval(()=>nativeTick(session),NATIVE_POLL_MS);
        return;
      }
      if (data.session !== request.id || !PRIVATE_STREAM.test(String(data.url)) || !Number.isFinite(data.duration_s)) {
        throw Error('bridge_response_invalid');
      }
      const current = currentURL();
      if (current !== initialURL && !sameMedia(current,initialURL)) {
        await stopBridge(request.id);
        update('idle','다른 영상이 열려 보간 준비를 종료했습니다.');
        return;
      }
      // Pick up any play/pause, speed or playhead changes made during preparation.
      if(currentEngine && !preparationCoverage(data.prepared,data.duration_s)) throw Error('bridge_response_invalid');
      const now = currentEngine ? await latestPreparedPosition(request,data,original) : capture();
      if (request.cancelled || playerShutDown || !matches(initialURL)) throw Error('cancelled');
      if (!now || now.pos >= data.duration_s) throw Error('unsupported_position');
      if (original.audioID !== null && now.audioID !== original.audioID) throw Error('audio_selection_changed');
      original = {...now,subtitles:captureSubtitles(now.path)};
      const playbackURL=currentEngine && data.entry_manifest ? data.url.replace(/master\.m3u8$/,'entry.m3u8') : data.url;
      const stream = {id:request.id,url:playbackURL,original,playableEnd:data.duration_s,
        adaptive:data.adaptive===true,pts:data.media?.timeline==='pts',
        last:{pos:original.pos,paused:original.paused,speed:original.speed},
        resumeEnabled:resumeSetting()===true,validPosition:false};
      request.stream = stream;
      update('switching',stream.adaptive ? '첫 영상과 오디오가 준비됐습니다. 적응형 재생을 시작합니다.' :
        '첫 영상과 오디오가 준비됐습니다. IINA에서 60fps로 전환하고 있습니다.');
      startupTiming.command_to_load_ms=Math.max(0,Date.now()-request.began);
      await loadMedia(stream.url,original,{replace:true,confirmRestart:currentEngine,bridgeReadyAt,
        beforeResume:() => { loaded=stream; stream.validPosition=true; }});
      checkpoint(stream,true);
      if (request.cancelled) throw Error('cancelled');
      update('playing',stream.adaptive ? '적응형 재생 중' : '정상 보간 재생 · 60fps',true);
    } catch (error) {
      if(matches(initialURL)) rememberMedia(error.media);
      if (!playerShutDown && request.stream && error.message!=='other_media_loaded' &&
          (matches(request.stream.url) || (request.stream.opening && !currentURL()))) {
        try { await loadMedia(original.path,original,{replace:true,original,recovering:true}); } catch (_) {}
      }
      await stopBridge(request.id);
      if (loaded && loaded.id === request.id) loaded = null;
      if (!request.cancelled && String(error.message).endsWith('unsupported_position') &&
          autoSource && autoSource.path === original.path) {
        autoSource.attempted = false;
        autoSource.endLimit = Math.max(0, Math.min(original.pos, playerPosition(original.pos)) - 0.25);
      }
      if (request.cancelled) update('idle','60fps 준비를 취소했습니다.');
      else if (originalFirst) {
        lastError=String(error.message).split(':').pop();
        update(unsupportedMedia(lastError)?'unsupported':'failed',failure(error));
      } else failPlayback(failure(error),String(error.message).split(':').pop());
    } finally {
      if (operation === request) operation = null;
      publish();
      refresh();
    }
  }

  async function stopPlayback(notice = '', code = '', limitPosition = null) {
    if (native) return stopNative('manual',notice,code);
    if (operation && operation.kind === 'start') {
      operation.cancelled = true;
      if(autoSource) autoSource.attempted=true;
      publish();
      if (transition && operation.stream?.url===transition.url) {
        // Keep the worker alive until the player acknowledges its pending load.
        // This allows the original to be restored even when cancellation races loadfile.
        if (matches(transition.url)) finishLoad(transition,Error('cancelled'));
      } else {
        await stopBridge(operation.id);
      }
      return;
    }
    if (!loaded || operation) return;
    const stream = loaded;
    const ownsCurrent = !playerShutDown && fileReady && matches(stream.url);
    const desired = ownsCurrent ? {
      pos:Math.min(readNumberSafe('time-pos') ?? playerPosition(stream.last.pos),limitPosition ?? Infinity),
      paused:paused(), speed:speed()
    } : null;
    operation = {kind:'stop'};
    checkpoint(stream,true);
    loaded = null;
    update('restoring', ownsCurrent ? '원본의 현재 위치로 돌아가는 중입니다.' : '보조 엔진을 정리하고 있습니다.');
    let restored = false;
    let didStop;
    try {
      if (ownsCurrent) {
        rememberSource(stream.original.path);
        autoSource.attempted = true;
        autoSource.resumeChecked = true;
        let subtitles = stream.original.subtitles;
        if (!notice) {
          try { subtitles = captureSubtitles(stream.original.path); } catch (_) {}
        }
        await loadMedia(stream.original.path,{...desired,subtitles},{replace:true,original:stream.original});
        clearResume(stream.original.path);
        restored = true;
      }
    } catch (_) {
      failPlayback('원본 위치나 자막 상태를 복원하지 못했습니다. 재생바와 자막을 확인해 주세요.');
    } finally {
      didStop = await stopBridge(stream.id);
      operation = null;
    }
    if (!didStop) failPlayback('보조 엔진 종료를 확인하지 못했습니다. 연결이 끊기면 자동 종료됩니다.');
    else if (phase !== 'failed' && notice && ownsCurrent) {
      if(code) rememberMedia({supported:false,reason:code});
      failPlayback(code ? notice : notice + ' 원본으로 돌아왔습니다.',code);
    }
    else if (phase !== 'failed') update('idle',restored ?
      '60fps 보간을 끄고 원본의 재생 위치로 돌아왔습니다.' : '보조 엔진을 종료했습니다.',restored);
    refresh();
  }

  function fileDidLoad(hostLoaded) {
    if (playerShutDown) return;
    fileReady = true;
    outputReading = null;
    prepareSidebar();
    if (transition && matches(transition.url)) {
      transition.loaded = true;
      if (hostLoaded) transition.hostLoaded = true;
      applyLoaded(transition);
      publish();
      return;
    }
    const url = currentURL();
    if (transition && url && !sameMedia(url, transition.from)) finishLoad(transition, Error('other_media_loaded'));
    if (!loaded || !matches(loaded.url)) rememberSource(localPath(url));
    captureMedia();
    if ((loaded && !matches(loaded.url)) || (operation && operation.kind === 'start' &&
        (!operation.stream || !matches(operation.stream.url)) && url && url !== operation.initialURL &&
        !sameMedia(url, operation.initialURL))) {
      stopPlayback();
    }
    maybeAutoStart();
    publish();
  }

  function applyStreamTitle() {
    if (playerShutDown) return;
    try {
      const stream = operation && operation.stream;
      if (stream && (mpv.getString('stream-open-filename') || mpv.getString('path')) === stream.url) {
        stream.opening=true;
        mpv.set('file-local-options/force-media-title', stream.original.path.split('/').pop());
      }
    } catch (error) { log('stream title: ' + errorText(error)); }
  }

  function playbackChanged() {
    if (!fileReady || playerShutDown) return;
    if (phase==='finished' && readFlagSafe('eof-reached')===false) {
      const source=capture();
      if (source && source.pos<source.duration-.25) update('idle','원본 재생 중');
    }
    if (transition) applyLoaded(transition);
    if (loaded && matches(loaded.url)) {
      const setting=resumeSetting();
      if(setting===false && loaded.resumeEnabled) clearResume(loaded.original.path);
      if(setting!==null) loaded.resumeEnabled=setting;
      if(!core.status.idle && readFlagSafe('idle-active')!==true &&
          !readFlagSafe('seeking') && !readFlagSafe('paused-for-cache')) {
        loaded.last = {pos:readNumberSafe('time-pos') ?? playerPosition(loaded.last.pos),
          paused:paused(),speed:speed()};
        checkpoint(loaded);
      }
    }
    maybeAutoStart();
    const now = Date.now();
    recordOutputSample(now);
    if (now - lastSidebarUpdate >= 500) {
      lastSidebarUpdate = now;
      captureMedia();
      if (viewReady) {
        metrics=playbackDiagnostics();
        refreshOutputReading();
      }
      publish();
    }
  }

  function fileDidEnd() {
    if (localOriginal) {clearInterval(localOriginal.timer);localOriginal=null;}
    const indexedEnd=native?.indexed && !playerShutDown && fileReady &&
      matches(native.path) && readFlagSafe('eof-reached')===true;
    fileReady = false;
    release20(clock20,'file-end');
    outputReading = null;
    outputReconfigurations++;
    if (transition) {
      if (!playerShutDown) {
        if(transition.loaded && transition.confirmRestart && matches(transition.url)) {
          finishLoad(transition,Error('stream_load_failed'));
        } else {
          transition.loaded = false;
          transition.hostLoaded = false;
          transition.restarted = false;
        }
        return;
      }
      finishLoad(transition, Error('player_closed'));
    }
    mediaGeneration++;
    checkpoint(loaded,true);
    resumePending=null;
    if (native) stopNative(indexedEnd?'completed':'media_changed');
    const session = loaded ? loaded.id : operation && operation.id;
    if (operation && operation.kind === 'start') operation.cancelled = true;
    loaded = null;
    autoSource = null;
    if (session) {
      drainingSession = session;
      stopBridge(session).then(() => refresh());
    }
  }

  function sidebarAction(data) {
    switch (data && data.action) {
      case 'set_playback':
        if (data.generation!==mediaGeneration || data.intentRevision!==intentRevision) { publish();break; }
        acceptPlayback(data.value);break;
      case 'start': acceptPlayback(true); break;
      case 'choose': startPlayback(true); break;
      case 'stop': acceptPlayback(false); break;
      case 'toggle': togglePlayback(); break;
      case 'read_state': publish(); break;
      case 'refresh': refresh(true); break;
      case 'report': exportReport(); break;
      case 'reveal': revealReport(); break;
      case 'export': copyReport(); break;
      case 'check_release': checkRelease(); break;
      case 'set_auto_start':
        if (typeof data.value!=='boolean') break;
        if (autoSource) autoSource.attempted=true;
        iina.preferences.set('auto_start_60fps',data.value);
        iina.preferences.sync();
        publish();
        break;
      case 'set_performance':
        if (!performanceAvailable() || !['normal','high'].includes(data.value)) break;
        iina.preferences.set('performance_mode',data.value);
        iina.preferences.sync();
        publish();
        break;
      case 'download':
        if(needsInstallation()) {
          linkError=utils.open(releasePage || PROJECT_URL) ? '' : '브라우저를 열지 못했습니다.';
          publish();
        }
        break;
    }
  }

  function reportFailure(code, stage) {
    return Object.assign(Error(code),{stage});
  }

  function cleanReportError(error, fallback, stage) {
    return {code:REPORT_CODES.has(error?.message)?error.message:fallback,
            stage:REPORT_STAGES.has(error?.stage)?error.stage:stage};
  }

  function reportErrorHistory() {
    try {
      const saved=JSON.parse(iina.file.read(REPORT_ERROR_FILE)||'[]');
      if(Array.isArray(saved))return saved.filter(x=>REPORT_CODES.has(x?.code)&&REPORT_STAGES.has(x?.stage)).slice(-7)
        .map(({code,stage})=>({code,stage}));
    } catch (_) {}
    return [];
  }

  function saveReportError(error, fallback, stage) {
    reportError=cleanReportError(error,fallback,stage);
    const history=[...reportErrorHistory(),reportError];
    try { iina.file.write(REPORT_ERROR_FILE,JSON.stringify(history)); } catch (_) {}
    // Keep only the safe code and phase in the preference even on disk failure.
    try {
      iina.preferences.set('last_report_error',reportError);
      iina.preferences.sync();
    } catch (_) {}
    log('report '+reportError.stage+' '+reportError.code);
    return reportError;
  }

  function lastReportError() {
    if (reportError) return reportError;
    const local=reportErrorHistory().pop() || iina.preferences.get('last_report_error');
    return REPORT_CODES.has(local?.code)&&REPORT_STAGES.has(local?.stage) ?
      {code:local.code,stage:local.stage} : null;
  }

  function reportExplanation(error) {
    const message={
      report_permissions:'저장 폴더에 쓸 수 없습니다.',
      report_disk_full:'저장 공간이 부족합니다.',
      privacy_check:'개인정보 검사에서 상세 보고서 저장을 중단했습니다.',
      report_destination:'저장 폴더에 접근할 수 없습니다.',
      report_zip_invalid:'생성된 ZIP을 읽을 수 없습니다.',
      report_zip_write:'ZIP을 저장하지 못했습니다.',
      report_export_exists:'같은 이름의 파일이 이미 있습니다.',
      report_reveal_failed:'Finder에서 파일을 열지 못했습니다.',
      bridge_not_installed:'보간 엔진이 설치되지 않았습니다.',
      python_missing:'엔진용 Python을 찾을 수 없습니다.',
      bridge_response_invalid:'보간 엔진 응답을 읽을 수 없습니다.',
      bridge_version_mismatch:'보간 엔진 버전이 다릅니다.'
    }[error.code] || '보고서 처리 중 오류가 발생했습니다.';
    return message+' ('+error.stage+' / '+error.code+')';
  }

  function writePluginReport() {
    const allowedPlaybackErrors=['unsupported_fps','unsupported_codec','unsupported_tracks','unsupported_pixel_format','unsupported_hdr','unsupported_performance',
      'unsupported_resolution','unsupported_cadence','unsupported_duration','missing_audio',
      'audio_selection_unavailable','load_timeout','loopback_unavailable','player_closed','bridge_not_installed',
      'python_missing','bridge_response_invalid','bridge_version_mismatch','vsscript_python_config','python_dependency',
      'ffms2_plugin','mvtools_encoding','display_sync_unstable',...Object.keys(TIMELINE_ERRORS)];
    const report={
      schema:1, report_type:'plugin_only', plugin_version:VERSION,
      expected_engine_revision:BRIDGE_REVISION, detected_engine_revision:bridgeRevision||'미수집',
      engine_status:engineState, engine_error:engineError, playback_phase:phase,
      playback_error:allowedPlaybackErrors.includes(lastError)?lastError:null,
      source_video:sourceInfo,
      report_export_error:lastReportError(),
      not_collected:{engine_runtime:'미수집',dependencies:'미수집',...(!sourceInfo?{source_video:'미수집'}:{}),
        buffering:'미수집',seek_metrics:'미수집',engine_logs:'미수집'}
    };
    const time=new Date().toISOString().replace(/[^0-9]/g,'');
    const suffix=Math.random().toString(16).slice(2,10);
    const path='@data/IINA-Motion-Plugin-Diagnostics-'+time+'-'+suffix+'.json';
    const content=JSON.stringify(report,null,2)+'\n';
    try {
      if(iina.file.exists(path))throw Error('name collision');
      iina.file.write(path,content);
    } catch (_) { throw reportFailure('report_fallback_write','fallback_write'); }
    try {
      if(!iina.file.exists(path)||iina.file.read(path)!==content)throw Error('unreadable report');
    } catch (_) { throw reportFailure('report_fallback_verify','fallback_verify'); }
    return path;
  }

  async function readableReport(path) {
    try {
      if(!path||!iina.file.exists(path))return false;
      if(path.endsWith('.json'))return JSON.parse(iina.file.read(path)).report_type==='plugin_only';
      const result=await utils.exec('/bin/test',['-f',path,'-a','-r',path,'-a','-s',path]);
      return result.status===0;
    } catch (_) { return false; }
  }

  async function exportReport() {
    if (reporting || playerShutDown) return;
    reporting=true;
    reportPath='';
    reportState='진단보고서를 만드는 중입니다.';
    publish();
    let zipError;
    try {
      if (compatible && installed) {
        try {
          const folder=localPath(utils.resolvePath('@data/'));
          if(!folder)throw reportFailure('report_destination','destination');
          const scope=metricScope();
          const player=scope?playbackDiagnostics():{};
          const picture=scope?readMpvValue('video-params'):null;
          if(picture)player.video_format={width:picture.w,height:picture.h,
            pixel_format:picture.pixelformat,bit_depth:picture['component-depth'],
            matrix:picture.colormatrix,primaries:picture.primaries,transfer:picture.gamma,range:picture.colorlevels};
          if (native?.confirmed && scope==='motion') {
            delete player.cache_s;
            player.prepared_video_s=preparedVideoSeconds(capture());
          }
          const client={version:VERSION,phase,phases,media:sourceInfo,player,selected_policy:playbackMode(),
            applied_policy:appliedPlaybackMode(),performance_mode:performanceAvailable()?performanceMode():null,
            active_performance_mode:native?.performance,
            video_supply:native?.indexed ?
              (native.confirmed?'indexed_matroska':'original') : null,
            player_scope:scope,error:lastError,report_error:lastReportError(),
            seeks:seekHistory,seekTotals,startup:startupTiming,nativeTrack:nativeMetrics,
            output_timeline:outputTimeline()};
          // The bridge rejects client arguments larger than 65,536 characters.
          // Keep the newest timeline if other diagnostic sections need space.
          let payload=JSON.stringify(client);
          while (payload.length>65536 && client.output_timeline.length) {
            client.output_timeline.splice(0,8);
            const origin=client.output_timeline[0]?.at_ms ?? 0;
            for (const sample of client.output_timeline) sample.at_ms-=origin;
            payload=JSON.stringify(client);
          }
          const args=['--folder',folder,'--client',payload];
          if(lastSession)args.push('--session',lastSession);
          const answer=await command('report',args);
          const path=localPath(answer.path);
          const name=path?.split('/').pop();
          if(!name||!REPORT_PATTERN.test(name)||!name.endsWith('.zip')||
            path!==folder.replace(/\/+$/,'')+'/'+name)throw reportFailure('report_response','response');
          if(!await readableReport(path))throw reportFailure('report_verify_failed','verify');
          reportPath=path;
        } catch (error) {
          zipError=saveReportError(error,'report_bridge_failed','collect');
        }
      }
      if(!reportPath)reportPath=writePluginReport();
      const name=reportPath.split('/').pop();
      const summary=reportPath.endsWith('.json') ? '최소 진단보고서를 저장했습니다. 엔진 상세 정보는 미수집입니다.' :
        '진단보고서를 저장했습니다.';
      reportState=summary+'\n'+name+(zipError?'\n'+reportExplanation(zipError):'');
    } catch (error) {
      const fallbackError=saveReportError(error,'report_fallback_write','fallback_write');
      reportState='진단보고서를 저장하지 못했습니다.\n'+reportExplanation(fallbackError)+
        (zipError?'\n'+reportExplanation(zipError):'');
    } finally {
      reporting=false;
      publish();
    }
  }

  async function revealReport() {
    if(!reportPath||reporting)return;
    try {
      const path=localPath(utils.resolvePath(reportPath));
      if(!path||!await readableReport(reportPath))throw reportFailure('report_verify_failed','verify');
      const finder=await utils.exec('/usr/bin/open',['-R',path]);
      if(finder.status!==0)throw reportFailure('report_reveal_failed','reveal');
    } catch (error) {
      reportState=reportExplanation(saveReportError(error,'report_reveal_failed','reveal'));
      publish();
    }
  }

  async function copyReport() {
    if(!reportPath||reporting||playerShutDown)return;
    const folder=localPath(utils.chooseFile('진단보고서를 복사할 폴더를 선택하세요', {chooseDir:true}));
    if(!folder)return;
    reporting=true;
    publish();
    try {
      const source=localPath(utils.resolvePath(reportPath));
      const name=source?.split('/').pop();
      if(!name||!REPORT_PATTERN.test(name)||!await readableReport(reportPath))
        throw reportFailure('report_verify_failed','verify');
      const target=folder.replace(/\/+$/,'')+'/'+name;
      if(iina.file.exists(target))throw reportFailure('report_export_exists','export');
      const copy=await utils.exec('/bin/cp',['-n',source,target]);
      const check=copy.status===0 && await utils.exec('/usr/bin/cmp',['-s',source,target]);
      if(check?.status!==0)throw reportFailure('report_export_failed','export');
      reportState='선택한 폴더에 복사했습니다.\n'+name;
    } catch (error) {
      reportState=reportExplanation(saveReportError(error,'report_export_failed','export'));
    } finally {
      reporting=false;
      publish();
    }
  }

  function prepareSidebar(reload = false) {
    if (playerShutDown) return false;
    if (sidebarLoaded && !reload) return true;
    if (!core.window.loaded) return false;
    sidebarLoaded = false;
    viewReady = false;
    try {
      // IINA resets the message hub on navigation. Register after loadFile.
      sidebar.loadFile('sidebar.html');
      sidebar.onMessage('ready', () => { viewReady = true; if(!playerShutDown)refreshOutputReading(); publish(); refresh(); checkRelease(); });
      sidebar.onMessage('action', sidebarAction);
      sidebarLoaded = true;
      return true;
    } catch (error) {
      log('sidebar setup: ' + errorText(error));
      return false;
    }
  }

  function show() {
    if (!prepareSidebar(sidebarLoaded && !viewReady)) return;
    try { sidebar.show(); }
    catch (error) { log('sidebar show: ' + errorText(error)); }
    publish();
    refresh();
  }

  function togglePlayback() {
    const now=Date.now();
    if(playerShutDown||operation?.kind==='stop'||operation?.cancelled||now-lastToggle<300)return;
    lastToggle=now;
    acceptPlayback(!requested());
  }

  function shortcutKey(value) {
    if(typeof value!=='string')return null;
    const keys=value.trim().split('+');
    const letter=keys.pop() || '';
    if(!/^[a-z]$/i.test(letter))return null;
    const modifiers=new Set(keys.map(key=>key.toLowerCase()));
    if(letter!==letter.toLowerCase())modifiers.add('shift');
    const ordered=['ctrl','alt','shift','meta'];
    if([...modifiers].some(key=>!ordered.includes(key)))return null;
    const canonical=['Ctrl','Alt','Shift','Meta'].filter((_,i)=>modifiers.has(ordered[i]));
    return canonical.concat(letter.toLowerCase()).join('+');
  }

  function configuredShortcutLabel() {
    if (iina.preferences.get('shortcut_enabled')===false) return '단축키 꺼짐';
    const key=shortcutKey(iina.preferences.get('shortcut_key') ?? 'Ctrl+Shift+m');
    return key && /^Ctrl\+Shift\+[a-z]$/.test(key) ?
      '⌃⇧'+key.at(-1).toUpperCase() : '단축키 확인 필요';
  }

  function updateShortcut(checkPlayer = false) {
    const enabled=iina.preferences.get('shortcut_enabled')!==false;
    const value=iina.preferences.get('shortcut_key') ?? 'Ctrl+Shift+m';
    const key=shortcutKey(value);
    let binding;
    shortcutStatus='';
    if(enabled) {
      if(!key||!/^Ctrl\+Shift\+[a-z]$/.test(key)) {
        shortcutStatus='단축키는 Ctrl+Shift와 영문자 조합으로 입력해 주세요.';
      } else {
        let bindings;
        if(checkPlayer) {
          try { bindings=mpv.getNative('input-bindings'); } catch (_) {}
        }
        if(Array.isArray(bindings) && bindings.some(b=>shortcutKey(b?.key)===key)) {
          shortcutStatus='IINA에서 이미 사용하는 키입니다. 플러그인 설정에서 다른 키를 선택하세요.';
        } else {
          binding=key;
        }
      }
    }
    if(registeredShortcut===binding)return false;
    if(registeredShortcut!==null&&typeof menu.removeAllItems==='function')menu.removeAllItems();
    menu.addItem(menu.item('IINA-Motion 패널 열기', show));
    menu.addItem(menu.item('보간 켜기 / 끄기',togglePlayback,binding ? {keyBinding:binding} : {}));
    registeredShortcut=binding;
    return true;
  }

  function scheduleShortcutRefresh() {
    if(shortcutRefreshPending||playerShutDown||!core.window.loaded)return;
    shortcutRefreshPending=true;
    setTimeout(()=>{
      shortcutRefreshPending=false;
      if(playerShutDown||!core.window.loaded)return;
      if(updateShortcut(true)&&typeof menu.forceUpdate==='function')menu.forceUpdate();
      publish();
    },0);
  }

  // IINA is creating its first player here. Register items without
  // refreshing the native menu, which would ask IINA for that same player.
  updateShortcut();
  function observeAdaptiveWait() {
    if(!(loaded?.adaptive || loaded?.pts) || playerShutDown || !matches(loaded.url)) return;
    const stream=loaded;
    const waiting=!core.status.paused && (readFlagSafe('paused-for-cache')===true ||
      readFlagSafe('seeking')===true);
    const target=waiting ? Math.floor((seekStarted?.target ?? stream.last.pos)/2) : null;
    if(stream.wait?.target===target) return;
    stream.wait=null;
    if(target===null) return;
    const wait={target};
    stream.wait=wait;
    setTimeout(()=>{
      if(playerShutDown || loaded!==stream || stream.wait!==wait || !matches(stream.url) || core.status.paused) return;
      if(readFlagSafe('paused-for-cache')===true || readFlagSafe('seeking')===true) {
        stopPlayback('보간 구간 준비가 지연됐습니다.');
      }
    },stream.pts ? 6500 : 4500);
  }

  onAdaptiveFrame=()=>{
    if(!loaded || playerShutDown || !matches(loaded.url)) return;
    if(adaptiveFrame?.error) {
      // A demuxer can skip a rejected fragment before the next telemetry tick.
      // Reopen before that fragment when it was just skipped during playback.
      const start=adaptiveFrame.index*2;
      const pos=readNumberSafe('time-pos') ?? loaded.last.pos;
      const limit=!seekStarted && pos>=start && pos<start+4 ? start : null;
      stopPlayback(TIMELINE_ERRORS[adaptiveFrame.error],adaptiveFrame.error,limit);
      return;
    }
    if(!loaded.adaptive) return;
    if(adaptiveFrame?.mode==='unavailable' && adaptiveFrame.index===Math.floor(loaded.last.pos/2)) {
      stopPlayback('현재 위치의 영상 또는 음성 조각을 열 수 없습니다.');
    } else {
      publish();
    }
  };
  try {
    mpv.addHook('on_load',51,applyStreamTitle);
    mpv.addHook('on_preloaded',45,() => {
      try {
        if(transition?.original && !playerShutDown &&
            sameMedia(mpv.getString('stream-open-filename') || mpv.getString('path'),transition.url)) {
          mpv.set('file-local-options/start',transition.desired.pos.toFixed(3));
        } else {
          stageOriginalResume();
        }
      } catch (error) {
        log('resume setup: '+errorText(error));
      }
    });
  }
  catch (error) { log('stream title hook: ' + errorText(error)); }
  event.on('iina.window-loaded', () => {
    prepareSidebar();
    scheduleShortcutRefresh();
  });
  event.on('iina.file-loaded', () => fileDidLoad(true));
  event.on('mpv.file-loaded', () => fileDidLoad(false));
  event.on('mpv.playback-restart', playbackRestarted);
  event.on('mpv.video-reconfig', () => {
    outputReading=null;
    outputReconfigurations++;
    recordNativeEvent('video_reconfig');
    publish();
  });
  event.on('mpv.audio-reconfig', () => recordNativeEvent('audio_reconfig'));
  event.on('mpv.time-pos.changed', playbackChanged);
  event.on('mpv.pause.changed', playbackChanged);
  event.on('mpv.seeking.changed', playbackChanged);
  event.on('mpv.seek', () => { outputSeekEvents++; nativeSeek(); if(loaded) publish(); observeAdaptiveWait(); });
  event.on('mpv.seeking.changed',observeAdaptiveWait);
  event.on('mpv.pause.changed',observeAdaptiveWait);
  event.on('mpv.playback-restart',observeAdaptiveWait);
  event.on('mpv.file-loaded',scheduleShortcutRefresh);
  event.on('mpv.paused-for-cache.changed', () => {
    if(loaded&&!playerShutDown) {
      metrics={...metrics,cache_wait:readFlagSafe('paused-for-cache')};
      publish();
      observeAdaptiveWait();
    }
  });
  event.on('mpv.eof-reached.changed',()=>{
    if (native?.indexed && !playerShutDown && readFlagSafe('eof-reached')===true) {
      const session=native;
      setTimeout(()=>nativeTick(session),0);
    }
    if(loaded && !playerShutDown && matches(loaded.url)){
      const pos=readNumberSafe('time-pos') ?? loaded.last.pos;
      loaded.finished=readFlagSafe('eof-reached')===true && pos>=loaded.playableEnd-0.25;
    }
  });
  event.on('mpv.end-file', fileDidEnd);
  event.on('mpv.shutdown', () => {
    playerShutDown = true;
    fileDidEnd();
  });
  setInterval(refresh, 4000);
  prepareSidebar();
  if (core.window.loaded && currentURL() && !core.status.idle) {
    fileReady=true;
    rememberSource(localPath(currentURL()));
    captureMedia();
    if(autoSource) autoSource.resumeChecked=true;
  }
  refresh();
})();
