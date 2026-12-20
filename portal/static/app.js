'use strict'
const $=q=>document.querySelector(q), $$=q=>[...document.querySelectorAll(q)]
const root=$('#app'), modal=$('#modal')
const escapeMap={'&':'&amp;','<':'&lt;','>':'&gt;',"'":'&#39;','"':'&quot;'}
const e=v=>String(v??'').replace(/[&<>'"]/g,k=>escapeMap[k])
const number=v=>Number.isFinite(v)?v.toLocaleString('en-US'):'—'
const pad=x=>String(x).padStart(2,'0')
function date(t,year=false) {
  if(!t) return '未有紀錄'
  const d=new Date(t)
  return !isNaN(d)?`${year?d.getFullYear()+'/':''}${pad(d.getMonth()+1)}/${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`:'—'
}
const duration=n=>n>=60?`${Math.floor(n/60)} 分 ${n%60} 秒`:`${number(n)} 秒`
const groups={accounts:['帳號','grid'],farm:['刷關','run'],overview:['角色','user'],deck:['卡組','cards'],history:['紀錄','time'],
  tenants:['租戶管理','grid'],users:['成員與權限','users'],audit:['操作紀錄','book']}
const sources={device:'遊戲同步',record:'遊戲紀錄',import:'截圖辨認',manual:'手動紀錄'}
const actions={credentials:'保存引繼資料',preview:'試跑',run:'刷關',sync:'同步遊戲',refresh:'狀態更新',link:'角色綁定',events:'掃描活動'}
const results={success:'完成',error:'失敗',incomplete:'未完成',stopped:'已停止',running:'執行中',pending:'準備中'}
const phases={saved:'已保存',queued:'已排隊',waiting:'等候空位',migrating:'換機續跑',paused:'已暫停管理',check:'準備中',login:'登入遊戲',download:'下載資源',inventory:'讀取卡組',events:'掃描活動',navigate:'選擇關卡',battle:'戰鬥中',
  results:'結算中',returned:'回到選單',preview:'檢查路線',role:'核對角色名牌',transfer:'遊戲引繼',discover:'掃描活動'}
const store={u:null,mcpEndpoint:'',csrf:'',games:[],g:null,billing:null,admin:null,cloud:false,updateRequired:false,tab:null,choice:null,filter:'normal',invite:'',logFilter:'all'}
let serial=0,sessionId=0,toastTimer,adminScript,loadingAdmin,stream,disconnected=false,launching=null
let pending=null,elapsedTimer,modalBusy=false,reconnectTimer,reconnectCount=0,changingAccount=false
const isAdmin=()=>store.u?.role==='admin'
const isSystem=(tab=store.tab)=>['tenants','users','audit','incidents','diagnostics'].includes(tab)
const current=()=>store.g
const profile=(k)=>current()?.profile?.[k]
const value=k=>profile(k)?.value
const entry=id=>current()?.catalogue.find(q=>q.id===id)
const chosen=()=>entry(store.choice?.id)
const path=(tid,action='')=>'/api/games/'+encodeURIComponent(tid)+(action?'/'+action:'')
const badge=(label,style='')=>`<span class="badge ${style}">${e(label)}</span>`
const iconBtn=(act,icon,text,extra='')=>`<button type="button" class="iconbtn" data-act="${act}" aria-label="${e(text)}" title="${e(text)}" ${extra}>${ico(icon)}</button>`
const button=(act,title,icon,cls='',attrs='')=>`<button type="button" data-act="${act}" class="btn ${cls}" ${attrs}>${icon?ico(icon,17):''}${e(title)}</button>`
const label=(title,control,desc='')=>`<label class="input"><span>${e(title)}</span>${control}${desc?`<small>${e(desc)}</small>`:''}</label>`
const btnSubmit=(title,icon='check',cls='primary',attrs='')=>`<button class="btn ${cls}" type="submit" ${attrs}>${ico(icon,17)}${e(title)}</button>`
const sel=(v,s)=>v===s?'selected':''
const dis=v=>v?'disabled':''
const pick=(k,v)=>`data-${k}="${e(v)}"`
const hint=(text,tone='')=>`<p class="note ${tone}">${ico('info',17)}<span>${e(text)}</span></p>`
const cardHead=(title,rest='')=>`<div class="section-head"><h2>${e(title)}</h2>${rest}</div>`
const navLink=(to,title)=>`<button type="button" class="txtlink" data-act="tab" data-tab="${to}">${e(title)}${ico('next',14)}</button>`

// Player views hide provider. Only VMOS exposes canTransfer, even when it is false.
const usesVmos=g=>store.cloud&&g&&(g.provider?g.provider==='vmos':g.pooled||'canTransfer' in g)
const updateMessage='Dragon Poker 需要更新，受影響的帳號暫停提交新任務。已排隊的任務會在更新後繼續。'
function taskAttrs(g,disabled=false){
  if(disabled||!usesVmos(g))return dis(disabled)
  return 'data-game-task '+dis(store.updateRequired)
}
function checkGameUpdate(g){
  if(store.updateRequired&&usesVmos(g))throw new Error(updateMessage)
}
function updateNotice(){
  const admin=isAdmin()?'請到「管理 → 租戶管理 → 母機備份」查看更新進度。':''
  return `<div class="banner" role="status" data-update-notice ${store.updateRequired?'':'hidden'}>${ico('info',17)}<span>${e(updateMessage+admin)}</span></div>`
}

function cleanText(value,fallback=''){
  if(!value)return fallback
  if(isAdmin())return String(value)
  return /vm[o0]s|clou[sd]|adb|Google|worker|android|gemini|jev|open\s*router|opencv|poker engine|記憶(?:命中|候選)|視覺記憶|模型|判讀|費用|餘額|日租|租用|供應商|收費|扣費|計費|扣款|雲端|手機|裝置|電源|開機|關機|US\$|租戶/i.test(value)?fallback:String(value)
}
function showToast(msg,fail=false){
  clearTimeout(toastTimer)
  const t=$('#toast')
  t.className=fail?'show error':'show'
  t.textContent=msg
  toastTimer=setTimeout(()=>t.className='',4300)
}
function message(err){
  if(err.name==='AbortError')return
  const host=modal.open?modal:root
  const el=host.querySelector('.errorbox')
  const text=cleanText(err.message,'暫時無法完成操作，請稍後再試。')
  if(el){el.textContent=text;el.hidden=false}
  else showToast(text,true)
}
function wipe(container){
  for(const f of container.querySelectorAll('[data-private],[data-secret],input[type="password"]'))f.value=''
}
function dismiss(){
  clearTimeout(modal.expiry)
  wipe(modal)
  if(modal.open)modal.close()
  delete modal.agentPage
  modal.replaceChildren()
}
modal.addEventListener('cancel',ev=>{ev.preventDefault();if(!modalBusy)dismiss()})
modal.addEventListener('click',ev=>{
  if(ev.target!==modal||modalBusy)return
  const r=modal.getBoundingClientRect()
  if(ev.clientX<r.left||ev.clientX>r.right||ev.clientY<r.top||ev.clientY>r.bottom)dismiss()
})
function popup(title,content,submit='',action='',size='',g=current()){
  dismiss()
  modal.className=size
  const removal=action==='remove-tenant'||action==='remove-account'
  const startsGame=['recover-sync','recover-grass','paid-link'].includes(action)&&usesVmos(g)
  const submitButton=removal?btnSubmit(submit,'close','danger'):btnSubmit(submit,action==='confirm'?'play':'check','primary',startsGame?taskAttrs(g):'')
  modal.innerHTML=`<form id="dialog-form" data-form="${action}" data-tid="${e(g?.id)}" data-rev="${e(g?.revision)}">
    <div class="modalhead"><h2 id="modal-title">${e(title)}</h2>${iconBtn('dismiss','close','關閉')}</div>
    <div class="modalbody">${startsGame?updateNotice():''}${content}<div class="errorbox" role="alert" hidden></div></div>
    ${submit?`<div class="modalfoot">${button('dismiss','取消',null,'quiet')}${submitButton}</div>`:''}</form>`
  modal.showModal()
  const auto=modal.querySelector('[autofocus]')
  if(auto)auto.focus()
}

function reset(){
  ++sessionId
  ++serial
  disconnect()
  clearTransfer()
  clearInterval(elapsedTimer)
  dismiss()
  clearTimeout(toastTimer)
  $('#toast').className=''
  $('#toast').textContent=''
  launching=loadingAdmin=null
  disconnected=false
  Object.assign(store,{u:null,mcpEndpoint:'',g:null,games:[],choice:null,admin:null,billing:null,invite:'',tab:null,logFilter:'all',updateRequired:false})
  root.replaceChildren()
}
async function api(url,body,{privateSave=false,signal}={}){
  const sessionKey=sessionId
  const opts={method:body===undefined?'GET':'POST',cache:'no-store',credentials:'same-origin',headers:{Accept:'application/json'}}
  if(signal)opts.signal=signal
  if(signal||privateSave)opts.redirect='error'
  if(privateSave){
    if(!window.isSecureContext)throw new Error('請以 HTTPS 開啟 Drapo。')
    opts.keepalive=true
  }
  if(body!==undefined){
    opts.headers['X-CSRFToken']=store.csrf
    if(body instanceof FormData)opts.body=body
    else {opts.headers['Content-Type']='application/json';opts.body=JSON.stringify(body)}
  }
  let r
  try{r=await fetch(url,opts)}catch{
    throw new Error('無法連接 Drapo。請檢查網絡，再重新整理查看進度。')
  }
  const d=await r.json().catch(()=>({}))
  if(sessionKey!==sessionId||signal?.aborted)throw new DOMException('','AbortError')
  if(!r.ok){
    if(r.status===401&&store.u){
      revoke()
      throw new DOMException('','AbortError')
    }
    const err=new Error(d.error||(r.status===413?'檔案過大。':'暫時無法完成操作，請更新資料再核對。'))
    err.status=r.status
    throw err
  }
  return d
}
function session(d){
  store.u=d.user
  store.csrf=d.csrf
  if('cloud' in d)store.cloud=!!d.cloud
}
function loadManagement(){
  if(!isAdmin())return
  if(!adminScript)adminScript=new Promise((resolve,reject)=>{
    const script=document.createElement('script')
    script.src=$('#management-script').content.querySelector('script').getAttribute('src')
    script.onload=resolve
    script.onerror=()=>{adminScript=null;reject(new Error('無法載入管理功能。'))}
    document.head.append(script)
  })
  return adminScript
}
async function loadAdmin(){
  if(!isAdmin()||store.admin)return
  if(!loadingAdmin){
    const key=sessionId
    loadingAdmin=api('/api/admin').then(d=>{
      if(key===sessionId&&isAdmin())store.admin=d
    }).finally(()=>{if(key===sessionId)loadingAdmin=null})
  }
  return loadingAdmin
}
function setDetail(g,opts={}){
  const previous=current()
  const switched=previous?.id!==g?.id
  if(switched)store.logFilter='all'
  store.g=g
  if(!g){store.choice=null;return}
  const prefs={...g.prefs}
  if(!prefs.id)prefs.id=g.catalogue.find(q=>!q.event&&!q.unlock&&!ended(q))?.id||null
  if(switched||!store.choice||!opts.keep||!entry(store.choice.id)||ended(chosen()))store.choice=prefs
  if(g.active&&['run','preview'].includes(g.active.action)&&entry(g.active.id)){
    const {id,count,sp,deckGroup,spGroup}=g.active
    store.choice={id,count,sp,deckGroup,spGroup}
  }
  if(opts.stage&&entry(opts.stage))store.choice.id=opts.stage
  store.choice.count=Math.min(g.limit,Math.max(1,store.choice.count||1))
  if(!g.strategies.some(s=>s.id===store.choice.sp&&s.enabled))store.choice.sp=prefs.sp
  store.filter=chosen()?.event?'event':'normal'
}
const accountPage=tab=>['farm','deck','history','overview'].includes(tab)
function safeTab(tab){
  if(!Object.hasOwn(groups,tab)||isSystem(tab)&&!isAdmin()||tab==='incidents'&&!store.cloud)return store.cloud?'accounts':'farm'
  if(store.cloud&&tab==='overview')return 'farm'
  return tab
}
function splash(error){
  root.innerHTML=`<div class="splash">${logo()}<p>${e(cleanText(error.message,'暫時無法連接。'))}</p>${button('retry','重新連接','refresh')}</div>`
}
async function enter(tid=current()?.id,tab=store.tab,opts={}){
  const seq=++serial
  const info=await api('/api/console'+(tid?'?game='+encodeURIComponent(tid):''))
  if(seq!==serial)return
  if(store.u&&(store.u.id!==info.user?.id||store.u.role!==info.user?.role))reset()
  session(info)
  if(!store.u||store.invite){
    if(!opts.firstForm?.isConnected)authScreen()
    return
  }
  const key=sessionId
  await loadManagement()
  if(key!==sessionId)return
  clearTransfer()
  dismiss()
  // Never show another game's launch form after losing access to the selected account.
  if(store.cloud&&accountPage(tab)&&(!info.detail||tid&&tid!==info.detail.id))tab='accounts'
  Object.assign(store,{games:info.games,mcpEndpoint:info.mcpEndpoint||'',billing:info.billing,admin:null,tab:safeTab(tab),updateRequired:!!info.updateRequired})
  setDetail(info.detail,opts)
  render()
  connect()
  if(!opts.same)window.scrollTo(0,0)
  if(isSystem())await managementTab()
}
async function managementTab(){
  if(store.admin)return
  await loadAdmin()
  if(isSystem())render()
}
async function navigate(tab,tid=current()?.id){
  if(!store.u)return
  const g=current(),switched=tid&&g?.id!==tid
  const next=store.cloud&&!tid&&accountPage(tab)?'accounts':safeTab(tab)
  dismiss()
  if(!switched&&next===store.tab)return
  clearTransfer()
  if(switched){
    if(!store.games.some(t=>t.id===tid))return
    disconnect()
    const seq=++serial
    store.g=store.choice=null
    root.innerHTML='<div class="splash" role="status">切換角色中…</div>'
    try{
      const detail=await api(path(tid))
      if(seq!==serial)return
      setDetail(detail)
    }catch(err){
      if(seq===serial){
        if(err.status===404||err.status===403)return enter(null,store.cloud&&accountPage(store.tab)?'accounts':store.tab)
        splash(err)
      }
      return
    }
  }
  if(isSystem(next)&&!isSystem())store.admin=null
  store.tab=next
  render()
  if(switched)connect()
  window.scrollTo(0,0)
  if(isSystem())await managementTab()
}
async function start(){
  const hash=new URLSearchParams(location.hash.slice(1))
  const token=hash.get('setup')
  store.invite=hash.get('invite')||''
  if(location.hash)history.replaceState(null,'','/')
  try{
    if(token&&!store.invite){
      session(await api('/api/console'))
      try{session(await api('/api/activate',{token}))}
      catch(err){if(!store.u)return authScreen(err.message)}
    }
    // The visitor can type while the anonymous session is being created.
    // A returning browser keeps the splash until the session is verified.
    if(!token&&(store.invite||document.body.hasAttribute('data-guest')))authScreen()
    await enter(undefined,null,{firstForm:root.querySelector('.loginform')})
  }catch(err){if(err.name!=='AbortError')splash(err)}
}

// EventSource supplies authoritative snapshots on initial connect, network recovery,
// permission changes and job activity. Only a running clock needs a local timer.
function paintConnection(){
  const badge=$('#connection')
  if(badge){
    badge.textContent=disconnected?'重新連線中':''
    badge.hidden=!disconnected
  }
  clearInterval(elapsedTimer)
  if(current()?.active&&!document.hidden){
    elapsedTimer=setInterval(()=>{
      const label=$('#elapsed')
      if(label&&current()?.active)label.textContent=elapsedLabel(current().active)
    },1000)
  }
}
function disconnect(){
  closeLiveScreen()
  clearTimeout(reconnectTimer)
  if(stream)stream.close()
  stream=null
  clearInterval(elapsedTimer)
}
function revoke(){
  reset()
  authScreen('登入已失效，請重新登入。')
  // The session that signed the old CSRF token is no longer valid.
  api('/api/console').then(d=>{if(!store.u)store.csrf=d.csrf}).catch(()=>{})
}
function connect(){
  disconnect()
  if(!store.u||document.hidden||store.invite||changingAccount)return
  const game=current()?.id
  const source=stream=new EventSource('/api/events'+(game?'?game='+encodeURIComponent(game):''))
  let deferred=null,working=false
  async function receive(data){
    if(source!==stream)return
    deferred=data
    if(working)return
    working=true
    try{
      while(deferred&&source===stream){
        const snapshot=deferred
        deferred=null
        await applySnapshot(snapshot,source)
      }
    }catch(err){if(source===stream)message(err)}
    finally{working=false}
  }
  source.addEventListener('snapshot',ev=>{
    if(source!==stream)return
    const data=JSON.parse(ev.data)
    reconnectCount=0
    if(disconnected){disconnected=false;paintConnection()}
    if(launching&&launching.g===current()&&data.selected===game&&(data.progress?.canOperate||data.progress?.poolOwner)){
      launching.update=()=>receive(data)
      return
    }
    receive(data)
  })
  source.addEventListener('revoked',()=>{if(source===stream)revoke()})
  source.onerror=()=>{
    if(source!==stream)return
    if(source.readyState===EventSource.CLOSED){
      // EventSource does not retry non-200 responses. Check the session once,
      // then retry the event stream with bounded exponential backoff.
      if(reconnectCount===0)api('/api/session').then(info=>{
        if(source===stream&&(!info.user||info.user.id!==store.u?.id||info.user.role!==store.u?.role))revoke()
      }).catch(()=>{})
      reconnectTimer=setTimeout(()=>{if(source===stream)connect()},Math.min(30000,1000*2**Math.min(reconnectCount++,5)))
    }
    disconnected=true
    paintConnection()
  }
  paintConnection()
}
function same(a,b){return JSON.stringify(a)===JSON.stringify(b)}
async function applySnapshot(data,source){
  const g=current()
  const {games,selected,progress:info}=data
  const updateChanged=typeof data.updateRequired==='boolean'&&store.updateRequired!==data.updateRequired
  if(updateChanged){
    // Preserve unsent private fields and leave unrelated disabled controls alone.
    store.updateRequired=data.updateRequired
    for(const el of $$('[data-update-notice]'))el.hidden=!store.updateRequired
    for(const el of $$('[data-game-task]'))el.disabled=store.updateRequired
  }
  const cardsChanged=!same(games,store.games)
  const removed=cardsChanged&&store.games.find(t=>t.removing&&!games.some(card=>card.id===t.id))
  if(removed)showToast(isAdmin()&&!removed.personal?'已移除租戶。':'已移除遊戲帳號。')
  store.games=games
  const removal=modal.querySelector('[data-form="remove-account"],[data-form="remove-tenant"]')
  if(removal&&!removalTarget(removal.dataset.tid,removal.dataset.form,Number(removal.dataset.rev))){
    dismiss()
    if(!removed)showToast('資料已更新，請重新核對移除對象。',true)
  }
  if(!g){
    if(modal.querySelector('[data-form="new-account"]')&&modalBusy)return
    if(games.length)return navigate(store.tab,games.find(t=>t.enabled)?.id||games[0].id)
    return
  }
  const card=games.find(t=>t.id===g.id)
  if(!card||selected!==g.id||!info){
    // Authorization is gone. Never leave a stale deck or credential form visible.
    clearTransfer()
    dismiss()
    setDetail(null)
    if(store.cloud&&accountPage(store.tab))store.tab='accounts'
    render()
    if(games.length)return navigate(store.tab,games[0].id)
    return connect()
  }
  const before=g.active,j=info.active
  const switched=j?.job!==before?.job||j?.action!==before?.action
  const access=['canOperate','canLink','canTransfer'].some(k=>!!g[k]!==!!info[k])
  const watchChanged=!!g.canWatch!==!!info.canWatch||info.revision!==g.revision
  const waitingForEdit=modal.querySelector('[data-form=wait-edit]')
  const edited=card.character!==g.character||!!card.removing!==!!g.removing
  // An SSE frame can predate a successful launch and arrive with the previous
  // job still marked as the latest. It cannot represent this job finishing.
  if(before&&!j&&!access&&!edited&&info.last===(g.history[0]?.job||null)&&info.revision<=g.revision)return
  // Do not leave the old frame or its control visible while detail reloads.
  if(switched||edited||info.revision!==g.revision||!canViewScreen(info)){
    closeLiveScreen()
    $('#live .screen-panel')?.replaceChildren()
  }
  if(access||edited||switched||j?.stopping||j?.phase==='role'){
    clearTransfer()
    if(access&&!(waitingForEdit&&info.poolOwner)||edited||(switched||j?.stopping)&&modal.querySelector('[data-form="role"]'))dismiss()
  }
  if(modal.querySelector('[data-form="role"]')&&j?.phase!=='role')dismiss()
  if(!j&&(before||info.last!==(g.history[0]?.job||null)||access||info.revision!==g.revision||edited)||
     j&&(info.canOperate!==g.canOperate||edited)){
    const lost=g.canOperate&&!info.canOperate
    if(lost||card.removing){g.canOperate=g.canLink=false;g.removing=!!card.removing;render()}
    let fresh
    try{fresh=await api(path(g.id))}
    catch(err){
      if(stream!==source||current()!==g)return
      if(err.status===404||err.status===403)return enter(null,store.cloud&&accountPage(store.tab)?'accounts':store.tab)
      throw err
    }
    if(stream!==source||current()!==g)return
    clearTransfer()
    setDetail(fresh,{keep:!lost&&!!before})
    const done=fresh.history.find(item=>item.job===before?.job)
    if(done?.action==='events')store.filter='event'
    render()
    if(waitingForEdit?.isConnected)resumeEdit(fresh)
    if(done){
      const {message,partial}=logSummary(done)
      showToast(partial?'部分完成 · '+message:message||logTitle(done)+' · '+(results[done.result]||'已結束'),done.result==='error'||done.result==='incomplete')
    }
    return
  }
  const changed=!same(j,before)
  const listOpen=cardsChanged&&modal.querySelector('.listbox')
  if(j){
    // A lease may change during preparation. Keep the pending form bound to this
    // job, and defer bulky inventory data until the task has completed.
    Object.assign(g,card,info,{canWatch:info.canWatch===true})
    if(switched){
      if(modal.open)dismiss()
      setDetail(g,{keep:true})
      render()
    }else if(store.tab==='diagnostics'&&changed)render()
    else if(access||changed||watchChanged)patchLive(access?null:before,j)
    if(canTransfer(g,j.job)&&pending&&!pending.inflight)deliver(pending).catch(message)
  }
  if(listOpen)tenantSwitcher()
  if(!switched&&(cardsChanged&&['accounts','tenants'].includes(store.tab)||updateChanged&&store.tab==='accounts'))render()
  if(cardsChanged&&!!$('.character')&&!!$('button.character')!==(games.length>1))$('.character').outerHTML=identity(g)
}
window.addEventListener('pagehide',()=>{disconnect();clearTransfer();dismiss()})
window.addEventListener('pageshow',ev=>{if(ev.persisted)location.reload()})
document.addEventListener('visibilitychange',()=>{
  if(document.hidden)disconnect()
  else connect()
})

// A preview belongs to one mounted panel and one job. Requests never overlap.
let liveScreen=null,nextScreenRead=0
const screenWait='等候戰鬥或結算畫面…',screenExpired='畫面已過期，等候更新…'
function canViewScreen(g){
  const j=g?.active
  return store.cloud&&g?.canWatch===true&&g.canOperate&&!g.removing&&
    j?.action==='run'&&j.result==='running'&&!j.stopping
}
function clearScreenFrame(view,message=screenWait){
  clearTimeout(view.expiry)
  view.after=null
  view.img.hidden=true
  view.img.removeAttribute('src')
  view.status.textContent=message
}
function pauseLiveScreen(view){
  clearTimeout(view.timer)
  view.timer=null
  view.request?.abort()
  view.request=null
  clearScreenFrame(view)
}
function closeLiveScreen(){
  const view=liveScreen
  if(!view)return
  liveScreen=null
  pauseLiveScreen(view)
  view.box.hidden=true
  view.button.setAttribute('aria-expanded','false')
}
function toggleLiveScreen(button){
  if(liveScreen)return closeLiveScreen()
  const g=current(),box=$('#live-screen')
  if(!canViewScreen(g)||!box||!button.isConnected||document.hidden)return
  liveScreen={g,job:g.active.job,box,button,after:null,img:box.querySelector('img'),status:box.querySelector('[data-screen-status]')}
  box.hidden=false
  button.setAttribute('aria-expanded','true')
  clearScreenFrame(liveScreen)
  button.parentElement.scrollIntoView({block:'nearest'})
  scheduleLiveScreen()
}
function scheduleLiveScreen(){
  const view=liveScreen
  if(!view)return
  const g=current()
  if(!view.box.isConnected||document.hidden||store.tab!=='farm'||g!==view.g||!canViewScreen(g)||
      g.active.job!==view.job)return closeLiveScreen()
  if(!['battle','results'].includes(g.active.phase))return pauseLiveScreen(view)
  if(!view.request&&!view.timer)view.timer=setTimeout(()=>readLiveScreen(view),Math.ceil(nextScreenRead-performance.now()))
}
async function readLiveScreen(view){
  if(view!==liveScreen)return
  view.timer=null
  const request=view.request=new AbortController()
  const started=performance.now(),deadline=setTimeout(()=>request.abort(),10000)
  nextScreenRead=started+2500
  try{
    const {capturedAt,ageMs,jpeg}=await api(path(view.g.id,'live-screen'),
      {job:view.job,after:view.after},{signal:request.signal})
    if(view!==liveScreen||view.request!==request)return
    if(!capturedAt)return clearScreenFrame(view)
    // Deduct the full round trip and use the server's age, independent of the player's clock.
    const remaining=10000-ageMs-(performance.now()-started)
    if(!Number.isSafeInteger(ageMs)||ageMs<0||remaining<=0)return clearScreenFrame(view,screenExpired)
    if(capturedAt===view.after)return
    const stamp=new Date(capturedAt)
    if(isNaN(stamp)||typeof jpeg!=='string'||!/^\/9j\/[A-Za-z0-9+/=]+$/.test(jpeg))return clearScreenFrame(view)
    clearTimeout(view.expiry)
    view.expiry=setTimeout(()=>clearScreenFrame(view,screenExpired),remaining)
    view.after=capturedAt
    view.img.src='data:image/jpeg;base64,'+jpeg
    view.img.hidden=false
    view.status.textContent=`擷取於 ${pad(stamp.getHours())}:${pad(stamp.getMinutes())}:${pad(stamp.getSeconds())} · 最快每 2.5 秒更新`
  }catch{
    if(view===liveScreen&&view.request===request){
      closeLiveScreen()
      showToast('暫時無法查看即時畫面，請稍後再試。',true)
    }
  }finally{
    clearTimeout(deadline)
    if(view===liveScreen&&view.request===request){
      view.request=null
      scheduleLiveScreen()
    }
  }
}

// Private inputs have no names and are never part of a native form submission.
function transferFields(form){
  const fields=[...form.querySelectorAll('[data-private]')]
  if(fields.length!==2||fields.some(f=>!/^[!-~]{1,96}$/.test(f.value))){
    throw new Error('請核對引繼資料，限 1 至 96 個半形英數或符號，不可含空白。')
  }
  return fields
}
async function saveCredentials(form,create=false){
  if(!store.cloud||!form.reportValidity()||!form.querySelector('.tick input')?.checked)return
  if(launching)throw new Error('請等候目前的提交完成。')
  const g=current(),{tid,rev}=form.dataset
  const revision=Number(rev)
  if(!create&&(!g?.pooled||!g.poolOwner||g.id!==tid||g.removing||g.active||revision!==g.revision)){
    wipe(form)
    throw new Error('帳號已更新，請重新開啟表單。')
  }
  form.querySelector('[data-credential-warning]')?.remove()
  const url=create?'/api/my-games':path(tid,'pool')
  const body=create?{alias:form.elements.alias.value,nonce:form.elements.nonce.value}:{action:'save',revision}
  // Defer a racing snapshot until the response, never the submission itself.
  const request=launching={g}
  try{
    let posted
    try{
      const [code,password]=transferFields(form)
      posted=api(url,{...body,code:code.value,password:password.value,confirmed:true},{privateSave:true})
    }finally{wipe(form)}
    const result=await posted
    if(!form.isConnected)return
    if(result.duplicateAccount){
      const other=store.games.find(t=>t.id===result.duplicateAccount)
      form.querySelector('.errorbox').insertAdjacentHTML('beforebegin',duplicateWarning(other))
      form.querySelector('[data-credential-warning]').scrollIntoView({block:'nearest'})
      return
    }
    if(result.saved!==true||!result.id||!create&&result.id!==tid){
      throw new Error('未能確認保存結果，請重新整理帳號列表。')
    }
    const savedSession=sessionId
    try{await enter(result.id,'farm')}
    catch(err){
      if(err.name==='AbortError'||sessionId!==savedSession)throw err
      dismiss()
      throw new Error('已保存引繼資料，但未能載入帳號。請重新整理。')
    }
    if(sessionId===savedSession&&store.u)showToast('已保存引繼資料。')
  }finally{
    if(launching===request)launching=null
    request.update?.()
  }
}

// Dedicated phones still use a one-time worker key. Only this legacy binding
// flow seals inputs locally while the phone gets ready.
function canTransfer(g,job){
  return store.cloud&&g?.canTransfer&&g.canLink&&!g.pooled&&!g.removing&&g.active?.action==='link'&&
    g.active.job===job&&!g.active.stopping&&g.active.phase==='transfer'&&g.active.transferStep==='input'
}
function transferBusy(job){return !!pending&&pending.job===job}
function clearTransfer(){
  wipe(root)
  if(pending){
    disposeTransfer(pending)
    pending=null
  }
}
function disposeTransfer(item){
  clearTimeout(item.timer)
  item.key=null
  item.envelope?.fill(0)
}
async function sealTransfer(form){
  if(!window.isSecureContext||!crypto.subtle)throw new Error('請用支援加密的瀏覽器，以 HTTPS 開啟 Drapo。')
  const data=new TextEncoder().encode(JSON.stringify(transferFields(form).map(f=>f.value)))
  wipe(form)
  // RSA-OAEP with a 3072-bit key and SHA-256 accepts at most 318 bytes.
  if(data.byteLength>318){
    data.fill(0)
    throw new Error('引繼資料過長，請核對遊戲提供的內容。')
  }
  const item={inflight:false,params:{name:'AES-GCM',iv:crypto.getRandomValues(new Uint8Array(12))}}
  try{
    const key=await crypto.subtle.generateKey({name:'AES-GCM',length:256},false,['encrypt','decrypt'])
    const envelope=await crypto.subtle.encrypt(item.params,key,data)
    item.key=key
    item.envelope=new Uint8Array(envelope)
    return item
  }catch{
    disposeTransfer(item)
    throw new Error('無法在瀏覽器加密，請重新輸入。')
  }finally{data.fill(0)}
}
async function prepareTransfer(form){
  if(pending||!form.reportValidity())return
  const g=current(),{tid,job}=form.dataset
  if(g?.id!==tid||!store.cloud||g.pooled||!g.canLink||!g.canTransfer||(job?!canTransfer(g,job):g.active))return
  if(!job)checkGameUpdate(g)
  const item=await sealTransfer(form)
  if(pending||g!==current()||!form.isConnected||g.removing||(job?!canTransfer(g,job):g.active)){
    disposeTransfer(item)
    return
  }
  pending=Object.assign(item,{tid:g.id,job})
  item.timer=setTimeout(()=>{
    if(pending!==item)return
    clearTransfer()
    if(current()?.active)patchLive(null,current().active)
    showToast('等候時間已過，已刪除這次輸入。',true)
  },600000)
  try{
    if(!job)await launch('link',g.revision,null,item)
    if(pending!==item)return
    if(!item.job){clearTransfer();return}
    if(canTransfer(g,item.job)&&!item.inflight){
      patchLive(null,g.active)
      await deliver(item)
    }
  }catch(err){
    if(pending===item)clearTransfer()
    throw err
  }
}
async function deliver(item){
  if(pending!==item||item.inflight)return
  item.inflight=true
  const {tid,job}=item
  const valid=()=>pending===item&&current()?.id===tid&&canTransfer(current(),job)
  try{
    const offer=await api(path(tid,'transfer'))
    if(!valid())return
    if(job!==offer.job||Date.now()>=offer.expires*1000)throw new Error('引繼輸入已結束。')
    const spki=Uint8Array.from(atob(offer.publicKey),c=>c.charCodeAt(0))
    const key=await crypto.subtle.importKey('spki',spki,{name:'RSA-OAEP',hash:'SHA-256'},false,['encrypt'])
    if(key.algorithm.modulusLength!==3072)throw new Error('無法核對本次加密設定。')
    if(!valid())return
    const label=new TextEncoder().encode(`drapo-transfer-v1/${job}/${offer.token}`)
    const data=new Uint8Array(await crypto.subtle.decrypt(item.params,item.key,item.envelope))
    let cipher
    try{
      const encrypted=await crypto.subtle.encrypt({name:'RSA-OAEP',label},key,data)
      cipher=btoa(String.fromCharCode(...new Uint8Array(encrypted)))
    }finally{data.fill(0)}
    if(!valid())return
    if(Date.now()>=offer.expires*1000)throw new Error('引繼輸入已結束。')
    item.key=null
    item.envelope.fill(0)
    await api(path(tid,'transfer/submit'),{job,token:offer.token,cipher,confirmed:true})
    if(valid()){
      current().active.transferStep='sending'
      showToast('引繼資料已加密提交。')
    }
  }finally{
    if(pending===item){
      clearTransfer()
      if(current()?.active)patchLive(null,current().active)
    }
  }
}
async function checkRole(g,job){
  if(!g?.canLink||g.active?.phase!=='role'||g.active.job!==job||g.active.stopping)return
  const offer=await api(path(g.id,'role'))
  if(g!==current()||job!==offer.job||g.active?.phase!=='role'||!g.canLink||store.tab!=='farm')return
  popup('核對遊戲角色',`<p>請依照遊戲名牌輸入完整角色名稱，核對後便可完成綁定。</p>
    <img class="vm-tag" src="data:image/png;base64,${e(offer.tag)}" alt="遊戲角色名牌">
    ${label('角色名稱','<input name="character" autocomplete="off" required maxlength="32" autofocus spellcheck="false">')}
    <input type="hidden" name="token" value="${e(offer.token)}"><input type="hidden" name="job" value="${e(job)}">
    ${hint('若角色不符或名牌不清楚，請關閉並停止綁定。','warn')}`,'核對名稱','role')
  modal.expiry=setTimeout(()=>dismiss(),Math.max(0,offer.expires*1000-Date.now()))
}
async function launch(action,revision=current().revision,form=null,item=null){
  const g=current()
  if(!g||g.removing||!g.canOperate||g.active||launching||action==='link'&&!g.canLink)return
  if(['link','run','sync','events'].includes(action))checkGameUpdate(g)
  const play=['run','preview'].includes(action)
  const nonce=form?.get('nonce')||crypto.randomUUID()
  const body={...(play?store.choice:{}),action,revision,nonce,confirmed:['run','sync','link','events'].includes(action)}
  if(isAdmin())Object.assign(body,operatorLaunch(g,action,form))
  const request=launching={g}
  const inDialog=modal.querySelector('form')
  try{
    const result=await api(path(g.id,'launch'),body)
    if(current()!==g)return
    if(inDialog===modal.querySelector('form'))dismiss()
    if(!result.active){
      await enter(g.id,'farm',{same:true,keep:true})
      const {message,partial}=logSummary(result)
      return showToast(partial?'部分完成 · '+message:message||'已完成檢查。',result.result==='error')
    }
    if(item&&pending===item)item.job=result.job
    g.active=result
    const card=store.games.find(t=>t.id===g.id)
    if(card)card.busy=action
    if(action!=='refresh'&&(!item||pending===item))store.tab='farm'
    render()
    if(action!=='refresh')window.scrollTo(0,0)
  }finally{
    if(launching===request)launching=null
    request.update?.()
  }
}
async function cancelTask(how){
  const g=current()
  if(!g?.active)return
  closeLiveScreen()
  clearTransfer()
  const job=g.active.job
  const data=await api(path(g.id,'cancel'),{job,action:how})
  if(g===current()&&g.active?.job===job){
    const before={...g.active}
    g.active.stopping=data.stopping
    patchLive(before,g.active)
  }
}
function changePassword(){
  const first=store.u.needsPassword
  popup(first?'設定登入密碼':'更改密碼',`<input type="hidden" name="username" value="${e(store.u.username)}" autocomplete="username">
    <p>登入帳號 &nbsp; <b>${e(store.u.username)}</b></p>
    ${first?'':passField('oldPassword','目前密碼',true)}
    ${passField('password','新密碼')}${passField('again','再輸入一次新密碼')}
    <small>請使用至少 12 個字元，避免純數字、常見密碼或與帳號相似的文字。</small>`,'儲存密碼','password')
}
function manualForm(){
  const fields={level:'等級',stp:'STP 體力',capacity:'STP 上限',stones:'龍石總數',paidStones:'有償龍石',
    gold:'金幣',power:'戰鬥力',bag:'持有卡片',bagLimit:'卡片上限',hp:'HP',maxHp:'HP 上限',exp:'經驗值',nextExp:'升級所需',materials:'素材'}
  const grid=Object.entries(fields).map(([key,title])=>label(title,`<input name="num-${key}" type="number" inputmode="numeric" min="0" max="99999999" value="${e(value(key))}" placeholder="—">`)).join('')
  function cards(kind,count,title){
    const data=value(kind)
    const positions=['A','火 1','火 2','火 3','火 4','水 1','水 2','水 3','水 4','森 1','森 2','森 3','森 4']
    const options=[1,2,3,4,5].map(n=>`<option value="${n}" ${sel(n,data?.index)}>第 ${n} 組</option>`).join('')
    return `<div class="manualsection"><div class="splitline"><h3>${title}</h3><select name="${kind}-index" aria-label="${title}組別">${options}</select></div>
      <div class="inputgrid">${Array.from({length:count},(_,i)=>label(kind==='deck'?positions[i]:'SP '+(i+1),
      `<input name="${kind}-${i}" maxlength="40" value="${e(data?.slots[i]?.name)}" placeholder="${kind==='deck'?'卡片名稱':'技能名稱'}">`)).join('')}</div></div>`
  }
  popup('手動記錄 · '+current().character,`${hint('未填的項目會標為未知。手動記錄不會啟用自動 SP，也不會更改遊戲內容。')}
    <div class="inputgrid">${grid}</div>${cards('deck',13,'主卡組')}${cards('sp',5,'SP 裝備')}`,'儲存紀錄','manual','large')
}
function validateSecrets(d){
  if(d.password!==d.again)throw new Error('兩次輸入的密碼不相同。')
  delete d.again
}
function manualValues(data){
  const values={}
  for(const [key,val] of Object.entries(data)){
    if(key.startsWith('num-'))values[key.slice(4)]=val===''?null:Number(val)
  }
  for(const [kind,count] of [['deck',13],['sp',5]]){
    const slots=Array.from({length:count},(_,i)=>data[kind+'-'+i].trim())
    values[kind]=slots.some(Boolean)?{slots,index:Number(data[kind+'-index'])}:null
  }
  return values
}

async function changeAccount(op,data){
  changingAccount=true
  disconnect()
  try{
    const info=await api('/api/'+op,data)
    if(op==='logout')reset()
    session(info)
  }finally{
    changingAccount=false
    if(store.u)connect()
  }
}
function removalAction(g){
  if(!store.cloud||!g?.id)return ''
  if(g.personal)return g.poolOwner?'remove-account':''
  return isAdmin()&&g.canRemoveTenant===true?'remove-tenant':''
}
function removalTarget(id,action,revision){
  const g=store.games.find(t=>t.id===id)
  if(!g||g.removing||removalAction(g)!==action)return null
  return revision===undefined||revision===g.revision?g:null
}
async function submitForm(form){
  const {form:op,tid,rev}=form.dataset
  if(op==='new-account')return saveCredentials(form,true)
  if(op==='transfer')return form.hasAttribute('data-job')?prepareTransfer(form):saveCredentials(form)
  if(op==='login'||op==='activate'){
    await startup
    if(!form.isConnected)return
  }
  const fd=new FormData(form),d=Object.fromEntries(fd)
  const revision=Number(rev)
  if(op==='login'||op==='activate'){
    if(op==='activate'){validateSecrets(d);d.token=store.invite}
    const result=await api('/api/'+op,d)
    reset()
    session(result)
    try{await enter()}catch(err){splash(err)}
    return
  }
  if(op==='password'){
    validateSecrets(d)
    await changeAccount('password',d)
    dismiss()
    clearTransfer()
    render()
    showToast('已儲存登入密碼。')
    return
  }
  if(op==='recover-sync'||op==='recover-grass'){
    if(current()?.id!==tid||!current().paused||!current().recoverable)return
    checkGameUpdate(current())
    const run=op==='recover-grass'
    await api(path(tid,'launch'),{action:run?'run':'sync',revision,nonce:d.nonce,recover:true,confirmed:true,
      ...(run?{id:'grass',count:1,sp:'off'}:{})})
    return enter(tid,'farm')
  }
  if(op==='automate'){
    await api(path(tid,'pool'),{revision,action:'automate',confirmed:true})
    return enter(tid,'farm')
  }
  if(op==='remove-account'||op==='remove-tenant'){
    if(!form.isConnected)return
    if(!removalTarget(tid,op,revision))throw new Error('資料已更新，請重新核對移除對象。')
    const tab=store.tab==='tenants'?'tenants':'accounts'
    const retained=current()?.id===tid?null:current()?.id
    const kind=op==='remove-tenant'?'租戶':'遊戲帳號'
    // The removal can invalidate the selected game before its POST returns.
    disconnect()
    try{
      const result=await api(path(tid,'pool'),{revision,action:'remove'})
      if(!result.ok)throw new Error('未能確認移除結果，請重新整理帳號列表。')
      clearTransfer()
      await enter(retained,tab,{same:store.tab===tab})
      if(store.u)showToast((result.removing&&store.games.some(t=>t.id===tid)?'已要求停止任務，完成後會自動移除':'已移除')+kind+'。')
    }finally{
      if(!stream)connect()
    }
    return
  }
  if(op==='rename-account'){
    await api(path(tid,'pool'),{revision,action:'rename',alias:d.alias})
    return enter(tid,'accounts')
  }
  if(op==='pool-revoke'){
    await api(path(tid,'pool'),{action:'revoke',revision})
    return enter(tid,'farm')
  }
  if(op==='role'){
    if(current()?.id!==tid||!current().canLink||current().active?.job!==d.job)return
    await api(path(tid,'role/confirm'),d)
    if(form.isConnected)dismiss()
    showToast('已送出角色名稱，正在核對。')
    return
  }
  if(op==='manual'&&(isAdmin()||!store.cloud)&&current()?.canOperate){
    if(tid!==current().id||revision!==current().revision)throw new Error('角色資料已更新，請重新核對。')
    await api(path(tid,'manual'),{revision,values:manualValues(d)})
    await enter(tid,store.tab,{same:true})
    showToast('已儲存這個角色的遊戲資料。')
    return
  }
  if(isAdmin())return submitAdmin(op,fd,d,tid,revision)
}
function updatePrefs(){
  const g=current()
  const warning=$('#warning')
  if(warning)warning.innerHTML=countPrompt(chosen())
  const changed=['count','sp','id','deckGroup','spGroup'].some(k=>g.prefs[k]!==store.choice[k])
  const save=$('[data-act="prefs"]'),restore=$('[data-act="restore"]')
  if(save)save.disabled=!changed
  if(restore)restore.hidden=!changed
}
function setCount(n,editing=false){
  const g=current()
  if(!g||g.active||!g.canOperate||!$('#runs'))return
  const count=store.choice.count=Math.max(1,Math.min(g.limit,Math.round(n)||1))
  const input=$('#runs')
  if(!editing||input.value!=='')input.value=count
  $('[data-act="less"]').disabled=count===1
  $('[data-act="more"]').disabled=count===g.limit
  for(const b of $$('.presets button'))b.setAttribute('aria-pressed',String(+b.dataset.n===count))
  const q=chosen(),cost=count*q.stp
  $('.estimate span').textContent=count+' 輪'
  $('.estimate strong').textContent='預計 '+number(cost)+' STP'
  updatePrefs()
}
function chooseCategory(key){
  const g=current()
  if(!g||g.active||store.filter===key)return
  store.filter=key
  const candidates=g.catalogue.filter(q=>!!q.event===(key==='event')&&!q.unlock&&!ended(q))
  const candidate=candidates.find(q=>q.id===store.choice.id)||candidates.find(q=>q.id===g.prefs.id)||candidates[0]
  if(candidate)store.choice.id=candidate.id
  paintStages()
  $('[data-act="category"][data-value="'+key+'"]')?.focus({preventScroll:true})
}
function paintStages(){
  $('#stages').innerHTML=questPanel()
  $('.plan').innerHTML=choicePanel()
  const open=$('.farm-grid').classList.contains('choosing')
  $('.mobile-pick').setAttribute('aria-expanded',String(open))
}
function toggleStages(){
  const open=$('.farm-grid').classList.toggle('choosing')
  const target=open?$('#stages [aria-pressed=true]'):$('.mobile-pick')
  $('.mobile-pick').setAttribute('aria-expanded',String(open))
  target?.focus({preventScroll:true})
  ;(open?$('#stages'):$('.plan')).scrollIntoView({block:'nearest'})
}
function selectStage(id){
  if(current()?.active||!entry(id)||entry(id).unlock||ended(entry(id)))return
  store.choice.id=id
  for(const b of $$('#stages [data-act="stage"]'))b.setAttribute('aria-pressed',String(b.dataset.id===id))
  $('.plan').innerHTML=choicePanel()
  if($('.farm-grid').classList.contains('choosing'))toggleStages()
}
function reveal(b){
  const input=b.closest('.password').querySelector('input')
  const show=input.type==='password'
  input.type=show?'text':'password'
  b.title=show?'隱藏密碼':'顯示密碼'
  b.setAttribute('aria-label',b.title)
  b.setAttribute('aria-pressed',String(show))
  b.innerHTML=ico(show?'shut':'eye')
}
async function handle(b){
  const d=b.dataset,act=d.act,g=current()
  switch(act){
    case 'retry':return location.reload()
    case 'to-login':
      await startup
      if(!b.isConnected)return
      reset()
      return enter()
    case 'dismiss':if(!modalBusy)dismiss();return
    case 'tab':return navigate(d.tab)
    case 'to-farm':return navigate('farm')
    case 'switch':return tenantSwitcher()
    case 'view-game':return navigate(store.cloud?'farm':'overview',d.id)
    case 'view-deck':return navigate('deck',d.id)
    case 'view-task':return navigate('farm',d.id)
    case 'select-game':return navigate(store.tab==='diagnostics'?'diagnostics':isSystem()||store.tab==='accounts'?'farm':store.tab,d.id)
    case 'account':return account()
    case 'new-account':return newAccount()
    case 'automate':
      if(d.id!==g?.id)await navigate('accounts',d.id)
      if(d.id!==current()?.id||!current()?.canAutomate)return
      return popup('設定自動管理',hint('將保留原機。下一步請保存同一角色的引繼資料，之後會自動安排登入。','warn'),'繼續','automate')
    case 'stop-edit':{
      if(!g?.poolOwner||g.id!==d.id||g.removing)return
      if(!g.active)return editCredentials(g)
      popup('更新引繼資料',hint('正在停止任務，完成後會開啟表單。關閉後也可再按「編輯帳號」。'),'','wait-edit')
      const form=$('#dialog-form')
      form.dataset.job=g.active.job
      try{
        await api(path(g.id,'pool'),{action:'pause',revision:g.revision})
        if(!form.isConnected)return
        form.dataset.paused='yes'
        resumeEdit(current())
      }catch(err){
        if(form.isConnected)dismiss()
        throw err
      }
      return
    }
    case 'edit-account':
      if(d.id&&d.id!==g?.id)await navigate('accounts',d.id)
      if(!d.id||d.id===current()?.id)return editAccount(current())
      return
    case 'rename-account':return popup('修改別名',label('帳號別名',`<input name="alias" value="${e(g.name)}" maxlength="48" required autofocus>`),'儲存','rename-account')
    case 'change-credentials':return editCredentials(g)
    case 'remove-account':case 'remove-tenant':{
      const target=removalTarget(d.id,act)
      if(!target)return
      if(act==='remove-tenant')return popup('移除租戶「'+target.name+'」？',`
        <p>遊戲角色「${e(target.character)}」</p>
        <p>Drapo 會停止此租戶的任務，解除所有成員的存取權，並刪除已保存的引繼資料、角色資料和刷關設定。此操作無法復原。</p>
        ${hint('移除租戶不會取消雲手機租約，也不會刪除 Dragon Poker 內的遊戲角色。請先確認能自行登入。','warn')}`,'確認移除',act,'',target)
      const stop=target.busy||g?.id===d.id&&g.active?'系統會先停止目前的任務，待操作結束後釋放佔用的資源。':''
      return popup('移除「'+target.name+'」？',`<p>${stop}Drapo 會解除綁定，移除此帳號並刪除已保存的引繼資料和刷關設定。</p>
        ${hint('Dragon Poker 內的遊戲角色會保留。請先確認你能自行登入。','warn')}`,'確認移除',act,'',target)
    }
    case 'password':return changePassword()
    case 'reveal':return reveal(b)
    case 'logout':{
      clearTransfer()
      await changeAccount('logout',{})
      authScreen()
      return
    }
    case 'reload':return enter(g?.id,store.tab,{same:true,keep:true})
    case 'sources':return observationLog()
    case 'manual':if((isAdmin()||!store.cloud)&&g?.canOperate)return manualForm();return
    case 'pick-stage':return toggleStages()
    case 'category':return chooseCategory(d.value)
    case 'stage':return selectStage(d.id)
    case 'less':return setCount(store.choice.count-1)
    case 'more':return setCount(store.choice.count+1)
    case 'count':return setCount(+d.n)
    case 'prefs':{
      const data=await api(path(g.id,'settings'),{revision:g.revision,...store.choice})
      if(g!==current())return
      g.prefs=data.prefs
      g.revision=data.revision
      updatePrefs()
      showToast('已儲存 '+g.character+' 的刷關設定。')
      return
    }
    case 'restore':setDetail(g);return paintStages()
    case 'log-filter':
      store.logFilter=d.value
      render()
      return $('[data-act="log-filter"][aria-pressed="true"]')?.focus({preventScroll:true})
    case 'log':return logDetail(g.history.find(j=>j.job===d.job))
    case 'copy-log-id':{
      const id=b.closest('.log-id')?.querySelector('code')
      if(!id?.textContent)return
      try{await navigator.clipboard.writeText(id.textContent);b.textContent='已複製'}
      catch{
        window.getSelection()?.selectAllChildren(id)
        throw new Error('已選取紀錄 ID，請手動複製。')
      }
      return
    }
    case 'pool-revoke':
      return popup('刪除引繼資料',hint('將停止自動登入並刪除已保存的引繼資料。遊戲角色仍然存在，請先確認你能自行登入。','warn'),'撤銷並刪除','pool-revoke')
    case 'recover-sync':case 'recover-grass':{
      if(!g.poolOwner||g.active||!g.paused||!g.recoverable)return
      const run=act==='recover-grass'
      return popup('接續綁定 · '+g.character,`<input type="hidden" name="nonce" value="${crypto.randomUUID()}">
        <p>只會接續上次未完成的綁定。核對角色後${run?'會刷初始草原 1 輪，預計消耗 9 STP，只出牌。':'只會同步，不會出發。'}</p>`,run?'接續並刷 1 輪':'接續並同步',act)
    }
    case 'pool-pause':case 'pool-resume':
      await api(path(g.id,'pool'),{action:act==='pool-pause'?'pause':'resume',revision:g.revision})
      return enter(g.id,'farm',{keep:true})
    case 'role-check':return checkRole(g,d.job)
    case 'link':return isAdmin()?confirmLink(g):launch(act)
    case 'run':case 'preview':case 'events':case 'sync':return launch(act)
    case 'live-screen':return toggleLiveScreen(b)
    case 'stop':case 'finish':return cancelTask(act)
    case 'local-run':case 'local-sync':case 'local-events':
      if(!store.cloud&&isAdmin())return localOptions(act.slice(6))
      return
    default:if(isAdmin())return adminAction(b)
  }
}
async function attempt(cb,b){
  if(b?.disabled||b?.getAttribute('aria-busy')==='true')return
  const panel=b?.closest('.modalbody,form,.bind-body')
  const error=panel?.querySelector('.errorbox')
  if(error)error.hidden=true
  try{
    const result=cb()
    if(!result?.then)return
    b?.setAttribute('aria-busy','true')
    await result
  }catch(err){
    message(err)
  }finally{b?.removeAttribute('aria-busy')}
}
document.addEventListener('click',ev=>{
  const b=ev.target.closest('button[data-act]')
  if(!b||b.disabled)return
  ev.preventDefault()
  attempt(()=>handle(b),b)
})
document.addEventListener('submit',ev=>{
  ev.preventDefault()
  const form=ev.target
  if(!form.dataset.form||form.getAttribute('aria-busy')==='true')return
  const dialog=modal.contains(form)
  if(dialog)modalBusy=true
  attempt(()=>submitForm(form),form).finally(()=>{if(dialog)modalBusy=false})
})
document.addEventListener('change',ev=>{
  const el=ev.target
  if(el.id==='strategy'){
    store.choice.sp=el.value
    $('#strategy-tip').textContent=current().strategies.find(s=>s.id===el.value)?.description||''
    updatePrefs()
  }else if(isAdmin())adminChange(el)
})
document.addEventListener('input',ev=>{
  if(['deckGroup','spGroup'].includes(ev.target.id)){
    const el=ev.target
    if(el.value==='')delete store.choice[el.id]
    else store.choice[el.id]=el.valueAsNumber
    updatePrefs()
  }
  if(ev.target.id==='runs')setCount(Number(ev.target.value),true)
})
document.addEventListener('focusout',ev=>{
  if(ev.target.id==='runs'&&store.choice)ev.target.value=store.choice.count
})
const startup=start()
