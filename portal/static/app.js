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
const groups={overview:['帳號總覽','grid'],farm:['刷關控制','run'],deck:['卡組與 SP','cards'],history:['執行紀錄','time'],
  tenants:['租戶管理','phone'],users:['成員與權限','users'],audit:['操作紀錄','book']}
const sources={device:'裝置同步',record:'實機紀錄',import:'截圖辨認',manual:'手動紀錄'}
const actions={preview:'離線試跑',run:'刷關',sync:'同步遊戲',refresh:'查詢裝置',link:'帳號引繼',events:'掃描活動'}
const results={success:'完成',error:'失敗',incomplete:'未完成',stopped:'已停止',running:'執行中',pending:'準備中'}
const phases={check:'核對設定',boot:'啟動手機',login:'登入遊戲',download:'下載資源',inventory:'讀取卡組',navigate:'選擇關卡',battle:'戰鬥中',results:'結算中',returned:'回到選單',shutdown:'關機中',off:'已關機',preview:'檢查路線'}
Object.assign(phases,{role:'核對角色名稱',rent:'核對 VMOS 日租',restore:'還原 VMOS 備份',transfer:'遊戲引繼',handoff:'等候遊戲引繼',provision:'建立 Clousd 手機',play:'設定 Google Play',discover:'掃描活動'})
const powers={leased:'日租中',connecting:'連線中',stopped:'已關機',busy:'使用中',running:'運作中',starting:'開機中',unknown:'待核對',ready:'自管裝置就緒',attached:'已連接 ADB'}
const store={u:null,csrf:'',games:[],g:null,billing:null,admin:null,tab:'overview',choice:null,filter:'normal',invite:'',logFilter:'all'}
let serial=0,sending=false,toastTimer,polling=false,artNum=0,nextPoll
const isAdmin=()=>store.u?.role==='admin'
const isSystem=(tab=store.tab)=>['tenants','users','audit'].includes(tab)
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
const btnSubmit=(title,icon='check',cls='primary')=>`<button class="btn ${cls}" type="submit">${ico(icon,17)}${e(title)}</button>`
const sel=(v,s)=>v===s?'selected':''
const dis=v=>v?'disabled':''
const pick=(k,v)=>`data-${k}="${e(v)}"`
const hint=(text,tone='')=>`<p class="note ${tone}">${ico('info',17)}<span>${e(text)}</span></p>`
const cardHead=(title,rest='')=>`<div class="section-head"><h2>${e(title)}</h2>${rest}</div>`
const navLink=(to,title)=>`<button type="button" class="txtlink" data-act="tab" data-tab="${to}">${e(title)}${ico('next',14)}</button>`
const logo=()=>`<div class="brand"><img src="/assets/mark.svg" width="42" height="42" alt=""><div><b>Drapo</b><span>DRAGON POKER</span></div></div>`
function art(q){
  const key=typeof q==='string'?q:q?.event?'event':q?.id
  const kind=['moon','event','green','blue','grass','red','night'].includes(key)?key:'grass'
  // Multiple landscape cards in view need distinct gradient identifiers.
  return scene(kind).replaceAll('sc-'+kind,'art-'+(++artNum))
}
function thumb(data,fallback='cards'){
  return typeof data==='string'&&/^data:image\/webp;base64,[\w+/=]+$/.test(data)?`<img alt="" src="${data}">`:ico(fallback,25)
}
function gameBadge(t,large=false){
  const source=t.id===current()?.id?value('deck')?.slots[0]?.thumb:null
  return `<span class="portrait ${large?'big':''}">${source?thumb(source):e(Array.from(t.character)[0])}</span>`
}
function stamp(k,full=false){
  const d=profile(k)
  return d?`${sources[d.source]||'紀錄'} · ${date(d.at,full)}${d.beforeBattle?' · 出發前':''}`:'未有紀錄'
}
function showToast(msg,fail=false){
  clearTimeout(toastTimer)
  const t=$('#toast')
  t.className=fail?'show error':'show'
  t.textContent=msg
  toastTimer=setTimeout(()=>t.className='',4300)
}
function message(err){
  const el=modal.open?modal.querySelector('.errorbox'):$('#login-error')
  if(el){el.textContent=err.message;el.hidden=false}
  else showToast(err.message,true)
}
function dismiss(){
  clearTimeout(modal.expiry)
  for(const f of modal.querySelectorAll('[data-private]'))f.value=''
  if(modal.open) modal.close()
  delete modal.agentPage
  modal.replaceChildren()
}
modal.addEventListener('cancel',ev=>{ev.preventDefault();if(!sending)dismiss()})
modal.addEventListener('click',ev=>{
  if(ev.target!==modal||sending)return
  const r=modal.getBoundingClientRect()
  if(ev.clientX<r.left||ev.clientX>r.right||ev.clientY<r.top||ev.clientY>r.bottom)dismiss()
})
function popup(title,content,submit='',action='',size=''){
  dismiss()
  modal.className=size
  const g=current()
  modal.innerHTML=`<form id="dialog-form" data-form="${action}" data-tid="${g?.id||''}" data-rev="${g?.revision||''}">
    <div class="modalhead"><h2 id="modal-title">${e(title)}</h2>${iconBtn('dismiss','close','關閉')}</div>
    <div class="modalbody">${content}<div class="errorbox" role="alert" hidden></div></div>
    ${submit?`<div class="modalfoot">${button('dismiss','取消',null,'quiet')}${btnSubmit(submit,action==='confirm'?'play':'check')}</div>`:''}</form>`
  modal.showModal()
  const auto=modal.querySelector('[autofocus]')
  if(auto)auto.focus()
}
function reset(){
  serial++;dismiss()
  Object.assign(store,{u:null,g:null,games:[],choice:null,admin:null,billing:null,invite:'',tab:'overview'})
  root.replaceChildren()
}
async function api(url,body){
  const opts={method:body===undefined?'GET':'POST',cache:'no-store',credentials:'same-origin',headers:{Accept:'application/json'}}
  if(body!==undefined){
    opts.headers['X-CSRFToken']=store.csrf
    if(body instanceof FormData)opts.body=body
    else {opts.headers['Content-Type']='application/json';opts.body=JSON.stringify(body)}
  }
  let r
  try{r=await fetch(url,opts)}catch{
    throw new Error('無法連接 Drapo。請核對網頁服務，再重新載入查看執行狀態。')
  }
  const d=await r.json().catch(()=>({}))
  if(!r.ok){
    if(r.status===401&&store.u){
      reset()
      await authPage()
    }
    const err=new Error(d.error||(r.status===413?'檔案過大。':'暫時未能完成，請更新資料再核對。'))
    err.status=r.status;throw err
  }
  return d
}
function session(d){store.u=d.user;store.csrf=d.csrf;store.cloud=!!d.cloud}
function passField(name,labelText,old=false){
  return label(labelText,`<input type="password" name="${name}" required ${old?'':'minlength="12"'} maxlength="128" autocomplete="${old?'current-password':'new-password'}" placeholder="${old?'輸入密碼':'最少 12 個字元'}">`)
}
function authScreen(error=''){
  const invite=Boolean(store.invite)
  document.title='Drapo · '+(invite?'啟用帳號':'登入')
  root.innerHTML=`<main class="auth"><div class="loginbox"><div class="loginart">${art('moon')}${logo()}<div class="loginintro"><small>DRAGON POKER &nbsp; / &nbsp; PVE</small><h1>冒險控制台</h1></div></div>
    <form data-form="${invite?'activate':'login'}" class="loginform"><h2>${invite?'啟用你的帳號':'登入 Drapo'}</h2>
    ${invite?'<p>設定登入密碼後，這條邀請連結就會失效。</p>':label('帳號','<input name="username" autofocus required maxlength="64" autocomplete="username" autocapitalize="none" spellcheck="false" placeholder="輸入帳號">')}
    ${passField('password',invite?'新密碼':'密碼',!invite)}${invite?passField('again','再輸入一次密碼'):''}
    <div class="errorbox" id="login-error" role="alert" ${error?'':'hidden'}>${e(error)}</div>
    ${btnSubmit(invite?'設定密碼並登入':'登入','arrow')}
    ${invite?button('to-login','使用已有帳號',null,'quiet'):'<small>首次登入請使用管理員發出的邀請連結。</small>'}
    </form></div></main>`
}
async function authPage(){
  session(await api('/api/session'))
  if(store.u)await enter()
  else authScreen()
}
async function start(){
  const hash=new URLSearchParams(location.hash.slice(1))
  const token=hash.get('setup')
  store.invite=hash.get('invite')||''
  if(location.hash)history.replaceState(null,'','/')
  try{
    session(await api('/api/session'))
    if(store.invite)return authScreen()
    if(token){
      try{session(await api('/api/activate',{token}))}
      catch(err){if(!store.u)return authScreen(err.message)}
    }
    if(store.u)await enter()
    else authScreen()
  }catch(err){
    root.innerHTML=`<div class="splash">${logo()}<p>${e(err.message)}</p>${button('retry','重新連接','refresh')}</div>`
  }
}
async function enter(tid=current()?.id,tab=store.tab,opts={}){
  if(!store.u)return
  const seq=++serial
  const list=await api('/api/games')
  if(seq!==serial)return
  if(!groups[tab]||isSystem(tab)&&!isAdmin())tab='overview'
  const target=list.games.find(t=>t.id===tid)||list.games.find(t=>t.enabled)||list.games[0]
  const switched=current()?.id!==target?.id
  if(switched&&current()){
    dismiss();store.g=null;store.choice=null
    root.innerHTML='<div class="splash">正在切換租戶…</div>'
  }
  const [g,admin]=await Promise.all([target?api(path(target.id)):null,isSystem(tab)?api('/api/admin'):null])
  if(seq!==serial)return
  const enteringFarm=tab==='farm'&&(store.tab!=='farm'||switched)
  const renew=switched||!store.choice||g?.revision!==current()?.revision||opts.restore
  Object.assign(store,{games:list.games,billing:list.billing,admin,g,tab})
  if(renew&&g){
    store.choice={...g.prefs}
    store.filter=!chosen()||chosen().event?'event':'normal'
  }
  if(g&&chosen()&&tab==='farm'&&(enteringFarm||renew)&&!g.active&&!opts.restore){
    const event=g.catalogue.find(q=>q.event&&!q.expired&&!q.unlock)
    if(event&&(!chosen()?.event||chosen()?.expired)){
      store.choice.id=event.id
      store.choice.count=1
      store.filter='event'
    }else if(!event&&g.activities.rows?.length)store.filter='event'
  }
  if(g?.active&&['run','preview'].includes(g.active.action)&&entry(g.active.id)){
    const {id,count,sp}=g.active
    store.choice={id,count,sp}
    store.filter=entry(id).event?'event':'normal'
  }
  if(opts.stage){
    store.choice.id=opts.stage
    store.filter=chosen()?.event?'event':'normal'
  }
  if(switched)store.logFilter='all'
  dismiss()
  render()
  if(!opts.same)window.scrollTo(0,0)
}
function menuItem(tab){
  const [label,icon]=groups[tab]
  return `<button class="navitem" data-act="tab" data-tab="${tab}" ${store.tab===tab?'aria-current="page"':''}>${ico(icon,19)}<span>${label}</span>${tab==='farm'&&current()?.active?'<span class="pulse"></span>':''}</button>`
}
function side(){
  const g=current(),u=store.u
  const control=g?`<button class="tenant" data-act="switch" aria-label="切換租戶">${gameBadge(g)}<span><b>${e(g.character)}</b><small>${e(g.name)} · Lv. ${number(g.level)}</small></span>${ico('switch',16)}</button>`:'<div class="no-tenant">未指派租戶</div>'
  return `<aside id="sidebar">${logo()}${control}<nav aria-label="主選單">
    <div class="navlabel">遊戲</div>${['overview','farm','deck','history'].map(menuItem).join('')}
    ${isAdmin()?`<div class="navlabel">管理員</div>${['tenants','users','audit'].map(menuItem).join('')}`:''}
    </nav><div class="sideend">${isAdmin()&&store.billing?.balance?`<div class="credit" title="共用餘額 · ${date(store.billing.time,true)}"><div>${ico('wallet',16)}Clousd 餘額</div><b>US${e(store.billing.balance)}</b><small>${date(store.billing.time)} 核對</small></div>`:''}
    <button class="profile" data-act="account"><span class="usericon">${e(u.username[0].toUpperCase())}</span><span class="profile-text"><b>${e(u.username)}</b><small>${isAdmin()?'管理員':'普通用戶'}</small></span>${ico('settings',18)}</button></div>
    </aside><button data-act="drawer-close" class="scrim" aria-label="收起選單"></button>`
}
function phoneStatus(t){
  const state=t.phone?.state||'unknown'
  if(t.provider==='vmos'){
    const stateLabel=Date.parse(t.leaseUntil)<=Date.now()?'已到期':t.reserved?({new:'待確認日租',locate:'待核對訂單',restoring:'還原中',uncertain:'請核對還原',existing:'待接回原機'})[t.vmosSetup]||'待核對角色':powers[state]||'待核對'
    return badge('VMOS · '+stateLabel,t.linked&&state==='leased'&&stateLabel!=='已到期'?'mint':'amber')
  }
  if(t.cloudSetup==='new')return badge('待建立新機','amber')
  if(t.cloudSetup==='locate')return badge('待核對新機','amber')
  if(t.reserved)return badge('待引繼','amber')
  if(t.linked&&t.provider==='adb')return badge(powers[state]||'自管裝置',state==='ready'?'mint':'')
  const busy=['busy','running','starting'].includes(state)
  return `<span class="power ${busy?'online':state==='unknown'&&t.linked?'warn':''}" title="${t.linked?'上次核對 '+date(t.phone.time,true):'沒有連接手機'}"><i></i>${t.linked?'手機'+(powers[state]||'待核對'):'未綁定手機'}</span>`
}
function topBar(){
  const g=current(),sys=isSystem()
  return `<header class="topbar">
    ${iconBtn('drawer','menu','打開選單','id="drawer"')}
    <div class="crumb"><b>${groups[store.tab][0]}</b>${!sys&&g?`<span>/</span><button data-act="switch">${e(g.name)}${ico('more',15)}</button>`:''}</div>
    <div class="tools">
    ${!sys&&g?`<span class="phone-wrap">${phoneStatus(g)}${g.linked&&g.canOperate?iconBtn('refresh','refresh','查詢手機電源，不開機',dis(g.active)):''}</span>`:iconBtn('reload','refresh','重新載入網頁資料')}
    ${!sys&&g?.canOperate?(g.linked?button('sync','同步遊戲','refresh','topaction',dis(g.active)):g.reserved?'':button('manual','編輯狀態','edit','topaction')):''}
    ${!sys&&g&&!g.canOperate?badge(g.enabled?'只供檢視':'已停用','amber'):''}
    </div></header>`
}
function render(){
  if(!store.u)return
  const g=current()
  document.title=groups[store.tab][0]+(g&&!isSystem()?' · '+g.character:'')+' · Drapo'
  const body=(!g&&!isSystem())?noGame():({overview,farm,deck,history:historyPage,tenants,users,audit})[store.tab]()
  root.innerHTML=`<div class="layout">${side()}<div class="workspace">${topBar()}<main class="page ${store.tab}">
    ${store.u.needsPassword?`<div class="banner">${ico('key',17)}<span>首次登入，請設定管理員密碼，方便下次登入。</span><button data-act="password">設定密碼 ${ico('next',14)}</button></div>`:''}
    ${!isSystem()&&g?.active&&store.tab!=='farm'?`<div class="banner running">${ico('play',17)}<span>${e(g.character)} 正在${actions[g.active.action]}，關閉網頁後工作會繼續。</span>${navLink('farm','查看進度')}</div>`:''}
    ${!isSystem()&&g?.reserved&&!g.active?enrolPrompt(g):''}
    ${store.cloud&&isAdmin()&&store.tab==='overview'&&g?.enabled&&!g.linked&&!g.reserved&&!g.active?`<section class="panel onboarding"><div><h2>為 ${e(g.character)} 安排手機</h2><p>可選已預裝日版遊戲的香港 V08，或使用現有 Clousd 流程。</p></div>
      ${button('link-phone','選擇裝置來源','phone','',pick('id',g.id))}
      ${button('provider','使用 VMOS','phone','primary',pick('id',g.id)+' '+pick('provider','vmos'))}</section>`:''}
    ${store.cloud&&g?.linked&&g.provider==='vmos'&&store.tab==='overview'?hint('VMOS 香港 V08 · '+vmosTime(g)+'。不會自動續租，請提早安排轉出。','warn'):''}
    ${body}</main></div></div>`
}
function noGame(){
  return `<section class="panel empty">${ico('cards',38)}<h2>未有遊戲帳號</h2><p>${isAdmin()?'新增租戶後，就可以開始記錄角色資料。':'請聯絡管理員分配租戶權限。'}</p>${isAdmin()?button('new-game','新增租戶','plus','primary'):''}</section>`
}
function meter(title,a,b,style){
  const n=value(a),max=value(b)
  return `<div class="gauge ${style}"><small>${title}</small>
  <progress aria-label="${title}" value="${Math.min(n||0,max||0)}" max="${max||1}"></progress><span>${number(n)} <i>/</i> ${number(max)}</span></div>`
}
function metric(key,title,sub){
  const n=value(key),cap=value('capacity')
  return `<div class="metric ${key}" title="${stamp(key,true)}"><div class="jewel">${gem(key)}</div>
    <div><small>${e(title)}</small><strong>${number(n)}${key==='stp'?`<em> / ${number(cap)}</em>`:''}</strong>
    <div class="stat-extra">${e(sub)}</div></div></div>`
}
function stageName(q){
  return q?`${q.title}${q.event?' · '+q.level:''}`:'舊關卡'
}
function lastFailedSync(g){
  const j=g.history.find(item=>item.action==='sync')
  if(!j||g.active?.action==='sync'||j.result==='success')return null
  const fields=['stp','stones','deck','sp']
  if(fields.every(k=>Date.parse(g.profile[k]?.at)>=Date.parse(j.started)))return null
  return j
}
function syncStatus(g){
  const j=lastFailedSync(g)
  if(!j)return ''
  const info=Object.keys(g.profile).length?'目前顯示上次紀錄。':'暫時沒有角色資料。'
  return `<div class="banner snapshot" role="status">${ico('info',17)}
    <span>${date(j.started)} 同步未完成，${info}${e(j.message||'')}</span>
    <button type="button" data-act="log" data-job="${e(j.job)}">查看紀錄 ${ico('next',14)}</button></div>`
}
function overview(){
  const g=current(),q=chosen()
  const stp=value('stp'),cap=value('capacity'),extra=stp>cap&&cap!=null
  const latest=Object.values(g.profile).map(x=>x.at).sort().at(-1)
  const skills=value('sp')?.slots||[]
  return `<section class="hero">
    <div class="panorama">${skyline()}</div>
    <div class="hero-inner"><div class="hero-top">${gameBadge(g,true)}<div>
    <div class="eyebrow">${e(g.name)} &nbsp; / &nbsp; 日版 PvE</div><div class="title"><h1>${e(g.character)}</h1>${badge('Lv. '+number(value('level')),'level')}</div>
    </div></div><div class="gauges">${meter('HP','hp','maxHp','health')}${meter('EXP','exp','nextExp','experience')}</div></div>
    <button type="button" data-act="sources" class="hero-time" aria-label="查看每項資料的來源及時間">${ico('clock',14)}${latest?'最後更新 '+date(latest):'尚未更新'}${ico('next',13)}</button>
  </section>
  <section class="metrics">
    ${metric('stp','STP 體力',profile('stp')?.beforeBattle?'出發前紀錄':extra?'超出上限 +'+number(stp-cap):stamp('stp'))}
    ${metric('stones','龍石','有償 '+number(value('paidStones')))}
    ${metric('gold','金幣','素材 '+number(value('materials')))}
    ${metric('power','戰鬥力','持有卡片 '+number(value('bag'))+' / '+number(value('bagLimit')))}
  </section>
  ${syncStatus(g)}
  <div class="overview-grid">
    <section class="panel playcard">${cardHead('快速刷關',navLink('farm','選擇關卡'))}
      ${!q?`${hint('預設關卡已截止或未能核對，請重新選關。','warn')}
      ${button('to-farm',g.active?'查看執行進度':'重新選關','arrow','wide')}`:`
      <div class="quick-target"><div class="splitline">${badge(q?.event?'限時活動':'普通地下城',q?.event?'mint':'')}<small>${number(store.choice.count)} 輪</small></div><h2>${e(stageName(q))}</h2>
      <small>${q?.event?date(q.until,true)+' 截止':e(q?.jp)}</small></div>
      <div class="quick-info"><span>${ico('energy',16)}${number(q?.stp)} STP / 輪</span><span>${ico('sp',16)}${e(strategyLabel(store.choice.sp))}</span></div>
      ${g.canOperate&&g.linked&&!g.active&&!q?.expired?button('run','啟動刷關 · '+store.choice.count+' 輪','play','primary wide'):button('to-farm',g.active?'查看執行進度':'查看刷關設定','arrow','wide')}`}
    </section>
    <section class="panel gearpeek">${cardHead('卡組與 SP',navLink('deck','查看裝備'))}
    ${value('deck')?`<div class="mini-deck">${value('deck').slots.map(c=>`<span class="mini-card${c.review?' review':''}" title="${e(c.name||'待確認')}${c.review?' · 待覆核':''}">${thumb(c.thumb)}</span>`).join('')}</div>`:emptyRow('未有主卡組資料')}
    <div class="splitline"><b>SP 裝備</b><span>${skills.length?'第 '+value('sp').index+' 組':'—'}</span></div>
    <div class="skillpeek">${skills.length?skills.filter(s=>s.id!=='empty').map(s=>`<div><span class="slotid">${s.slot}</span><span>${e(s.name||'待確認')}</span></div>`).join(''):emptyRow('未有 SP 記錄')}</div>
    <p class="fine">${g.linked?'遊戲同步會自動讀取卡組與 SP。':'綁定後會自動讀取卡組與 SP。'}</p>
    </section>
  </div>
  <section class="panel recent">${cardHead('最近執行',navLink('history','全部紀錄'))}${logTable(g.history.slice(0,3))}</section>`
}
function emptyRow(text){return `<div class="emptyrow">${e(text)}</div>`}
function observationLog(){
  const items={level:'等級',stp:'STP 體力',capacity:'STP 上限',stones:'龍石總數',paidStones:'有償龍石',gold:'金幣',
    materials:'素材',power:'戰鬥力',hp:'HP',maxHp:'HP 上限',exp:'經驗值',nextExp:'升級所需',bag:'持有卡片',
    bagLimit:'卡片上限',deck:'主卡組',sp:'SP 裝備'}
  popup(current().character+' · 資料來源',`<p class="fine">每項顯示最後一次可確認的資料。上載截圖以匯入時間為準，關機期間不會推算體力。</p>
    <div class="readings">${Object.entries(items).map(([key,title])=>{
      const val=value(key)
      return `<div class="splitline"><span>${title}<small>${stamp(key,true)}</small></span><b>${val?.slots?'第 '+val.index+' 組':number(val)}</b></div>`
    }).join('')}</div>`,'','','medium')
}
function header(title,sub,tools=''){
  return `<div class="pagehead"><div><h1>${e(title)}</h1>${sub?`<p>${e(sub)}</p>`:''}</div><div class="headbuttons">${tools}</div></div>`
}
function equipmentActions(){
  const g=current()
  if(!g.canOperate)return ''
  return g.linked?button('advanced','進階工具','settings','quiet',dis(g.active)):g.reserved?'':button('manual','編輯資料','edit','',dis(g.active))
}
function deck(){
  const g=current(),slots=value('deck')?.slots,sp=value('sp')?.slots
  const names=['A','火','水','森']
  const review=slots?.filter(c=>c.review).length||0
  const policy=store.choice.sp
  return `${header('主卡組與 SP',g.character+' · 已裝備的遊戲資料',equipmentActions())}
  <div class="loadout-grid"><section class="panel">
    ${cardHead('主卡組'+(slots?' '+value('deck').index:''),badge(slots?slots.filter(i=>i.name).length+' / 13 張'+(review?' · '+review+' 待覆核':''):'待更新',review?'amber':''))}
    ${slots?`<div class="cardsgrid">${names.map((name,index)=>{
      const group=index===0?[slots[0]]:slots.slice(1+(index-1)*4,1+index*4)
      return `<div class="cardrow group${index}"><div class="element">${name}</div>${group.map(card=>`<div class="realcard ${!card.name?'absent':''}">
        <div class="cardface">${thumb(card.thumb)}${card.rarity?badge(card.rarity,'rarity'):''}</div>
        <div class="caption${card.review?' review':''}">${e(card.name||'待確認')}${card.review?'<small>待覆核</small>':''}</div>
      </div>`).join('')}${!index?`<div class="aceinfo"><small>ACE</small><b>${e(group[0].name||'待確認')}</b><p>袋內卡片 &nbsp; ${number(value('bag'))} / ${number(value('bagLimit'))}</p></div>`:''}</div>`
    }).join('')}</div>`:emptyRow('未有卡組資料')}
    <p class="fine">${stamp('deck',true)}</p>
    ${review?hint('標示「待覆核」的卡片有遮擋或文字不清。重新同步或匯入完整卡組截圖可更新辨認結果。','warn'):''}</section>
    <div class="stack"><section class="panel">${cardHead('SP 裝備'+(sp?' '+value('sp').index:''))}
    <div class="skill-list">${sp?sp.map(s=>{
      const active=g.strategies.find(row=>row.id===policy)?.priority.includes(s.id)
      return `<div class="skill-row"><span class="skillpic">${thumb(s.thumb,'sp')}</span><div><small>位置 ${s.slot}</small><b>${e(s.name||'待確認')}</b></div>${active?badge('可使用','mint'):''}</div>`
    }).join(''):emptyRow('未有技能資料')}</div>
    <p class="fine">${stamp('sp',true)}</p></section>
    <section class="panel">${cardHead('刷關策略',navLink('farm','查看設定'))}<div class="policy">${ico('sp',18)}${e(strategyLabel(policy))}</div>
    <p>只在戰鬥畫面核對到相符的技能和可用狀態時發動。同步及設定策略都不會替換遊戲內的卡片或 SP。</p></section></div>
  </div>`
}
function segment(key,items,selected){
  return `<div class="segment">${Object.entries(items).map(([value,title])=>`<button data-act="${key}" data-value="${value}" aria-pressed="${value===selected}">${e(title)}</button>`).join('')}</div>`
}
function stageGrid(){
  const g=current(),event=store.filter==='event'
  const quests=g.catalogue.filter(q=>q.event===event)
  const picked=q=>q.id===store.choice.id
  if(!event)return `<div class="normal-list">${quests.map(q=>`<button class="stage" data-act="stage" data-id="${e(q.id)}" aria-pressed="${picked(q)}" ${dis(g.active)}>
    <i>${picked(q)?ico('check',15):''}</i><span><b>${e(q.title)}</b><small>${e(q.jp)}</small></span><span class="row-price">${ico('energy',14)}${q.stp} STP</span>
    </button>`).join('')}</div>`
  const lists=new Map()
  const key=(name,at)=>name+'@'+at
  const scan=g.activities
  for(const row of scan.rows||[]){
    const k=key(row.title,row.until)
    if(!lists.has(k))lists.set(k,{...row,items:[]})
  }
  for(const q of quests){
    const k=key(q.jp,q.until)
    if(!lists.has(k))lists.set(k,{title:q.jp,until:q.until,locked:[],items:[],status:'import'})
    lists.get(k).items.push(q)
  }
  const closed=r=>r.until&&Date.parse(r.until)<=Date.now()
  const rank=r=>closed(r)?2:r.items.length?0:1
  const rows=[...lists.values()].sort((a,b)=>rank(a)-rank(b))
  const usable=rows.filter(row=>!closed(row)&&row.items.length).length
  const stamp=scan.at?(scan.source==='record'?'實機紀錄':'上次掃描')+' · '+date(scan.at):'尚未掃描'
  return `<div class="scanbar"><span>${ico('clock',14)} ${stamp}</span>${g.canOperate&&g.linked?button('events','只掃描活動','refresh','text-btn',dis(g.active)):'<b>'+usable+' / '+rows.length+' 個可用</b>'}</div>
    <div class="event-list">${rows.map(row=>{
      const ended=closed(row),ok=row.items.length&&!ended
      const tag=ended?'已截止':ok?row.status==='import'?'手動核對':'可選關':row.status==='special'?'特殊 · 待核對':'待核對'
      const expires=row.until?date(row.until,true)+' 截止':'未能核對時限'
      return `<article class="mission ${ok?'available':''}"><div class="section-head"><h3>${e(row.title)}</h3>${badge(tag,ok?'mint':ended?'':'amber')}</div>
        <div class="expiry">${e(expires)}</div>
        ${row.items.length?`<div class="difficulties">${row.items.map(q=>`<button class="difficulty" data-act="stage" data-id="${e(q.id)}" aria-pressed="${picked(q)}" ${dis(g.active||q.unlock||ended)}>
          <b>${e(q.level)}</b><small>${ico('energy',14)}${q.stp} STP</small>${picked(q)?ico('check',16):''}</button>`).join('')}</div>`:''}
        ${row.locked?.length?`<div class="gates">${ico('lock',14)}<span>另有 ${row.locked.length} 個難度未解鎖</span>${row.locked.map(n=>`<span>★ ${number(n)}</span>`).join('')}</div>`:''}
        ${!ok&&!ended?`<p class="fine">${row.status==='special'?'尚未辨認到標準入口與名稱，已略過。':'未能同時核對活動名稱、難度及 STP，下次同步會再讀取。'}</p>`:''}</article>`
    }).join('')||emptyRow(g.linked?'同步遊戲後，這裡會顯示角色可見的活動。':'綁定角色並完成首次同步後，這裡會顯示活動。')}</div>
    <p class="fine">按本地時間顯示。清單來自遊戲可見的活動頁，實跑前會再核對入口和消耗。</p>`
}
function strategyLabel(key){
  return current()?.strategies.find(s=>s.id===key)?.label||'舊策略'
}
function strategyOptions(g,c,locked){
  const render=s=>`<button class="sp-option" data-act="sp" data-mode="${e(s.id)}" aria-pressed="${c.sp===s.id}" ${dis(locked||!s.enabled)}>
    <i></i><span>${e(s.label)}${!s.enabled||c.sp===s.id?`<small>${e(s.reason||s.description)}</small>`:''}</span>${s.enabled?'':ico('lock',14)}</button>`
  const extra=g.strategies.filter(s=>!s.enabled)
  return `<div class="options">${g.strategies.filter(s=>s.enabled).map(render).join('')}
  ${extra.length?`<details class="extras"><summary>未解鎖策略 · ${extra.length}${extra.some(s=>s.id==='wcombo')?'（含 W 合體）':''}</summary>${extra.map(render).join('')}</details>`:''}</div>`
}
function choicePanel(){
  const g=current(),q=chosen(),c=store.choice
  if(!q)return `<section class="panel plan">${cardHead('本次設定')}
    ${hint('預設關卡已截止或未能核對，請重新選關。輪數已重設為 1 輪，SP 預設關閉。','warn')}</section>`
  if(!g.active&&store.filter==='event'&&!q?.event)return `<section class="panel plan">${cardHead('本次設定')}${emptyRow('未有可核對的活動難度。請先同步遊戲，或切換至普通關卡。')}
    ${button('category','查看普通關卡','arrow','wide',pick('value','normal'))}</section>`
  const stp=value('stp'),cost=q.stp*c.count
  const problem=q.expired?'活動已截止，只可試跑。':!g.linked?(store.cloud?'請先綁定角色，系統會在實際操作時學習選單。':'租戶未綁定手機，可先離線檢查關卡。'):
    stp!=null&&stp<cost?'上次記錄的體力可能不足。每輪出發前會再核對，不會用龍石補充。':''
  const locked=!g.canOperate||!!g.active
  return `<section class="panel plan">
    ${cardHead('本次設定',!g.canOperate?badge('只供檢視'):button('prefs','儲存預設','save','text-btn',dis(locked)))}
    ${!g.active&&g.prefs.id!==c.id&&entry(g.prefs.id)?button('restore','載入預設 · '+stageName(entry(g.prefs.id)),'refresh','text-btn restore'):''}
    <div class="picked"><small>${e(g.character)} &nbsp; / &nbsp; ${q.event?'活動':'普通地下城'}</small><b>${e(stageName(q))}</b></div>
    <div class="splitline countrow"><b>刷關輪數</b><div class="count">${iconBtn('less','minus','減少一輪',dis(locked||c.count<=1))}
      <input type="number" aria-label="刷關輪數" min="1" max="${g.limit}" value="${c.count}" id="runs" ${dis(locked)}>
      ${iconBtn('more','plus','增加一輪',dis(locked||c.count>=g.limit))}</div></div>
    <div class="splitline total"><small>預計消耗</small><b>${number(cost)} STP</b></div>
    <div class="splitline"><small>上次體力</small><span>${number(stp)} / ${number(value('capacity'))}</span></div>
    <div class="divider"></div><div class="splitline"><b>SP 策略</b>${navLink('deck','查看裝備')}</div>
    ${strategyOptions(g,c,locked)}
    ${store.cloud?`<div class="splitline"><small>角色視覺記憶</small><span>${number(g.router.verified)} 個已核對步驟</span></div>`:''}
    ${problem?hint(problem):''}
    ${g.canOperate?`<div class="planbuttons">${button('run','啟動刷關','play','primary wide',dis(!g.linked||q.expired||locked))}${button('preview',store.cloud?'檢查記憶':'離線試跑','eye','wide',dis(locked))}</div><small class="center">${store.cloud?'只查已核對的步驟，不啟動手機或呼叫模型。':'試跑只檢查選單路線，無需開機。'}</small>`:''}</section>`
}
function farm(){
  const g=current()
  return `${header('刷關控制',g.character+' · '+g.name+' · 每次最多 '+g.limit+' 輪',
    g.canOperate&&g.linked?button('advanced','進階工具','settings','quiet',dis(g.active)):'')}
    <div id="live">${g.active?livePanel(g.active):''}</div>
    <div class="farm-grid"><div class="stack"><section class="panel routes">
    ${cardHead('選擇關卡',segment('category',{event:'活動',normal:'普通'},store.filter))}
    ${stageGrid()}</section>
    ${g.history.length?`<section class="panel last-result">${cardHead('上次執行',navLink('history','全部紀錄'))}${logTable(g.history.slice(0,1),true)}</section>`:''}</div>
    ${choicePanel()}</div>`
}
function setCount(n){
  store.choice.count=Math.min(current().limit,Math.max(1,Math.round(Number(n)||1)))
  const box=$('.plan')
  if(box)box.outerHTML=choicePanel()
}
function logTitle(j){
  if(['sync','refresh','link','events'].includes(j.action))return actions[j.action]
  return (j.action==='preview'?'試跑 · ':'')+(j.target||stageName(entry(j.id)))
}
function logResult(j){
  return badge(results[j.result]||'待確認',j.result==='success'?'mint':j.result==='error'?'rose':j.result==='incomplete'?'amber':'')
}
function eventStream(j,limit=70){
  return `<div class="timeline">${(j.events||[]).slice(-limit).reverse().map(row=>`<div class="logline ${['warn','good'].includes(row.tone)?row.tone:''}">
    <time>+${pad(Math.floor(row.t/60))}:${pad(row.t%60)}</time><span>${e(row.text)}</span></div>`).join('')||emptyRow('正在等候執行紀錄…')}</div>`
}
function routeInfo(j){
  const r=j.route
  if(!r)return ''
  const names={login:'登入',lobby:'角色首頁',events:'活動與選關',inventory:'卡組與 SP',results:'結算',battle:'對局',loading:'載入中',recovery:'重新觀察'}
  const source=r.source==='local'?(r.handler==='battle'?'OpenCV · Poker Engine':store.cloud?'Worker 畫面核對':'本機畫面辨認'):r.source?.startsWith('systemone')?'System One（舊紀錄）':r.source==='disagreement'?'判斷不一致':'本機視覺規則'
  return `<div class="route-info"><b>${e(names[r.handler]||'待確認')}</b><span>${source}</span>${r.frames?`<span>連續 ${number(r.frames)} 幀 · ${number(r.span)} ms</span>`:''}
    ${j.routes?.recovery?`<span>重新觀察 ${number(j.routes.recovery)} 次</span>`:''}
    ${store.cloud?`<span>記憶命中 ${number(j.routes?.memory||0)} 次 · Gemini ${number(j.routes?.vision||0)} 次</span>`:''}
    ${j.routes?.codex?`<span>Codex ${number(j.routes.codex)} 次 · 操作回覆 ${number(j.routes.agentInputs||0)} 次</span>${isAdmin()?button('recoveries','查看決策','book','quiet',pick('job',j.job)):''}`:''}</div>`
}
function cloudLink(){
  if(!isAdmin())return ''
  return '<a class="btn clousd-console" href="https://clousd.com/app/devices.php" target="_blank" rel="noopener noreferrer">開啟 Clousd 控制台 '+ico('arrow',16)+'</a>'
}
const playHelp={verify:'請在 Google 完成額外驗證。',consent:'請在雲手機核對 Google 提示，DP 免費安裝，毋須付款。',manual:'請在雲手機核對商店或遊戲畫面。',account:'Google 帳戶或登入欄位未能核對，程式已停止輸入。'}
const playProgress={checking:'檢查已安裝的遊戲',store:'開啟 Google Play',login:'登入 Google Play',install:'下載及安裝日版遊戲',open:'啟動並核對遊戲',opened:'Dragon Poker 已啟動'}
function playPanel(g,j){
  const admin=isAdmin(),step=j.playStep,help=playHelp[step],opened=step==='opened'&&j.phase==='handoff'
  const pos=opened?3:step==='open'?2:step==='install'?1:0
  const title=help?(admin?'需要管理員核對':'等待管理員處理'):playProgress[step]||'正在準備遊戲'
  const steps=['Google Play','安裝 DP','開啟遊戲'].map((name,i)=>
    `<li class="${i<pos?'done':i===pos?'now':''}"><i>${i<pos?ico('check',14):i+1}</i>${name}</li>`).join('')
  const prompt=help?(admin?help+' 完成後按「繼續設定」。請勿在網站輸入密碼或驗證碼。':'管理員會處理雲手機上的提示。你可以留在此頁查看進度。'):
    opened?(admin?`請在遊戲內完成引繼，確認已進入 ${e(g.character)} 的角色首頁後再同步。`:'正在等候管理員完成遊戲引繼，確認後會自動同步角色資料。'):
    'Drapo 會自動登入、安裝及啟動日版遊戲。'
  return `<div class="handoff play-setup${help?' attention':''}" role="status">
    <b>${e(title)}</b><ol class="play-steps">${steps}</ol>
    <p>${prompt}</p>
    ${admin&&(help||opened)?`<div class="cloud-unit"><span>${ico('phone',16)}${e(g.setupLabel)}</span>${cloudLink()}</div>`:''}
    ${admin&&help?button('resume-play','繼續設定','play','primary',pick('job',j.job)):''}
    ${admin&&opened?button('home-ready','已在角色首頁，核對並同步','check','primary',pick('job',j.job)):''}
    <small>設定和引繼合計等候 10 分鐘。逾時會嘗試關機，下次沿用原機。</small></div>`
}
const vmosLink=()=>'<a class="btn clousd-console" href="https://cloud.vmoscloud.com/" target="_blank" rel="noopener noreferrer">開啟 VMOSCloud '+ico('arrow',16)+'</a>'
function switchVmos(t){
  return store.cloud&&isAdmin()&&t.canSwitchVmos&&t.enabled?
    button('provider','改用 VMOS','phone','primary',pick('id',t.id)+' '+pick('provider','vmos')+' '+dis(t.busy||t.active)):''
}
function vmosTime(t){
  if(!t.leaseUntil)return '24 小時 · 不續租'
  const time=new Date(t.leaseUntil).toLocaleString('zh-HK',{timeZone:'Asia/Hong_Kong',month:'numeric',day:'numeric',hour:'2-digit',minute:'2-digit',hour12:false})
  return '香港時間 '+time+(Date.parse(t.leaseUntil)<=Date.now()?' 已到期':' 到期')
}
function vmosPrompt(g){
  const status=g.vmosSetup
  const blocked=status==='uncertain'||Date.parse(g.leaseUntil)<=Date.now()
  const notes={
    new:'預裝日版 Dragon Poker。首次確認後才會扣款 US$1。請提前準備遊戲引繼資料。',
    locate:'核對已送出的訂單，繼續同一部日租機。不會重複扣款。',
    restoring:'已送出還原請求。繼續核對原批次，不會再次還原。',
    uncertain:'還原結果未明，請先在 VMOSCloud 核對原批次。已停止派工。',
    existing:'沿用已引繼的原機，只核對角色和同步資料。不會再次引繼或還原。',
    assigned:'使用已還原的專屬手機，繼續引繼或核對遊戲首頁。'
  }
  return `<section class="panel onboarding"><div><h2>${e(g.character)} · VMOS 香港 V08</h2>
    <p>${e(g.canLink?notes[status]:'等待指定的管理員完成角色綁定。')}</p>
    <small>${e(vmosTime(g))} · 請在租期結束前安排角色轉出</small></div>
    ${g.canLink&&!blocked?button('link',status==='new'?'核對日租安排':status==='existing'?'接回原機':'繼續原工作','link','primary'):''}
    ${g.canLink&&blocked?vmosLink():''}</section>`
}
async function vmosSetup(t){
  if(!isAdmin()||!store.cloud||!t||t.busy)return
  const switching=!!t.canSwitchVmos
  popup('VMOSCloud · 香港 V08',`<p role="status">正在由東京 Worker 核對已授權的原機、備份和日租報價…</p>
    ${hint('查詢期間不會下單、開啟 ADB 或更改原機。')}`)
  const panel=$('#dialog-form')
  const {devices,offer}=await api('/api/admin/devices?provider=vmos')
  if(!panel.isConnected||panel!==$('#dialog-form'))return
  const ready=offer?.available&&offer.price===100
  const rows=devices.map(d=>`<label class="vm-option"><input type="radio" required name="device" value="${e(d.id)}">
    <span><b>接回已引繼的原機</b><small>${e(d.label)} · 不再扣費</small></span></label>`).join('')
  const state=!offer?'備份或報價未能核對，暫停新租。':!offer.stock?'香港 V08 暫時缺貨。':!ready?'VMOS 餘額不足，不會自動增值。':''
  const device=`<label class="vm-option"><input type="radio" required name="device" value="new" ${dis(!ready)}>
    <span><b>新租 V08 · 24 小時 · US$1</b><small>Android 13 · 還原已預裝遊戲的母機備份 · 不續租</small></span></label>`
  popup('VMOSCloud · '+t.name,`<input type="hidden" name="target" value="${e(t.id)}">
    <input type="hidden" name="revision" value="${t.revision}"><input type="hidden" name="provider" value="vmos">
    <input type="hidden" name="owner" value="${store.u.id}">
    ${t.linked?'<input type="hidden" name="replace" value="yes">':''}
    <div class="cloud-plan"><div>${ico('phone',23)}<span><b>香港 V08 · ${e(t.character)}</b><small>持有人 · ${e(store.u.username)}</small></span></div>
    ${offer?`<span>VMOS 餘額 US$${(offer.balance/100).toFixed(2)}</span>`:''}</div>
    <div class="vm-choices">${device}${rows}</div>
    ${state?hint(state,'warn'):''}
    ${switching?`<label class="tick"><input name="switchVmos" type="checkbox" required>保留原有 Clousd 手機「${e(t.deviceLabel||t.setupLabel)}」，將此租戶的裝置預留改為 VMOS。原機不會被清除或轉給別人。</label>`:''}
    ${t.linked?hint('請先從原機取得引繼資料。換機過程會暫停刷關，只有同一角色能完成綁定。','warn'):''}
    ${devices.length?hint('接回原機前，請先核對到期時間和遊戲角色「'+t.character+'」。若名稱不同，請在「租戶管理」為該角色新增租戶。','warn'):''}
    ${hint('這一步只預留裝置。新租機須在下一步確認費用。')}`,
    ready||devices.length?'預留 VMOS 手機':'','reserve')
}
function vmosHandoff(g,j){
  const prior=j.alreadySent||g.vmosSetup==='existing'||!g.canTransfer
  return `<div class="handoff">
    <b>${prior?'核對 VMOS 原機角色':'在 VMOS 專屬手機完成引繼'}</b>
    <div class="cloud-unit"><span>${ico('phone',17)}VMOS 香港 V08 · ${e(vmosTime(g))}</span>${vmosLink()}</div>
    <p>${prior?'請直接進入已引繼角色的遊戲首頁。不要再次送出引繼。':'請在日版遊戲標題頁選「機種変更はこちらから」，在遊戲內完成引繼。'}等候期間暫停讀取畫面。看見 ${e(g.character)} 的首頁${j.checkDownload?'或已引繼後的 923 MB 下載提示':''}後再確認。限時 10 分鐘。</p>
    ${button('home-ready',j.checkDownload?'已完成引繼，核對遊戲畫面':'已在角色首頁，核對並同步','check','primary',pick('job',j.job))}</div>`
}
function vmosConfirmation(g,link){
  const fresh=link&&g.vmosSetup==='new'
  return `${link&&g.canTransfer?`<label class="tick"><input type="checkbox" name="vmosTransfer" checked>核對遊戲的空白引繼欄後，讓我在本頁加密提交引繼資料。取消勾選可自行在 VMOSCloud 操作。</label>`:''}
    ${link&&g.canDownload?`<label class="tick"><input type="checkbox" name="vmosDownload">允許一次已核對的 923 MB 下載及領取已識別的免費登入獎勵。</label>`:''}
    ${link&&g.vmosSetup==='existing'?hint('已引繼原機只會核對角色。請在 VMOSCloud 將遊戲停在正確角色首頁。'):''}
    <label class="tick"><input type="checkbox" name="${fresh?'rentVmos':'useVmos'}" required>${fresh?
      '我確認以 VMOS 餘額 US$1 租用一部香港 V08，還原專用備份，不續租。':
      '我確認沿用這部專屬 VMOS 手機，不會建立其他手機。'}</label>`
}
async function checkRole(g,job){
  if(!isAdmin()||!g.canLink||g.active?.phase!=='role'||g.active.job!==job)return
  const offer=await api(path(g.id,'role'))
  if(g!==current()||job!==offer.job)return
  popup('核對遊戲角色',`<p>請照下方遊戲名牌輸入完整角色名。只有與租戶登記完全相同，且再次核對原機畫面後，才會綁定。</p>
    <img class="vm-tag" src="data:image/png;base64,${e(offer.tag)}" alt="遊戲角色名牌">
    ${label('遊戲顯示的角色名稱','<input name="character" autocomplete="off" required maxlength="32" spellcheck="false">')}
    <input type="hidden" name="token" value="${e(offer.token)}"><input type="hidden" name="job" value="${e(job)}">
    ${hint('若角色不符或名牌不清楚，請關閉並停止工作。','warn')}`,'核對名稱','role')
  modal.expiry=setTimeout(()=>dismiss(),Math.max(0,offer.expires*1000-Date.now()))
}
function canTransfer(g,job){
  return store.cloud&&isAdmin()&&g?.provider==='vmos'&&g.canLink&&g.active?.job===job&&!g.active.stopping&&g.active.action==='link'&&
    g.active.phase==='transfer'&&g.active.transferStep==='input'
}
async function transferForm(g,job){
  if(!canTransfer(g,job))return
  if(!window.isSecureContext||!crypto.subtle)throw new Error('請用支援加密的瀏覽器，以 HTTPS 開啟 Drapo。')
  const offer=await api(path(g.id,'transfer'))
  if(!canTransfer(g,job)||g!==current()||job!==offer.job)throw new Error('工作已更新，請核對引繼進度。')
  const spki=Uint8Array.from(atob(offer.publicKey),c=>c.charCodeAt(0))
  const key=await crypto.subtle.importKey('spki',spki,{name:'RSA-OAEP',hash:'SHA-256'},false,['encrypt'])
  if(key.algorithm.modulusLength!==3072)throw new Error('無法核對本次加密設定。')
  const input='type="password" required maxlength="96" autocomplete="one-time-code" autocapitalize="off" spellcheck="false" data-private'
  popup('遊戲引繼 · '+g.character,`<div class="review"><div class="splitline"><span>租戶</span><b>${e(g.name)}</b></div>
    <div class="splitline"><span>指定角色</span><b>${e(g.character)}</b></div></div>
    ${label('引繼 Key · PassKey',`<input ${input} autofocus placeholder="舊手機發出的引繼碼">`,'在舊機「メニュー → ヘルプ → 機種変更 → パスキー発行」取得。')}
    ${label('引繼 Password · 密碼',`<input ${input} placeholder="發出引繼碼時設定的遊戲密碼">`)}
    ${hint('瀏覽器會為今次工作加密。只送至這次 VMOS Worker，貼上後會清空剪貼簿。輸入法仍可能留下歷史紀錄。請勿輸入 Google 或 Drapo 密碼。')}
    <label class="tick"><input type="checkbox" required>我確認資料屬於 ${e(g.character)}，授權送出並完成遊戲換機。舊手機可能無法再登入。</label>`,
    '加密提交並引繼','transfer')
  const form=$('#dialog-form')
  form.autocomplete='off'
  form.delivery={job,key,token:offer.token,expires:offer.expires}
  modal.expiry=setTimeout(()=>{
    if(form===modal.querySelector('form')){dismiss();showToast('引繼輸入已逾時，請查看工作進度。',true)}
  },Math.max(0,offer.expires*1000-Date.now()))
}
async function sendTransfer(form){
  const g=current(),delivery=form.delivery
  if(!delivery||g?.id!==form.dataset.tid||!canTransfer(g,delivery.job)||Date.now()>=delivery.expires*1000){
    dismiss()
    throw new Error('今次引繼輸入已結束。')
  }
  const encoder=new TextEncoder(),fields=[...form.querySelectorAll('[data-private]')]
  if(!form.reportValidity())return
  if(fields.length!==2||fields.some(f=>!/^[!-~]{1,96}$/.test(f.value))){
    throw new Error('請核對引繼資料，限 1 至 96 個半形英數或符號，不可含空白。')
  }
  const label=encoder.encode(`drapo-transfer-v1/${delivery.job}/${delivery.token}`)
  const data=encoder.encode(JSON.stringify(fields.map(f=>f.value)))
  for(const f of fields)f.value=''
  let cipher
  try{
    const encrypted=await crypto.subtle.encrypt({name:'RSA-OAEP',label},delivery.key,data)
    cipher=btoa(String.fromCharCode(...new Uint8Array(encrypted)))
  }catch{
    throw new Error('瀏覽器未能加密，沒有提交。請重新輸入。')
  }finally{data.fill(0)}
  if(!form.isConnected||g!==current()||!canTransfer(g,delivery.job))throw new Error('引繼已變更，沒有送出。')
  dismiss()
  await api(path(g.id,'transfer/submit'),{job:delivery.job,token:delivery.token,cipher,confirmed:true})
  if(g===current()&&canTransfer(g,delivery.job)){
    g.active.transferStep='sending'
    render()
    showToast('已加密提交，正在等候手機確認。')
    schedulePoll(350)
  }
}
function handoffPanel(g,j){
  if(g.provider==='vmos')return vmosHandoff(g,j)
  const cloud=!!g.cloudSetup&&isAdmin()
  const storeStep=j.installNeeded?`<p>在 Google Play 登入並安裝 asobism 的「ドラゴンポーカー」。登入後找不到遊戲時可重開商店頁。安裝後如未自動啟動，請按「プレイ」。</p>
      ${button('open-store','重開商店頁','refresh','narrow',pick('job',j.job))}`:''
  return `<div class="handoff">
    <b>${j.installNeeded?'先在雲手機安裝 Dragon Poker':'請到專屬裝置完成引繼'}</b>
    ${cloud?`<div class="cloud-unit"><span>${ico('phone',17)}${e(g.setupLabel)}</span>${cloudLink()}</div>
      ${storeStep}`:''}
    <p>在遊戲標題頁選「機種変更はこちらから」，於遊戲內輸入代碼和密碼。看見 ${e(g.character)} 的首頁後才按下方按鈕。等候上限為 10 分鐘。</p>
    ${button('home-ready','已在角色首頁，核對並同步','check','primary',pick('job',j.job))}</div>`
}
function livePanel(j){
  const g=current(),run=j.action==='run'
  const elapsed=Math.max(0,Math.floor((Date.now()-Date.parse(j.started))/1000))
  return `<section class="panel livecard">
    <div class="section-head"><h2><i class="pulse"></i>${e(logTitle(j))} · ${j.stopping?(j.stopping==='finish'?'本輪後停止':'正在停止'):g.provider==='vmos'&&j.phase==='off'?'已關閉 ADB':phases[j.phase]||'準備中'}</h2>
    ${g.canOperate&&j.action!=='refresh'?`<div class="actions">${run?button('finish','本輪後停止','flag','',dis(j.stopping)):''}
    ${button('stop','立即停止','stop','danger',dis(j.stopping==='stop'))}</div>`:''}</div>
    <div class="facts"><span>${e(g.character)} · ${duration(elapsed)}</span>${run?`<span>完成 ${number(j.done)} / ${number(j.count)} 輪</span><span>確認出牌 ${number(j.verified)} / ${number(j.sent)} 手</span><span>${e(strategyLabel(j.sp))}</span>`:''}</div>
    ${run?`<progress value="${j.done}" max="${j.count}"></progress>`:''}
    ${store.cloud&&isAdmin()&&j.action==='link'&&g.provider==='clousd'?hint('這次工作使用 Clousd。若要改用 VMOS，請先停止工作並等候關機，再於帳號總覽選「改用 VMOS」。'):''}
    ${j.action==='link'&&g.managedPlay&&['play','handoff'].includes(j.phase)&&!j.stopping?playPanel(g,j):''}
    ${g.canLink&&isAdmin()&&j.phase==='role'&&!j.stopping?`<div class="handoff"><b>請核對遊戲角色名牌</b><p>首次綁定需要確認顯示名稱。請在三分鐘內完成。</p>${button('role-check','核對角色名稱','check','primary',pick('job',j.job))}</div>`:''}
    ${canTransfer(g,j.job)?`<div class="handoff"><b>已核對 VMOS 上的空白引繼欄</b><p>只接受這次工作的加密提交。限時 10 分鐘。</p>${button('transfer','填寫遊戲引繼資料','key','primary',pick('job',j.job))}</div>`:''}
    ${j.action==='link'&&!g.managedPlay&&j.phase==='handoff'&&g.canLink&&!j.stopping?handoffPanel(g,j):''}
    ${routeInfo(j)}
    ${eventStream(j,4)}
    <p class="fine">關閉瀏覽器後工作仍會繼續。${['run','sync','link','events'].includes(j.action)?g.provider==='vmos'?'工作結束時會關閉 ADB。日租機保留至到期，不會續租。':g.provider==='adb'?'完成後只會釋放連線，自管裝置不會關機。':'結束時會嘗試關機並核對電源。':''}</p>
    </section>`
}
function logTable(rows,simple=false){
  if(!rows.length)return emptyRow('尚未有執行紀錄')
  return `<div class="logs ${simple?'simple':''}">${rows.map(j=>`<button data-act="log" data-job="${e(j.job)}" class="logrow">
    <span class="logicon ${j.action}">${ico(({run:'run',preview:'eye',sync:'cards',refresh:'phone',link:'link',events:'refresh'})[j.action])}</span>
    <span class="loginfo"><b>${e(logTitle(j))}</b><small>${date(j.started)} &nbsp; · &nbsp; ${duration(j.seconds)}</small></span>
    <span class="logmsg">${e(j.message)}</span>
    <span class="logcount">${j.action==='run'?number(j.done)+' / '+number(j.count)+' 輪':actions[j.action]}</span>
    ${logResult(j)}${ico('next',15)}</button>`).join('')}</div>`
}
function historyPage(){
  const g=current()
  const rows=g.history.filter(j=>store.logFilter==='all'||j.action===store.logFilter)
  const agent=isAdmin()?button('recoveries','Agent 紀錄','book'):''
  return `${header('執行紀錄',g.character+' · 最近 40 次工作，包括桌面版已匯入的紀錄',agent+button('reload','重新載入','refresh'))}
    <section class="panel">${segment('log-filter',{all:'全部',run:'刷關',preview:'試跑',sync:'同步',link:'引繼',events:'活動',refresh:'裝置'},store.logFilter)}${logTable(rows)}</section>`
}
const agentChoices={wait:'等候',rescan:'重讀',stop:'停止',close:'關閉提示',later:'稍後處理',back:'返回',retry:'重試連線',next:'下一頁',
  play_1:'打出第 1 格',play_2:'打出第 2 格',play_3:'打出第 3 格',play_4:'打出第 4 格'}
const agentOutcomes={resumed:'已回到選單',played:'已確認上場',pending:'未有結果',expired:'已逾時',superseded:'本機已接手',
  target_changed:'畫面改變',identity_lost:'角色不符',ack_unknown:'未收到回覆',unchanged:'畫面未變',unverified:'未核實結果',
  cancelled:'已取消',blocked:'已攔截',invalid:'回覆無效',unavailable:'呼叫失敗',timeout:'呼叫逾時',stop:'已停止',wait:'等候',rescan:'重讀'}
const agentScenes={turn:'出牌回合',notice:'公告',guide:'操作說明',connection_error:'連線錯誤',loading:'載入中',transition:'轉場',
  maintenance:'維護',protected:'受保護提示',unknown:'未能辨認'}
function agentRecord(r){
  const first=r.events[0],ctx=first.context,act=r.action,hand=r.reason==='unreadable_turn'
  const reply=r.events.find(x=>x.event==='ack'),validated=r.events.find(x=>x.event==='validated')
  const change=r.events.find(x=>x.event===(hand?'result':'changed'))
  const proposed=agentChoices[r.choice]||'未收到操作建議'
  const executed=!act?'沒有送出':(act.op==='swipe'?'滑動':'點擊')+` (${act.x}, ${act.y})`+(act.op==='swipe'?` → (${act.x2}, ${act.y2})`:'')
  const state=agentOutcomes[r.outcome]||'待確認'
  const evidence=(data,title,showAction=false)=>{
    if(typeof data!=='string'||!/^data:image\/png;base64,[A-Za-z0-9+/=]+$/.test(data))return ''
    const [width,height]=hand?[512,148]:[480,780]
    const tap=showAction&&act?.op==='tap'&&Number.isInteger(act.x)&&Number.isInteger(act.y)
    const marker=tap?`<circle cx="${act.x/2-30}" cy="${act.y/2-190}" r="34" fill="none" stroke="#65ebc0" stroke-width="6"/>`:
      showAction&&hand&&Number.isInteger(validated?.slot)?`<rect x="${(validated.slot-1)*128+13}" y="75" width="102" height="68" rx="10" fill="none" stroke="#65ebc0" stroke-width="3"/>`:''
    return `<figure><button type="button" data-act="zoom-evidence" title="放大或縮小" aria-pressed="false" aria-label="${title}">
      <svg viewBox="0 0 ${width} ${height}" role="img"><image href="${data}" width="${width}" height="${height}"/>${marker}</svg></button>
      <figcaption>${title}</figcaption></figure>`
  }
  const row=(label,value)=>`<div class="case-row"><span>${e(label)}</span><b>${e(value)}</b></div>`
  const ranks=values=>(values||[]).map(n=>[null,'A',2,3,4,5,6,7,8,9,10,'J','Q','K'][n]||'·').join('  ')
  const info=first.window||{}
  const when=r.latencyMs==null?'未有回覆':(r.latencyMs/1000).toFixed(2)+' 秒'
  return `<details class="agent-case">
    <summary><span><small>${date(r.at,true)} · ${e(actions[r.operation])} · ${when}</small>
      <b>${hand?'牌點未能辨認':'選單停滯'} · ${e(proposed)}</b></span>
      ${badge(state,r.verified?'mint':r.outcome==='pending'?'':'amber')}</summary>
    <div class="case-body">
      <div class="agent-images ${hand?'hand':''}">${evidence(first.image,'送出判讀') }${evidence(validated?.image,'操作前覆核',true)}${evidence(change?.image,'操作後')}</div>
      ${row('模型',[ctx.model,ctx.tier,ctx.effort].filter(Boolean).join(' · '))}
      ${row('判讀',agentScenes[r.scene]||'未取得分類')}
      ${info.frames?row('連續觀察',info.frames+' 幀 · '+info.span+' ms'):''}
      ${hand?row('場上牌位',ranks(ctx.field))+row('四張手牌',ranks(ctx.hand))+
          row('倒數格數',ctx.ticks+(validated?' → '+validated.ticks:''))+
          '<small>· 表示空位或未辨認的牌點。</small>':''}
      ${row('可選目標',Object.keys(first.targets).map(k=>agentChoices[k]||k).join('、')||'只觀察')}
      ${row('建議',proposed)}
      ${row(r.acknowledged?'已執行':'操作意圖',executed)}
      ${row('手機回覆',reply?'已收到 · 序號 '+reply.sequence:act?'沒有核實':'沒有操作')}
      ${hand&&Number.isFinite(change?.afterAckMs)?row('回覆至確認上場',change.afterAckMs+' ms'):''}
      ${row('核對結果',state+(r.next?' · '+r.next:''))}
      ${row('畫面特徵',ctx.pattern)}
      <small>${e(r.id)} · ${r.verified?'可用於離線回放，加入規則前仍需覆核。':'保留作診斷，不當作成功範例。'}</small>
    </div></details>`
}
async function agentHistory(job='',before=''){
  if(!isAdmin())return
  const g=current(),seq=serial,params=new URLSearchParams()
  if(job)params.set('job',job)
  if(before)params.set('before',before)
  const data=await api(path(g.id,'recoveries')+'?'+params)
  if(seq!==serial||current()?.id!==g.id||!isAdmin())return
  const total=data.cases.length,verified=data.cases.filter(c=>c.verified).length
  const ack=data.cases.filter(c=>c.acknowledged).length
  popup('Agent 紀錄',`<div class="case-heading"><b>${e(g.character)} · ${job?'本次工作':'全部工作'}</b>
    ${job||before?button('recoveries','回到最新','back','quiet'):''}</div>
    ${total?`<div class="case-summary"><span>呼叫 <b>${total}</b></span><span>操作回覆 <b>${ack}</b></span><span>已核實 <b>${verified}</b></span></div>
    <div class="actions">${button('export-cases','匯出本頁 JSONL','book','',pick('scope','all'))}
      ${button('export-cases','只匯出已核實','check','quiet',pick('scope','verified')+' '+dis(!verified))}</div>
    <div class="agent-records">${data.cases.map(agentRecord).join('')}</div>`:emptyRow('這裡還沒有 Agent 呼叫紀錄。')}
    ${data.cursor?button('recoveries','較早的紀錄','arrow','wide',pick('before',data.cursor)+' '+pick('job',job)):''}
    <small>每頁最多 20 次。匯出包含遮罩後圖片、時間、目標、操作和驗證結果。僅供離線分析，不會在手機上重播。</small>`,'','','large')
  modal.agentPage={tid:g.id,cases:data.cases}
}
function exportCases(scope){
  const data=modal.agentPage
  if(!isAdmin()||!data||current()?.id!==data.tid)return
  const rows=data.cases.filter(r=>scope==='all'||r.verified)
  if(!rows.length)return
  const link=document.createElement('a')
  link.download='drapo-'+scope+'-'+new Date().toISOString().slice(0,10)+'.jsonl'
  link.href=URL.createObjectURL(new Blob(rows.map(r=>JSON.stringify(r)+'\n'),{type:'application/x-ndjson'}))
  link.click()
  setTimeout(()=>URL.revokeObjectURL(link.href),1000)
}
function logDetail(j){
  const run=j.action==='run'
  const hasMoney=isAdmin()&&j.balanceChangeCents!=null
  popup(logTitle(j),`<div class="facts">${logResult(j)}<span>${date(j.started,true)}</span><span>${duration(j.seconds)}</span>${j.legacy?badge('桌面版'):''}</div>
    <p>${e(j.message)}</p>
    ${routeInfo(j)}
    ${run?`<div class="facts"><span>完成 ${number(j.done)} / ${number(j.count)} 輪</span><span>確認出牌 ${number(j.verified)} / ${number(j.sent)} 手</span>
      <span>${e(strategyLabel(j.sp))}</span></div>`:''}
    ${hasMoney?`<p class="fine">共用餘額變化 US$ ${(j.balanceChangeCents/100).toFixed(2)}，可能包含其他裝置或延後結算。</p>`:''}
    ${j.power?`<p class="fine">結束時手機狀態 · ${e(powers[j.power])}</p>`:''}
    ${eventStream(j)}`,'','','medium')
}
function workPhase(job){
  if(job?.stopping)return job.stopping==='finish'?'本輪後停止':'正在停止'
  if(job?.phase==='play'&&playHelp[job.playStep])return '等候管理員核對'
  if(job?.phase==='handoff'&&job.playStep==='opened')return '等候遊戲引繼'
  return phases[job?.phase]||'準備中'
}
function needsAdmin(job){
  return isAdmin()&&!job?.stopping&&((job?.phase==='play'&&!!playHelp[job.playStep])||(job?.phase==='handoff'&&job.playStep==='opened'))
}
function workBadge(job){
  return badge(workPhase(job),needsAdmin(job)?'amber':'mint')
}
function tenantSwitcher(){
  popup('切換租戶',`<div class="listbox">${store.games.map(g=>`<button type="button" class="switchrow" data-act="select-game" data-id="${g.id}">
    ${gameBadge(g)}<span class="col"><b>${e(g.character)} · ${e(g.name)}</b><small>Lv. ${number(g.level)} &nbsp; · &nbsp; ${number(g.stp)} / ${number(g.capacity)} STP</small></span>
    ${g.busy?workBadge(g.work):g.canOperate?'':badge(g.enabled?'只讀':'停用')}
    ${current()?.id===g.id?ico('check'):ico('next',16)}</button>`).join('')}</div>
    ${isAdmin()?button('new-game','新增租戶','plus','wide'):''}`)
}
function equipmentSummary(g){
  const r=g.loadout
  if(!r)return ''
  const title=r.deck?`主卡組 ${number(r.deck)} · ${number(r.named)} / 13 張`+(r.review?' · '+number(r.review)+' 待覆核':''):'主卡組待更新'
  return `<div class="tenant-loadout">
    <small>STP ${r.beforeBattle?'出發前':'更新'} · ${date(r.stpAt)}</small>
    <button type="button" data-act="view-deck" data-id="${e(g.id)}" aria-label="查看 ${e(g.character)} 的卡組與 SP">
      <span>${ico('cards',16)}<b>${title}</b>${ico('next',15)}</span>
      ${r.deck?`<span>ACE · ${e(r.ace||'待確認')}</span>`:''}
      <span>${ico('sp',16)}<b>${r.sp?'SP 裝備 '+number(r.sp):'SP 裝備待更新'}</b></span>
      ${r.skills.length?`<span class="tenant-skills">${r.skills.map((n,i)=>`<span><i>${i+1}</i>${e(n||'待確認')}</span>`).join('')}</span>`:''}
    </button></div>`
}
function costCalculator(){
  const field=(key,name,initial,max,step=.01,min=0)=>label(name,`<input type="number" name="${key}" required value="${initial}" step="${step}" min="${min}" max="${max}">`)
  popup('每月裝置成本試算',`<div id="cost-result" aria-live="polite"></div>
    <div class="inputgrid">${field('devices','裝置數量',4,4,1,1)}${field('days','每月使用日數',30,31,1,1)}
    ${field('hours','每部每日小時',3,24,.25)}
    ${label('VM 運作時間',`<select name="uptime"><option value="same">同時開，完成後停機</option><option value="split">錯開使用，最長 24 小時</option><option value="always">整月開機（30 天）</option></select>`)}
    ${field('traffic','Clousd 每月總流量 GB',0,99999)}${field('gb','每 GB 美元',2.5,100,.01)}
    ${field('price','VM 每小時美元（含 IP）',.5518,99,.0001)}
    ${field('disk','VM 儲存及其他月費（美元）',12.288,9999,.001)}</div>
    <p class="fine">Clousd 每小時 US$0.24，每機每日租金上限 US$0.80。流量費請填入實際方案。VM 預設採用東京 m8i.2xlarge、1 個 IPv4 和 128 GB gp3 的估算。</p>
    <p class="fine">假設單台 VM 有足夠效能，尚未驗證多開。未計稅、額外開機時間和 VM 出站費。只作試算，不會開機。</p>`,'','estimate','medium')
  const form=$('#dialog-form')
  const compute=()=>{
    const out=$('#cost-result')
    if(!form.checkValidity()){out.textContent='請核對各欄數值。';return}
    const n=key=>Number(form.elements[key].value)
    const hours=n('hours'),devices=n('devices'),days=n('days')
    const usage=devices*days*Math.min(.8,hours*.24)
    const data=n('gb')*n('traffic'),cloud=usage+data
    const billed={same:hours*days,split:Math.min(24,hours*devices)*days,always:720}[form.elements.uptime.value]
    const vm=billed*n('price')+n('disk')
    const money=x=>'US$ '+x.toFixed(2)
    out.innerHTML=`<div class="quote"><div><small>Clousd · 按量</small><b>${money(cloud)}</b><small>租金 ${money(usage)} ＋ 流量 ${money(data)}</small></div>
      <div><small>自管 VM · ${number(billed)} 小時</small><b>${money(vm)}</b><small>運算及 IP ＋ 儲存及其他</small></div></div>
      <p>${Math.abs(cloud-vm)<.005?'估算相同':(cloud<vm?'Clousd':'自管 VM')+' 每月約省 '+money(Math.abs(cloud-vm))}</p>`
  }
  form.addEventListener('input',compute)
  compute()
}
function tenants(){
  return `${header('租戶管理','每個租戶對應一個遊戲角色，獨立儲存狀態、設定及執行紀錄。',(store.cloud?'':button('play-settings','Google Play','key'))+button('cost','成本試算','settings')+button('new-game','新增租戶','plus','primary'))}
    <div class="tenant-grid">${store.games.map(g=>`<section class="panel tenantcard">
    <div class="section-head"><h2>${e(g.name)}</h2>${g.enabled?(g.busy?workBadge(g.work):phoneStatus(g)):badge('已停用','amber')}</div>
    <div class="who">${gameBadge(g)}<div><b>${e(g.character)}</b><small>Lv. ${number(g.level)} · 上限 ${g.limit} 輪</small></div></div>
    <div class="tenantstats"><div>${gem('stp')}<span>STP</span><b>${number(g.stp)} / ${number(g.capacity)}</b></div><div>${gem('stones')}<span>龍石</span><b>${number(g.stones)}</b></div></div>
    ${equipmentSummary(g)}
    ${g.busy?`<button type="button" class="tenant-task" data-act="view-task" data-id="${e(g.id)}">
      <i class="pulse"></i>${e(actions[g.busy])}${g.busy==='run'?' · '+number(g.work?.done)+' / '+number(g.work?.count)+' 輪':''}
      <span>${needsAdmin(g.work)?'前往處理':'查看進度'} ${ico('next',14)}</span></button>`:''}
    <p class="device">${ico('phone',15)}${g.deviceLabel?(g.provider==='vmos'?'VMOSCloud':g.provider==='adb'?'自管 ADB':'Clousd')+' · '+e(g.deviceLabel):'尚未指定裝置'}</p>
    <div class="actions">${button('view-game','查看帳號','arrow','',pick('id',g.id))}
      ${button('edit-game','設定','settings','quiet',pick('id',g.id)+' '+dis(g.busy))}
      ${!g.linked&&!g.reserved&&g.enabled?button('link-phone','安排引繼','link','quiet',pick('id',g.id)+' '+dis(g.busy)):''}
      ${g.linked&&g.enabled?button('link-phone','換機','link','quiet',pick('id',g.id)+' '+dis(g.busy)):''}
      ${switchVmos(g)}
      ${g.checkOldPhone?button('check-old','核對 Clousd 電源','refresh','',pick('id',g.id)+' '+dis(g.busy)):''}
      ${g.canRelease&&g.enabled?button('release','取消預留','close','quiet',pick('id',g.id)+' '+dis(g.busy)):''}</div>
    </section>`).join('')||emptyRow('未有租戶')}</div>`
}
function users(){
  const admins=store.admin.users.filter(u=>u.role==='admin'&&u.active).length
  return `${header('成員與權限',admins+' 位管理員 · 按租戶分配普通用戶的操作權限',button('new-user','邀請成員','plus','primary'))}
    <section class="panel userlist">${store.admin.users.map(u=>`<div class="userrow">
    <span class="usericon">${e(u.username[0].toUpperCase())}</span>
    <span class="col"><b>${e(u.username)}${u.id===store.u.id?'（你）':''}</b>
    <small>${u.role==='admin'?'管理員 · 全部租戶':'普通用戶 · '+u.tenants.length+' 個租戶'}</small></span>
    <div class="grants">${u.role==='admin'?badge('管理員','amethyst'):u.tenants.map(m=>badge((store.games.find(g=>g.id===m.id)?.name||'—')+(m.operate?' · 操作':' · 只讀'),m.operate?'mint':'')).join('')}</div>
    ${u.active?(u.needsPassword?badge('待設定密碼','amber'):badge('已啟用','mint')):badge('已停用')}
    ${u.id===store.u.id?iconBtn('account','settings','個人設定'):iconBtn('edit-user','edit','編輯 '+u.username,pick('id',u.id))}</div>`).join('')}</section>
    ${hint('可操作的成員能啟動已綁定的手機。新租 VMOS 手機只限管理員確認。只讀成員可以查看遊戲資料及執行紀錄。')}`
}
function audit(){
  return `${header('操作紀錄','最近 70 項登入、權限及遊戲操作。',button('reload','重新載入','refresh'))}
    <section class="panel auditlist">${store.admin.audit.map(row=>`<div class="auditrow"><time>${date(row.at,true)}</time>
    <span>${e(row.actor)}</span><b>${e(row.event)}</b><span>${e([row.tenant,row.note].filter(Boolean).join(' · '))}</span>
    </div>`).join('')||emptyRow('暫時沒有紀錄')}</section>`
}
function account(){
  const u=store.u
  popup('個人帳號',`<div class="who"><span class="usericon">${e(u.username[0].toUpperCase())}</span><div><b>${e(u.username)}</b>
  <small>${isAdmin()?'管理員':'普通用戶'} · ${store.games.length} 個租戶</small></div></div>
  ${button('password',u.needsPassword?'設定登入密碼':'更改密碼','key','wide')}
  ${button('logout','登出','logout','wide quiet')}
  <p class="fine">登出不會停止已啟動的工作。</p>`)
}
function changePassword(){
  const first=store.u.needsPassword
  popup(first?'設定登入密碼':'更改密碼',`<input type="hidden" name="username" value="${e(store.u.username)}" autocomplete="username">
    <p>登入帳號 &nbsp; <b>${e(store.u.username)}</b></p>
    ${first?'':passField('oldPassword','目前密碼',true)}
    ${passField('password','新密碼')}${passField('again','再輸入一次新密碼')}
    <small>請使用至少 12 個字元，避免純數字、常見密碼或與帳號相似的文字。</small>`,'儲存密碼','password')
}
function gameForm(t){
  popup(t?'租戶設定':'新增租戶',`
    ${t?`<input type="hidden" name="id" value="${t.id}"><input type="hidden" name="revision" value="${t.revision}">`:''}
    ${label('租戶名稱',`<input name="name" value="${e(t?.name)}" placeholder="例如 PvE 02" maxlength="48" required autofocus>`)}
    ${label('遊戲角色名稱',`<input name="character" value="${e(t?.character)}" maxlength="32" required ${t?'readonly':''}>`,'需與遊戲首頁相同。建立後角色固定，其他帳號請另建租戶。')}
    ${label('每次最多刷幾輪',`<input type="number" name="limit" value="${t?.limit||20}" min="1" max="20" required>`)}
    <label class="tick"><input type="checkbox" name="enabled" ${!t||t.enabled?'checked':''}> 啟用租戶</label>
    ${!t?label('裝置安排','<select name="setup"><option value="later">稍後安排</option>'+(store.cloud?'<option value="vmos">VMOSCloud · 香港 V08 · 已預裝遊戲</option>':'')+'<option value="clousd">Clousd · 自動建立新手機</option></select>','可在下一步核對裝置。只預留不會扣款。'):''}`,t?'儲存設定':'建立租戶','game')
}
function userForm(u){
  const admin=u?.role==='admin'
  popup(u?'編輯成員':'邀請成員',`
    ${u?`<input name="id" type="hidden" value="${u.id}">`:''}
    ${label('登入帳號',`<input name="username" value="${e(u?.username)}" minlength="2" maxlength="48" autocapitalize="none" autocomplete="off" ${u?'readonly':'autofocus'} required>`,u?'':'可用英文、數字、點、連字號及底線。')}
    ${label('權限角色',`<select name="role" id="role"><option value="user">普通用戶</option><option value="admin" ${admin?'selected':''}>管理員</option></select>`)}
    <div id="global-note" ${admin?'':'hidden'}>${hint('管理員可以檢視和操作所有租戶、查看共用餘額和管理成員。','warn')}</div>
    <div id="grants" ${admin?'hidden':''}><h3>可用租戶</h3>
    ${store.games.map(g=>{
      const m=u?.tenants.find(v=>v.id===g.id)
      return `<label class="grant"><span>${e(g.name)} · ${e(g.character)}${g.enabled?'':'（停用）'}</span>
      <select name="grant-${g.id}"><option value="">無權限</option><option value="read" ${m&&!m.operate?'selected':''}>只供檢視</option>
      <option value="operate" ${m?.operate?'selected':''}>可操作</option></select></label>`
    }).join('')||emptyRow('尚未建立租戶')}</div>
    ${u?`<label class="tick"><input type="checkbox" name="active" ${u.active?'checked':''}> 啟用帳號</label>
       <label class="tick"><input type="checkbox" name="reset"> 重設密碼並產生新邀請</label>
       <small>停用、重設密碼或更改角色會令舊登入失效。移除操作權限也會要求停止相應工作。</small>`:''}
    ${hint('「可操作」包括啟動已綁定的 VMOS 手機或以 Clousd 餘額開機。請只授權給信任的成員。')}`,u?'儲存權限':'建立邀請','user','medium')
}
function invite(d){
  const local=location.hostname==='127.0.0.1'
  popup('邀請已建立',`<p>請把此連結私下交給 <b>${e(d.user.username)}</b>。限用一次，24 小時內有效。</p>
    ${label('邀請連結',`<input type="text" autocomplete="off" id="invite-link" readonly value="${e(d.invite)}">`)}
    ${button('copy','複製邀請連結','copy','wide primary')}
    ${local?hint('這個網址只可在本機開啟。成員請用另一個瀏覽器或私人視窗設定密碼。'):''}`)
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
  popup('手動記錄 · '+current().character,`${hint('未填的項目會標為未知。手動記錄不會啟用自動 SP，也不會更改手機內容。')}
    <div class="inputgrid">${grid}</div>${cards('deck',13,'主卡組')}${cards('sp',5,'SP 裝備')}`,'儲存紀錄','manual','large')
}
function picker(multiple=true){
  return label('選擇 PNG 或 JPEG',`<input type="file" name="files" accept="image/png,image/jpeg" ${multiple?'multiple':''} required>`,
    '完整 20:9 直向截圖，最少 540 × 1200，每張不超過 12 MB。')
}
function importDialog(kind){
  const event=kind==='activity'
  popup((event?'匯入活動':'匯入角色截圖')+' · '+current().character,`<input type="hidden" name="type" value="${kind}">
    ${event?`<p>一次選取同一活動、同一難度的四張畫面，順序不限。</p>
    <ol><li>有活動名稱和日期的活動列表</li><li>含「ダンジョンへ」入口的活動詳情</li><li>已解鎖的難度列表</li><li>出發確認頁，停在確認前</li></ol>
    <small>需要符合現有選單格式、全 3 戰及兩位數 STP。路線只會加入此租戶。</small>`:
    `<p>選取 1 至 6 張同一角色的首頁、主卡組或 SP 裝備截圖。主卡組可捲動後分多張拍攝，需包含右側捲軸及相同組別。</p>
    <small>只更新畫面對應的資料。整組卡片會按這次截圖重新辨認，沒拍到的位置會標為待確認。日期記錄匯入時間。</small>`}
    ${picker()}${hint('只在本機核對資料，不會開機。')}`,'辨認並匯入','upload')
}
function advanced(){
  const g=current()
  if(store.cloud)return popup('雲端辨認',`<b>角色視覺記憶</b>
    <p>這個角色有 ${number(g.router.verified)} 個已核對步驟。首次遇到新選單時，Worker 會將裁剪後的選單標籤交給 Gemini 全球端點判讀，可能產生費用。每次工作最多呼叫 24 次。</p>
    <p>Worker 會重新核對角色、按鈕和目標關卡。收到操作確認並觀察到預期畫面後，才會將視覺特徵及結果寫入資料庫。</p>
    <b>OpenCV + Poker Engine</b><p>即時出牌和 SP 在 Worker 內處理。Google Play 登入、遊戲更新和引繼請在手機上完成。</p>`)
  popup('進階工具',`<p>一般同步會自動讀取首頁數值、主卡組、SP 裝備和活動。在無法讀取遊戲時，也可選用以下備用方式。</p>
    <div class="actions">${button('profile-import','匯入角色截圖','upload') }${button('event-import','匯入活動截圖','upload')}</div>
    <div class="divider"></div><b>OpenCV + Poker Engine</b>
    <p>出牌與 SP 在本機判斷，會核對最近 1.35 秒內的連續畫面。活動名稱及體力等文字也在本機讀取。</p>
    <b>Recovery Agent</b><p>${g.router.codex?'已找到 codex-proxy。使用 GPT-6.2-Sol · Ultrafast · low。選單卡住或有倒數但無法讀牌時，可讓 Agent 接手。登入和引繼期間不使用。':'這裡啟動的工作只會在本機重讀畫面，仍無法辨認時就停止。'}</p>
    ${isAdmin()?button('recoveries','查看 Agent 紀錄','book','wide'):''}`)
}
function enrolPrompt(g){
  if(g.provider==='vmos')return vmosPrompt(g)
  const action=({new:'建立手機並引繼',locate:'核對原有請求',assigned:'繼續引繼'})[g.cloudSetup]||'開始引繼'
  const notes={new:store.cloud?'確認後以共用餘額建立日本雲手機。請直接在手機上登入 Google Play、安裝遊戲並完成引繼。':'首次確認後，會以共用餘額建立一部日本雲手機，自動登入 Google Play、安裝並啟動日版遊戲。',
    locate:isAdmin()?'建立結果待核對。請先在 Clousd 查看同名手機並關機，再核對原有請求。系統不會再建立一部。':'請管理員核對先前的建立結果。重試只會查找同一部手機。',
    assigned:'已保留專屬雲手機。再次開機會沿用已有的安裝及登入狀態。'}
  const copy=g.canLink?(notes[g.cloudSetup]||'已為此角色預留專屬裝置。請準備好引繼碼和密碼，在遊戲內完成登入。'):g.managedPlay?'等待指定持有人啟動。管理員可在「租戶管理」查看進度及處理引繼。':'請由獲分配的角色持有人在遊戲內完成引繼。'
  return `<section class="panel onboarding"><div><h2>${e(g.character)} · ${g.moving?'等候換機':'等候引繼'}</h2>
  <p>${e(g.checkOldPhone?'請先在 Clousd 確認原機已關機，再核對電源，即可改用 VMOS。':copy)}</p>${g.setupLabel?`<small>${e(g.setupLabel)}</small>`:''}</div>
  ${g.cloudSetup==='locate'?cloudLink():''}
  ${switchVmos(g)}
  ${g.checkOldPhone?button('refresh','核對 Clousd 關機狀態','refresh'):''}
  ${g.canLink?button('link',g.canSwitchVmos?'繼續 Clousd 引繼':action,'link',g.canSwitchVmos?'':'primary'):''}</section>`
}
function bind(t){
  const id=pick('id',t.id)
  popup((t.linked?'安排換機 · ':'安排引繼 · ')+t.name,`<p>為 ${e(t.character)} 預留一部專屬裝置。每部手機只會分配給一個租戶。</p>
    ${t.linked?hint('請先從舊裝置取得引繼資料。預留後本租戶會暫停刷關，直至新裝置核對通過。預留本身不會轉移遊戲資料。','warn'):''}
    <div class="provider-list">
    ${store.cloud?button('provider','VMOSCloud · 香港 V08 · 已預裝遊戲','phone','primary wide',id+' '+pick('provider','vmos')):''}
    ${!t.linked?button('provider','Clousd · 自動建立新手機','plus',store.cloud?'wide':'primary wide',id+' '+pick('provider','clousd')):''}
    ${button('provider','Clousd · 選擇已關機的手機','phone','wide',id+' '+pick('provider','existing'))}
    ${store.cloud?'':button('provider','自管 Android · 選擇 ADB 裝置','settings','wide',id+' '+pick('provider','adb'))}</div>
    ${hint('預留不會開機或扣費。選用現有裝置時，請確認已安裝日版遊戲且沒有其他角色。')}`)
}
function profileBox(){
  if(store.cloud)return ''
  return '<div class="play-profile" data-profile="play" role="status">正在核對 Google Play 設定…</div>'
}
async function refreshProfile(){
  const box=$('[data-profile=play]')
  if(!isAdmin()||!box)return
  clearTimeout(box.checkTimer)
  const request=Symbol()
  box.playRequest=request
  const info=await api('/api/admin/google-play')
  if(!isAdmin()||!box.isConnected||box.playRequest!==request)return
  const ready=info.status==='ready',text=({ready:'已設定',missing:'未設定',locked:'請解鎖鑰匙圈',unavailable:'無法讀取'})[info.status]||'待核對'
  box.hidden=ready&&!!box.closest('[data-form=confirm]')
  box.innerHTML=`<div class="splitline"><b>${ico('key',16)}Google Play</b>${badge(text,ready?'mint':'amber')}</div>
    ${info.window?'<small>請在 Mac 的設定視窗完成操作。</small>':!ready?'<small>在執行 Drapo 的 Mac 設定一次，完成後才可建立新手機。</small>':''}
    <div class="actions">${info.canConfigure?button('open-play-settings',ready?'更改或移除帳戶':'在 Mac 設定帳戶','settings','narrow',dis(info.window)):''}
    ${button('check-play-settings','重新核對','refresh','narrow')}</div>`
  if(info.window)box.checkTimer=setTimeout(()=>{if(box.isConnected)refreshProfile().catch(message)},2000)
}
function playSettings(){
  if(!isAdmin())return
  popup('Google Play 共用帳戶',`${profileBox()}
    <p>新建的專屬 Clousd 手機會自動登入、安裝並啟動「ドラゴンポーカー」。原機、自管 Android 和手動選入的手機不會用到這個帳戶。</p>
    <p>請在 Mac 的設定視窗輸入可取得日版遊戲的專用帳戶。登入資料保存於本機鑰匙圈，使用時經 Clousd 傳到雲手機。</p>
    ${hint('Android 可能同步郵件及聯絡人。請勿把這些手機的控制權分配給其他人。移除本機設定不會登出已登入的雲手機。','warn')}
    <small>也可在 Mac 雙擊 GooglePlay.command。Google 要求進一步驗證時，由管理員處理。</small>`)
  return refreshProfile()
}
function cloudSetup(t){
  if(!isAdmin()||t.linked||t.reserved||!t.enabled)return
  const users=store.admin.users.filter(u=>u.active&&(u.role==='admin'||u.tenants.some(x=>x.id===t.id&&x.operate)))
  const candidates=store.admin.users.filter(u=>u.active&&u.role==='user'&&!u.tenants.some(x=>x.id===t.id))
  const extra=candidates.length?`<optgroup label="未分配此租戶 · 需要授權">${candidates.map(u=>`<option value="${u.id}" data-grant="yes">${e(u.username)}</option>`).join('')}</optgroup>`:''
  popup('建立專屬雲手機 · '+t.name,`
    <input type="hidden" name="target" value="${t.id}"><input type="hidden" name="revision" value="${t.revision}">
    <input type="hidden" name="provider" value="clousd"><input type="hidden" name="device" value="new">
    <div class="cloud-plan"><div>${ico('phone',23)}<span><b>Clousd · 日本</b><small>Android 14 · 日本住宅網絡</small></span></div>
      ${badge('共用餘額','mint')}</div>
    ${profileBox()}
    ${label('啟動持有人',`<select name="owner" required>${users.map(u=>`<option value="${u.id}" ${sel(u.id,store.u.id)}>${e(u.username)}${u.id===store.u.id?'（你）':''}</option>`).join('')}${extra}</select>`,store.cloud?'持有人需要能直接操作專屬手機，完成安裝、引繼及確認首頁。':'持有人可以在 Drapo 啟動設定。只有管理員可以處理手機上的提示及確認引繼。')}
    <label id="grant-operator" class="tick" hidden><input type="checkbox" name="grantOperator" required disabled>同時授予此成員操作本租戶的權限，包括使用共用餘額開機和刷關。取消預留後仍保留權限，可在「成員與權限」撤銷。</label>
    <ol class="transfer-steps"><li>持有人確認後自動建立及啟動一部新手機，往後沿用。</li>
    <li>${store.cloud?'持有人直接在手機上登入 Google Play、安裝日版遊戲並完成引繼。':'自動登入 Google Play、安裝及開啟日版遊戲。管理員在遊戲內完成引繼。'}</li>
    <li>核對角色首頁後同步資料，完成或逾時會嘗試關機。</li></ol>
    ${hint('預留不扣費。開機參考費用 US$0.24／小時，住宅流量另計 US$2.50／GB。')}`,
    '預留新機','reserve')
  return refreshProfile()
}
async function provider(t,source){
  if(source==='vmos')return vmosSetup(t)
  if(source==='clousd')return cloudSetup(t)
  if(source==='existing')source='clousd'
  const seq=serial,local=source==='adb'
  popup('讀取可用裝置',emptyRow('正在核對預留狀態…'))
  const form=$('#dialog-form')
  const response=await api('/api/admin/devices?provider='+source)
  if(seq!==serial||form!==$('#dialog-form'))return
  if(!response.devices.length){
    popup('暫時沒有可用裝置',`<p>${local?'請由管理員用 scripts.register_android 登記已授權的自管 Android 裝置。詳見 WEB.md。':'需要名稱唯一、已關機且未分配的 Clousd 手機。這次查詢沒有開機或租用新裝置。'}</p>${button('link-phone','返回裝置來源','arrow','',pick('id',t.id))}`)
    return
  }
  const users=store.admin.users.filter(u=>u.active&&(u.role==='admin'||u.tenants.some(x=>x.id===t.id&&x.operate)))
  popup('預留專屬裝置 · '+t.name,`<input type="hidden" name="target" value="${t.id}"><input type="hidden" name="revision" value="${t.revision}"><input type="hidden" name="provider" value="${source}">
    ${t.linked?`<label class="tick"><input required type="checkbox" name="replace">確認為 ${e(t.character)} 換機。引繼開始前可取消預留，完成後舊裝置不會分配給其他人。</label>`:''}
    ${label(local?'自管 Android':'Clousd 手機',`<select name="device" required><option value="">請選擇裝置</option>${response.devices.map(d=>`<option value="${e(d.id)}">${e(d.label)}</option>`).join('')}</select>`)}
    ${label('引繼持有人',`<select name="owner" required><option value="">請選擇有操作權限的成員</option>${users.map(u=>`<option value="${u.id}">${e(u.username)}</option>`).join('')}</select>`)}
    ${hint('只有指定持有人可以開啟引繼和確認首頁。請勿共用管理員密碼或雲服務金鑰。第一次開啟引繼後，此裝置會保留給這個角色。','warn')}`,'預留裝置','reserve')
}
function confirmAction(action){
  const g=current(),run=action==='run',link=action==='link',scan=action==='events',c=store.choice,q=chosen()
  if(!g||g.active||!g.canOperate||(link?!g.canLink:!g.linked)||(run&&!q))return
  const vm=g.provider==='vmos',rent=vm&&link&&g.vmosSetup==='new'
  const local=g.provider==='adb',fresh=link&&g.cloudSetup==='new',locate=link&&g.cloudSetup==='locate'
  const line=(k,v)=>`<div class="splitline"><span>${e(k)}</span><b>${e(v)}</b></div>`
  const summary=line('租戶',g.name)+line('遊戲角色',g.character)+line('裝置',vm?'VMOS · 香港 V08 · Android 13':local?'自管 Android · ADB':fresh?'Clousd · 日本 Android 14':'Clousd · 按量計費')+
    (vm?line('租期',vmosTime(g)):'')+
    (link&&g.setupLabel?line('手機名稱',g.setupLabel):'')+
    (run?line('目標關卡',stageName(q))+line('輪數',c.count+' 輪')+line('預計體力',q.stp*c.count+' STP')+line('SP 策略',strategyLabel(c.sp)):
      line('同步範圍',scan?'只讀首頁和活動，不開啟卡組':'首頁、主卡組、SP 裝備、活動'))
  const caution=vm?(rent?'首次確認才會扣款 US$1，租用一部 24 小時 V08 並還原已預裝遊戲的備份。原機不會被改動。':'不會重複下單或自動續租。工作結束會關閉 ADB，請在到期前安排角色轉出。'):fresh?'從共用餘額扣款，參考費用 US$0.24／小時。日本住宅流量另計 US$2.50／GB，包括首次下載遊戲。不會自動增值。':
    locate?'只會核對上次申請，找到同名且已關機的專屬手機後會按量開機。不會再建立新機。':
    local?'裝置必須已開機。執行時請勿同時操作，結束後裝置仍會運作，VM 可能持續計費。':
    '會使用現有 Clousd 餘額按量開機。結束後會嘗試關機並核對，不會自動增值。'
  popup(rent?'確認 VMOS 日租與引繼':vm&&link?'接回 VMOS 專屬手機':fresh?'建立新手機並引繼':link?'在遊戲內引繼帳號':run?'確認啟動刷關':scan?'只掃描活動':'確認同步遊戲',`<input type="hidden" name="action" value="${action}">
    <input type="hidden" name="nonce" value="${crypto.randomUUID()}">
    <div class="review">${summary}</div>
    ${store.cloud?hint('遇到未學過的遊戲選單時，會將裁剪的標籤傳到 Gemini 全球端點，可能另收 API 費用。即時出牌和 SP 在 Worker 內判斷。'):''}
    ${store.cloud&&link&&!vm?hint('請直接在雲手機完成登入、安裝及引繼。到達角色首頁並確認後，程式才開始讀取畫面。'):''}
    ${vm?vmosConfirmation(g,link):link&&g.managedPlay?`${hint(caution,'warn')}
      ${fresh&&isAdmin()?profileBox():''}
      <ol class="transfer-steps"><li>自動登入 Google Play，安裝並啟動日版遊戲。已安裝時直接開啟。</li>
      <li>管理員處理 Google 額外驗證及遊戲引繼。轉移可能影響舊手機登入。</li>
      <li>最多等候 10 分鐘，完成或逾時會嘗試關機。下次沿用同一部手機。</li></ol>
      <label class="tick"><input type="checkbox" name="direct" required>我同意以共用餘額${fresh?'建立及啟動':'啟動'}此租戶的專屬手機。</label>`:
    link?`<ol class="transfer-steps"><li>舊手機可在「メニュー → ヘルプ → 機種変更を行う → パスキー発行」準備引繼碼和密碼。</li>
      <li>在專屬裝置的遊戲標題頁選「機種変更はこちらから」。只在遊戲內輸入資料，轉移可能影響原手機登入。</li>
      <li>到達角色首頁後，回到網頁確認才會掃描。最多等候 10 分鐘，逾時可重用同一部手機。</li></ol>
      <label class="tick"><input type="checkbox" name="direct" required>我能直接操作這部專屬裝置，並確認上面沒有其他角色。</label>`:''}
    ${!link&&lastFailedSync(g)?hint('上次同步未完成。'+(lastFailedSync(g).message||'')):''}
    ${run&&q.event&&g.character==='Sora'&&q.jp==='必殺シャンプー'?hint('這個角色曾在這期活動初級戰敗。戰敗會停止，不會用龍石復活。','warn'):''}
    ${link&&g.managedPlay?'':hint(caution,'warn')}
    ${!link&&g.router.codex&&isAdmin()?`<section class="agent-permission">
      <label class="tick"><input type="checkbox" name="codexRecovery" ${g.router.defaultCodex?'checked':''}> 啟用 Recovery Agent</label>
      <div id="agent-options" ${g.router.defaultCodex?'':'hidden'}>
        <small>GPT-6.2-Sol · Ultrafast · low</small>
        <div class="agent-select">
          ${label('處理方式','<select name="agentMode"><option value="act">可操作</option><option value="read">只判讀選單</option></select>')}
          ${label('本次呼叫上限','<select name="agentLimit"><option value="1">1 次</option><option value="2">2 次</option><option value="3">3 次</option></select>')}
        </div>
        <small>經 codex-proxy 把遮罩後的提示${run?'或牌點':''}傳給 OpenAI，使用 Codex 額度。可操作模式能點擊已核對的提示按鈕${run?'，或在同一回合仍有時間時出牌':''}。操作過程會記錄在本機。</small>
      </div></section>`:''}
    ${!store.cloud&&!run&&!link&&!scan&&isAdmin()?'<label class="tick"><input type="checkbox" name="knownResources"> 如出現已核對的 20 或 21 MB 遊戲資源提示，允許本次下載一次</label>':''}
    ${!store.cloud&&!run&&!link&&!scan&&isAdmin()?'<label class="tick"><input type="checkbox" name="restartOnError"> 如確認遊戲資料下載失敗，允許重開遊戲一次</label>':''}
    ${fresh?'':`<small>${run?'每輪前會再核對體力。關閉網頁不會停止刷關。':'自動同步不會出發、編輯卡組或更換 SP。'}</small>`}`,
    rent?'確認租用 · US$1':vm?(link?'連接 VMOS':run?'確認刷關':scan?'確認掃描':'確認同步'):fresh?'確認建立並開機':locate?'核對後開機':link?'開啟引繼':(local?'確認連線並':'確認開機並')+(run?'刷關':scan?'掃描':'同步'),'confirm')
  if(fresh&&g.managedPlay&&isAdmin())refreshProfile().catch(message)
}
async function launch(action,revision=current().revision,form=null){
  const g=current(),seq=serial
  const nonce=form?.get('nonce')||crypto.randomUUID()
  const knownResources=!!form?.has('knownResources'),restartOnError=!!form?.has('restartOnError')
  const codexRecovery=!!form?.has('codexRecovery')
  const body={...(['run','preview'].includes(action)?store.choice:{}),action,revision,nonce,confirmed:['run','sync','link','events'].includes(action),knownResources,restartOnError,codexRecovery}
  if(action==='link'&&g.cloudSetup==='new')body.createCloud=true
  if(action==='link'&&g.provider==='vmos'){
    body.rentVmos=!!form?.has('rentVmos')
    body.vmosTransfer=!!form?.has('vmosTransfer')
    body.vmosDownload=!!form?.has('vmosDownload')
  }
  if(codexRecovery){
    body.agentActions=form.get('agentMode')==='act'
    body.agentLimit=Number(form.get('agentLimit'))
  }
  const result=await api(path(g.id,'launch'),body)
  if(seq!==serial)return
  if(!result.active){
    dismiss()
    await enter(g.id,'farm',{same:true})
    showToast(result.message||'已檢查記憶',result.result==='error')
    return
  }
  g.active=result
  if(store.games.find(i=>i.id===g.id))store.games.find(i=>i.id===g.id).busy=action
  dismiss()
  if(action!=='refresh')store.tab='farm'
  render()
  schedulePoll(380)
  if(action!=='refresh')window.scrollTo(0,0)
}
async function cancelTask(how){
  const g=current()
  if(!g?.active)return
  const job=g.active.job
  const data=await api(path(g.id,'cancel'),{job,action:how})
  if(g===current()&&g.active?.job===job){g.active.stopping=data.stopping;render()}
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
async function submitForm(form){
  if(form.dataset.form==='transfer')return sendTransfer(form)
  const fd=new FormData(form),d=Object.fromEntries(fd)
  const {form:op,tid,rev}=form.dataset
  const revision=Number(rev)
  if(op==='estimate')return
  if(['login','activate'].includes(op)){
    if(op==='activate'){validateSecrets(d);d.token=store.invite}
    const result=await api('/api/'+op,d)
    reset()
    session(result);return enter()
  }
  if(op==='password'){
    validateSecrets(d)
    session(await api('/api/password',d))
    dismiss();render();showToast('已儲存登入密碼。');return
  }
  if(op==='game'){
    const payload={name:d.name,character:d.character,enabled:fd.has('enabled'),limit:Number(d.limit)}
    if(d.id){payload.id=d.id;payload.revision=Number(d.revision)}
    const saved=await api('/api/admin/games',payload)
    await enter(saved.id,'tenants')
    if(!d.id&&d.setup==='vmos'&&saved.enabled&&current()?.id===saved.id)return vmosSetup(current())
    if(!d.id&&d.setup==='clousd'&&saved.enabled&&current()?.id===saved.id)return cloudSetup(current())
    showToast(d.id?'租戶設定已更新。':!saved.enabled?'已建立停用的租戶。啟用後可安排引繼。':'已建立租戶，可開始記錄角色狀態。')
    return
  }
  if(op==='user'){
    const payload={username:d.username,role:d.role,active:!d.id||fd.has('active'),reset:fd.has('reset'),tenants:[]}
    if(d.id)payload.id=Number(d.id)
    if(payload.role==='user')for(const t of store.games){
      const v=d['grant-'+t.id]
      if(v)payload.tenants.push({id:t.id,operate:v==='operate'})
    }
    const result=await api('/api/admin/users',payload)
    await enter(current()?.id,'users')
    if(result.invite)invite(result)
    else showToast('已儲存成員權限。')
    return
  }
  if(op==='reserve'||op==='release'){
    const body=op==='release'?{release:true}:{device:d.device,owner:Number(d.owner),provider:d.provider,replace:fd.has('replace')}
    if(op==='reserve'&&fd.has('switchVmos'))body.switchVmos=true
    if(op==='reserve'&&d.device==='new'&&fd.has('grantOperator'))body.grantOperator=true
    await api(path(d.target,'reserve'),{...body,revision:Number(d.revision)})
    if(op==='reserve'&&d.provider==='vmos'){
      await enter(d.target,'overview')
      if(current()?.id===d.target&&current()?.canLink)return confirmAction('link')
      return
    }
    if(op==='reserve'&&d.device==='new'&&Number(d.owner)===store.u.id){
      await enter(d.target,'overview')
      if(current()?.id===d.target&&current()?.cloudSetup==='new')return confirmAction('link')
      return
    }
    await enter(d.target,'tenants')
    showToast(op==='reserve'?'已預留裝置，持有人可到帳號總覽開始引繼。':'已取消預留。')
    return
  }
  if(!tid||tid!==current()?.id||revision!==current().revision)throw new Error('租戶已更新，請重新核對。')
  if(op==='role'){
    await api(path(tid,'role/confirm'),d)
    dismiss()
    schedulePoll(350)
    return
  }
  if(op==='confirm')return launch(d.action,revision,fd)
  if(op==='manual'){
    await api(path(tid,'manual'),{revision,values:manualValues(d)})
    await enter(tid,store.tab,{same:true})
    showToast('已儲存這個角色的遊戲資料。')
    return
  }
  if(op==='upload'){
    const files=fd.getAll('files')
    if((d.type==='activity'&&files.length!==4)||files.length>6||files.some(f=>f.size>12000000)){
      throw new Error('請核對圖片數量及大小。')
    }
    fd.set('revision',revision)
    const result=await api(path(tid,'import'),fd)
    await enter(tid,result.selected?'farm':store.tab,{stage:result.selected,same:true})
    showToast(result.selected?'已加入活動，請先檢查難度並試跑。':'已更新角色資料。')
  }
}
function closeDrawer(){
  $('.layout')?.classList.remove('drawer-open')
}
async function handle(b){
  const d=b.dataset,act=d.act,g=current()
  switch(act){
    case 'retry': return location.reload()
    case 'to-login': reset();return authPage()
    case 'drawer': return $('.layout').classList.add('drawer-open')
    case 'drawer-close': return closeDrawer()
    case 'dismiss': return dismiss()
    case 'tab': return enter(g?.id,d.tab)
    case 'to-farm': return enter(g?.id,'farm')
    case 'switch': return tenantSwitcher()
    case 'view-game': return enter(d.id,'overview')
    case 'view-deck': return enter(d.id,'deck')
    case 'view-task': return enter(d.id,'farm')
    case 'select-game': return enter(d.id,isSystem()?'overview':store.tab)
    case 'account': return account()
    case 'password': return changePassword()
    case 'logout': {
      const info=await api('/api/logout',{})
      reset();session(info);authScreen();return
    }
    case 'new-game': return gameForm()
    case 'edit-game': return gameForm(store.games.find(t=>t.id===d.id))
    case 'link-phone': return bind(store.games.find(t=>t.id===d.id))
    case 'check-old':
      await enter(d.id,'overview')
      if(current()?.id===d.id&&current().checkOldPhone)return launch('refresh')
      return
    case 'role-check':return checkRole(g,d.job)
    case 'transfer':return transferForm(g,d.job)
    case 'provider':return provider(store.games.find(t=>t.id===d.id),d.provider)
    case 'release':{
      const t=store.games.find(t=>t.id===d.id)
      return popup('取消預留',`<input type="hidden" name="target" value="${e(t.id)}"><input type="hidden" name="revision" value="${t.revision}"><p>解除 ${e(t.name)} 的未使用裝置預留？不會操作裝置內的遊戲。</p>`,'確認取消','release')
    }
    case 'cost':return costCalculator()
    case 'play-settings':return playSettings()
    case 'check-play-settings':return refreshProfile()
    case 'open-play-settings':{
      if(!isAdmin())return
      await api('/api/admin/google-play/open',{open:true})
      showToast('請在 Mac 的 Google Play 設定視窗輸入資料。')
      return refreshProfile()
    }
    case 'resume-play':{
      if(!isAdmin()||!g.managedPlay||g.active?.job!==d.job||g.active.phase!=='play'||!playHelp[g.active.playStep])return
      await api(path(g.id,'resume-play'),{job:d.job})
      showToast('已通知手機繼續設定。')
      schedulePoll(320)
      return
    }
    case 'advanced':return advanced()
    case 'restore':return enter(g.id,store.tab,{restore:true,same:true})
    case 'open-store':{
      if(!isAdmin()||g.managedPlay||g.active?.job!==d.job||g.active.phase!=='handoff'||!g.active.installNeeded)return
      await api(path(g.id,'open-store'),{job:d.job})
      showToast('已要求雲手機重開日版遊戲的商店頁。')
      schedulePoll(400)
      return
    }
    case 'home-ready':{
      if((g.managedPlay?!isAdmin():!g.canLink)||g.active?.job!==d.job||g.active.phase!=='handoff')return
      await api(path(g.id,'ready'),{job:d.job,home:true})
      showToast('已提交，正在核對角色首頁。')
      schedulePoll(260)
      return
    }
    case 'new-user': return userForm()
    case 'edit-user': return userForm(store.admin.users.find(t=>t.id===Number(d.id)))
    case 'copy': {
      const link=$('#invite-link')
      if(!link)return
      link.select()
      try{await navigator.clipboard.writeText(link.value);b.textContent='已複製'}
      catch{throw new Error('已選取連結，請按 ⌘C 複製。')}
      return
    }
    case 'reload': return enter(g?.id,store.tab,{same:true})
    case 'manual': return manualForm()
    case 'sources': return observationLog()
    case 'profile-import': return importDialog('profile')
    case 'event-import': return importDialog('activity')
    case 'category': {
      store.filter=d.value
      const event=d.value==='event'
      if(!g.active&&chosen()&&chosen().event!==event){
        const choices=g.catalogue.filter(q=>q.event===event&&!q.unlock)
        const candidate=choices.find(q=>q.id===g.prefs.id&&!q.expired)||
          choices.find(q=>!q.expired)||choices[0]
        if(candidate)store.choice.id=candidate.id
      }
      return render()
    }
    case 'stage': store.choice.id=d.id;return render()
    case 'sp': store.choice.sp=d.mode;return render()
    case 'less': return setCount(store.choice.count-1)
    case 'more': return setCount(store.choice.count+1)
    case 'prefs': {
      const data=await api(path(g.id,'settings'),{revision:g.revision,...store.choice})
      g.prefs=data.prefs;g.revision=data.revision
      showToast('已儲存 '+g.character+' 的關卡、輪數和 SP 策略。')
      return
    }
    case 'log-filter':store.logFilter=d.value;return render()
    case 'log':return logDetail(g.history.find(j=>j.job===d.job))
    case 'recoveries':return agentHistory(d.job||'',d.before||'')
    case 'export-cases':return exportCases(d.scope)
    case 'zoom-evidence':{
      const box=b.closest('.agent-images')
      const large=box.classList.toggle('zoomed')
      b.setAttribute('aria-pressed',String(large))
      for(const figure of box.children)figure.hidden=large&&!figure.contains(b)
      return
    }
    case 'refresh':case 'preview':return launch(act)
    case 'run':case 'events':case 'sync':case 'link':return confirmAction(act)
    case 'stop':case 'finish':return cancelTask(act)
  }
}
async function attempt(cb,b){
  if(sending)return
  sending=true
  const initial=b?.disabled
  if(b){b.disabled=true;b.setAttribute('aria-busy','true')}
  const box=modal.open?modal.querySelector('.errorbox'):$('#login-error')
  if(box)box.hidden=true
  try{await cb()}
  catch(err){
    if(err.status===404&&store.u){
      const old=current()?.id
      try{await enter(old)}catch{reset();await authPage()}
    }
    if(err.status===409&&store.u&&!modal.open){
      try{await enter(current()?.id,store.tab,{same:true,restore:true})}catch{}
    }
    message(err)
  }finally{
    sending=false
    if(b){b.disabled=initial;b.removeAttribute('aria-busy')}
  }
}
document.addEventListener('click',ev=>{
  const b=ev.target.closest('button[data-act]')
  if(b&&!b.disabled){
    ev.preventDefault();attempt(()=>handle(b),b)
  }
})
document.addEventListener('submit',ev=>{
  ev.preventDefault()
  if(ev.target.dataset.form)attempt(()=>submitForm(ev.target),ev.submitter)
})
document.addEventListener('change',ev=>{
  const el=ev.target
  if(el.name==='owner'&&$('#grant-operator')){
    const needsGrant=el.selectedOptions[0]?.dataset.grant==='yes'
    $('#grant-operator').hidden=!needsGrant
    const permission=$('#grant-operator input')
    permission.disabled=!needsGrant
    permission.checked=false
  }
  if(el.name==='codexRecovery'&&$('#agent-options'))$('#agent-options').hidden=!el.checked
  if(el.id==='role'){
    $('#grants').hidden=el.value==='admin'
    $('#global-note').hidden=el.value!=='admin'
  }
})
document.addEventListener('input',ev=>{
  const el=ev.target
  if(el.id==='runs'){
    const n=Number(el.value)
    const count=Math.max(1,Math.min(current().limit,Math.round(n)||1))
    store.choice.count=count
    if(el.value!==''&&n!==count)el.value=count
    $('.total b').textContent=number(count*chosen().stp)+' STP'
    $('[data-act="less"]').disabled=count===1
    $('[data-act="more"]').disabled=count===current().limit
    const plan=document.createElement('div')
    plan.innerHTML=choicePanel()
    const currentNote=$('.plan .note'),next=plan.querySelector('.note')
    if(currentNote&&next)currentNote.replaceWith(next)
    else if(currentNote)currentNote.remove()
    else if(next)$('.planbuttons')?.before(next)
  }
})
document.addEventListener('focusout',ev=>{
  if(ev.target.id==='runs')ev.target.value=store.choice.count
})
document.addEventListener('keydown',ev=>{
  if(ev.key==='Escape')closeDrawer()
})
let lastAccountCheck=0
async function poll(){
  if(sending||polling||!store.u||store.invite||document.hidden)return
  const g=current(),seq=serial
  const fresh=()=>!sending&&seq===serial&&g===current()
  polling=true
  try{
    const monitoring=store.tab==='tenants'&&store.games.some(t=>t.busy)
    const check=Date.now()-lastAccountCheck>(monitoring?3500:12000)
    if(check){
      const d=await api('/api/session')
      if(!fresh())return
      if(!d.user||d.user.id!==store.u.id||d.user.role!==store.u.role){
        reset()
        session(d)
        return d.user?await enter():authScreen('登入已失效，請重新登入。')
      }
      session(d)
      lastAccountCheck=Date.now()
      const games=await api('/api/games')
      if(!fresh())return
      const updated=JSON.stringify(store.games)!==JSON.stringify(games.games)
      const now=games.games.find(t=>t.id===g?.id)
      const revoked=g&&(!now||now.canOperate!==g.canOperate)
      if(revoked){
        dismiss()
        store.g=null;store.choice=null
        root.replaceChildren()
        await enter(now?.id,store.tab)
        return showToast('租戶權限已更新。')
      }
      if(updated&&!modal.open&&(!g?.active||store.tab==='tenants')&&!$('.drawer-open')){
        return await enter(g?.id,store.tab,{same:true})
      }
    }
    if(!g)return
    const info=await api(path(g.id,'progress'))
    if(!fresh())return
    const diff=info.last!==(g.active?.job||g.history[0]?.job||null)
    if(modal.querySelector('.vm-tag')&&(info.active?.phase!=='role'||info.active?.stopping||info.active?.job!==g.active?.job))dismiss()
    if(modal.querySelector('[data-private]')&&(!info.active||info.active.stopping||info.active.phase!=='transfer'||info.active.transferStep!=='input'||info.active.job!==g.active?.job))dismiss()
    if(g.active&&!info.active){
      if(modal.open)return
      const last=g.active
      await enter(g.id,store.tab,{same:true})
      const done=current()?.history.find(j=>j.job===last.job)
      if(done)showToast(done.message,done.result==='error')
    }else if(info.active){
      const was=g.active
      g.active=info.active
      if(g.provider==='vmos'&&info.leaseUntil){g.leaseUntil=info.leaseUntil;g.vmosSetup=info.vmosSetup}
      if(info.phone){
        g.phone=info.phone
        const oldPower=$('.phone-wrap .power')
        if(oldPower)oldPower.outerHTML=phoneStatus(g)
      }
      if(!was||diff){
        if(modal.open)dismiss()
        render()
      }else if(!modal.open&&!$('.drawer-open')){
        const live=$('#live')
        if(live)live.innerHTML=livePanel(g.active)
      }
    }else if(!modal.open&&(info.revision!==g.revision||diff||info.canOperate!==g.canOperate)){
      await enter(g.id,store.tab,{same:true})
    }
  }catch(err){
    if(err.status===404&&fresh()){
      dismiss();store.g=null;store.choice=null;root.replaceChildren()
      try{await enter()}catch{reset();authScreen()}
    }else if(g?.active&&fresh())showToast('暫時未能取得進度，請核對連線。',true)
  }finally{polling=false}
}
window.addEventListener('pageshow',ev=>{if(ev.persisted)location.reload()})
document.addEventListener('visibilitychange',()=>{if(!document.hidden){lastAccountCheck=0;poll()}})
function schedulePoll(ms){
  clearTimeout(nextPoll)
  nextPoll=setTimeout(tick,ms)
}
let lastUse=Date.now()
function resumeConsole(){
  if(store.cloud&&Date.now()-lastUse>60000){lastAccountCheck=0;schedulePoll(200)}
  lastUse=Date.now()
}
for(const event of ['pointerdown','keydown','focus'])window.addEventListener(event,resumeConsole)
async function tick(){
  const live=current()?.active||store.games.some(t=>t.busy)
  if(!store.cloud||live||Date.now()-lastUse<60000)await poll()
  schedulePoll(current()?.active?1100:store.cloud&&!live?15000:5500)
}
start().then(tick)
