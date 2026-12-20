'use strict'
// Presentation only. The current character is the scope for every play action.
function logo(){
  return `<div class="brand"><img src="${e($('#brand-mark').getAttribute('href'))}" width="46" height="46" alt=""><b>DRAPO</b></div>`
}
function mascot(playing=false){
  const art=$('#brand-hero')
  const src=playing?art.dataset.playing:art.getAttribute('href')
  const sizes=playing?'':`srcset="${e(art.getAttribute('imagesrcset'))}" sizes="${e(art.getAttribute('imagesizes'))}"`
  return `<img class="mascot" width="576" height="576" alt="" ${sizes} src="${e(src)}">`
}
const spark=()=>'<svg class="spark" viewBox="0 0 32 36" aria-hidden="true"><path d="M16 0Q16 17 32 18Q16 20 16 36Q15 20 0 18Q15 17 16 0" fill="currentColor"/></svg>'
function poster(title,sub){
  return `<div class="poster paint"><span class="slash" aria-hidden="true"></span>
    <div class="poster-word" aria-hidden="true">DRAPO</div>${mascot()}
    <div class="poster-copy"><b>${e(title)}</b><span>${e(sub)}</span></div></div>`
}
function passField(name,title,existing=false){
  const autocomplete=existing?'current-password':'new-password'
  return `<div class="input"><label for="auth-${name}">${title}</label><div class="password">
    <input id="auth-${name}" type="password" name="${name}" required ${existing?'':'minlength="12"'} maxlength="128"
      autocomplete="${autocomplete}" placeholder="${existing?'輸入密碼':'至少 12 個字元'}">
    ${iconBtn('reveal','eye','顯示密碼','aria-pressed="false"')}</div></div>`
}
function authScreen(error=''){
  const invite=!!store.invite
  document.title='Drapo · '+(invite?'啟用帳號':'登入')
  root.innerHTML=`<main class="auth"><div class="auth-card">
    ${poster('冒險控制台','DRAGON POKER  /  PVE')}
    <form data-form="${invite?'activate':'login'}" class="loginform">
      ${logo()}
      <h1>${invite?'啟用你的帳號':'登入 Drapo'}</h1>
      ${invite?'<p>設定密碼後，即可使用邀請連結綁定的帳號。</p>':label('帳號','<input name="username" autofocus required maxlength="64" autocomplete="username" autocapitalize="none" spellcheck="false" placeholder="輸入帳號">')}
      ${passField('password',invite?'新密碼':'密碼',!invite)}${invite?passField('again','再輸入一次密碼'):''}
      <div id="login-error" class="errorbox" role="alert" ${error?'':'hidden'}>${e(error)}</div>
      ${btnSubmit(invite?'啟用並登入':'登入','arrow','pop')}
      ${invite?button('to-login','使用已有帳號',null,'quiet'):'<small>首次登入請使用邀請連結。</small>'}
    </form>
  </div></main>`
}
function thumb(data,fallback='cards'){
  return typeof data==='string'&&/^data:image\/webp;base64,[\w+/=]+$/.test(data)?`<img alt="" src="${data}" loading="lazy">`:ico(fallback,25)
}
function gameBadge(g){
  const photo=g.id===current()?.id?value('deck')?.slots?.[0]?.thumb:null
  return `<span class="portrait">${photo?thumb(photo):mascot()}</span>`
}
function identity(g){
  const control=`${gameBadge(g)}<span class="identity"><b>${e(g.character)}</b>
    <small>Lv. ${number(g.level)}${(isAdmin()||g.personal)&&g.character!==g.name?' · '+e(g.name):''}</small></span>`
  return store.games.length>1?`<button type="button" class="character" data-act="switch" aria-label="切換角色，目前是 ${e(g.character)}">${control}${ico('switch',18)}</button>`:`<div class="character">${control}</div>`
}
function menuItem(tab){
  const [title,icon]=groups[tab]
  const selected=store.tab===tab||tab==='accounts'&&!isSystem()
  return `<button type="button" class="navitem" data-act="tab" data-tab="${tab}" ${selected?'aria-current="page"':''}>
    ${ico(icon,19)}<span>${e(title)}</span>${tab==='farm'&&current()?.active?'<i class="pulse"></i>':''}</button>`
}
function topBar(){
  const user=store.u
  const tabs=store.cloud?['accounts']:['farm','overview','deck','history']
  return `<header class="mast"><div class="bar">
    <button type="button" class="home" data-act="tab" data-tab="${tabs[0]}" aria-label="Drapo 首頁">${logo()}</button>
    <nav class="tabs" aria-label="遊戲選單">${tabs.map(menuItem).join('')}
      ${isAdmin()?`<button class="navitem" type="button" data-act="tab" data-tab="tenants" ${isSystem()?'aria-current="page"':''}>${ico('settings',19)}<span>管理</span></button>`:''}</nav>
    <div class="tools"><span id="connection" role="status" hidden></span>
      <button type="button" class="profile" data-act="account" aria-label="個人帳號 ${e(user.username)}">
        <span class="usericon">${e(user.username[0].toUpperCase())}</span><b>${e(user.username)}</b>${ico('more',16)}</button>
    </div></div></header>`
}
function accountTools(){
  return `<div class="account-tools">
    ${button('tab','返回帳號','back','text-btn',pick('tab','accounts'))}
    <nav class="account-tabs" aria-label="遊戲帳號選單">${['farm','deck','history'].map(menuItem).join('')}</nav>
  </div>`
}
function cardSlots(){
  const used=value('bag'),limit=value('bagLimit')
  const hasUsed=Number.isSafeInteger(used)&&used>=0,hasLimit=Number.isSafeInteger(limit)&&limit>0
  if(!hasUsed&&!hasLimit)return '–'
  return (hasUsed?number(used):'–')+' / '+(hasLimit?number(limit):'–')
}
function titleBar(g){
  const available=Number.isFinite(g.stp)&&g.capacity>0
  const latest=profile('stp')?.at
  return `<section class="player" aria-label="目前角色">
    ${identity(g)}
    <div class="stamina">
      <div>${ico('energy',18)}<b>體力</b><strong>${number(g.stp)} <span>/ ${number(g.capacity)}</span></strong></div>
      <progress aria-label="體力" value="${available?Math.min(g.stp,g.capacity):0}" max="${g.capacity||1}"></progress>
    </div>
    <div class="loot">
      <span>${gem('stones')}<b>${number(g.stones)}</b><small>龍石</small></span>
      <span data-card-slots title="已用卡位 / 卡位上限">${gem('cards')}<b>${cardSlots()}</b><small>卡位</small></span>
    </div>
    <div class="syncer">${latest?`<small>${profile('stp').beforeBattle?'出發前':'更新於'} ${date(latest)}</small>`:''}
      ${(g.linked||g.saved)&&g.canOperate?button('sync','同步','refresh','',taskAttrs(g,g.active)):badge(g.enabled?'只供檢視':'停用','amber')}
    </div>
  </section>`
}
function header(title,sub='',tools=''){
  return `<div class="pagehead"><div><h1>${e(title)}</h1>${sub?`<p>${e(sub)}</p>`:''}</div><div class="headbuttons">${tools}</div></div>`
}
function emptyRow(title){
  return `<div class="emptyrow">${e(title)}</div>`
}
function noGame(){
  if(store.cloud)return `<section class="blank">${mascot()}<div><h1>新增第一個遊戲帳號</h1>
      <p>每個小號可獨立保存引繼資料、刷關設定和紀錄。</p>
      ${isAdmin()&&store.tab==='accounts'?'<p>舊有角色及其他成員的帳號可在「管理 → 租戶管理」查看。</p>':''}
      ${button('new-account','新增遊戲帳號','plus','primary')}</div></section>`
  return `<section class="blank">${mascot()}<div><h1>${isAdmin()?'加入第一個角色':'還沒有可用角色'}</h1>
    <p>${isAdmin()?'建立租戶後，就可以安排角色綁定。':'請聯絡管理員分配角色，完成後這裡會自動更新。'}</p>
    ${isAdmin()?button('new-game','新增租戶','plus','primary'):button('reload','重新整理','refresh')}</div></section>`
}
function pageContent(){
  const g=current()
  if(isSystem()&&isAdmin())return adminPage()
  if(store.tab==='accounts'&&store.cloud)return myAccounts()
  if(!g)return noGame()
  const tools=store.cloud?accountTools():''
  if(store.cloud&&g.removing)return `${tools}<div class="subhero">${identity(g)}</div>${removalNotice(g)}`
  if(store.tab==='farm'&&!g.active&&(!g.linked&&!g.saved||g.pooled&&!g.selfService&&g.poolOwner))return tools+onboarding(g)
  const banner=g.active&&store.tab!=='farm'?
    `<div class="banner"><i class="pulse"></i><span>${e(logTitle(g.active))} · <b id="background-status">${e(workPhase(g.active))}</b></span>${navLink('farm','查看進度')}</div>`:''
  return `${tools}${g.linked||g.saved?titleBar(g):`<div class="subhero">${identity(g)}${!g.active?navLink('farm','綁定角色'):''}</div>`}
    ${banner}${({farm,overview,deck,history:historyPage})[store.tab]()}`
}
function render(){
  closeLiveScreen()
  if(!store.u)return
  const g=current()
  document.title=(g&&!isSystem()&&store.tab!=='accounts'?g.character+' · ':'')+groups[store.tab][0]+' · Drapo'
  const warn=store.u.needsPassword?`<div class="banner">${ico('key',17)}<span>首次登入，請先設定帳號密碼。</span>${button('password','設定密碼','next','text-btn')}</div>`:''
  if(!$('.shell')){
    root.innerHTML='<div class="shell"><div id="top"></div><main class="page" id="main" tabindex="-1"></main></div>'
  }
  const content=pageContent()
  $('#top').innerHTML=topBar()
  paintConnection()
  $('#main').className='page '+store.tab
  const updates=isSystem()?store.cloud:store.tab==='accounts'?store.games.some(usesVmos):usesVmos(g)
  $('#main').innerHTML=warn+(updates?updateNotice():'')+content
}
function tenantSwitcher(){
  popup('切換角色',`<div class="listbox">${store.games.map(g=>`<button type="button" class="switchrow" data-act="select-game" data-id="${e(g.id)}" ${dis(g.removing)}>
    ${gameBadge(g)}<span class="col"><b>${e(g.character)}${(isAdmin()||g.personal)&&g.character!==g.name?' · '+e(g.name):''}</b><small>Lv. ${number(g.level)} · ${number(g.stp)} / ${number(g.capacity)} STP</small></span>
    ${g.removing?badge('移除中','amber'):g.busy?workBadge(g.work):g.canOperate?'':badge(g.enabled?'只讀':'停用')}
    ${current()?.id===g.id?ico('check'):ico('next',16)}</button>`).join('')}</div>
    ${store.cloud?button('new-account','新增遊戲帳號','plus','wide'):isAdmin()?button('new-game','新增租戶','plus','wide'):''}`)
}
function account(){
  const u=store.u
  popup('個人帳號',`<div class="who"><span class="usericon">${e(u.username[0].toUpperCase())}</span>
    <div><b>${e(u.username)}</b><small>${isAdmin()?'管理員':'玩家'} · ${store.games.length} 個角色</small></div></div>
    ${store.cloud?button('tab','我的遊戲帳號','grid','wide',pick('tab','accounts')):''}
    ${store.games.length>1?button('switch','切換角色','switch','wide'):''}
    ${button('password',u.needsPassword?'設定登入密碼':'更改密碼','key','wide')}
    ${isAdmin()?button('mcp','MCP 連線','link','wide'):''}
    ${button('logout','登出','logout','wide quiet')}
    ${store.cloud&&!isAdmin()?'<p class="fine">外部模型收到的畫面會遮蓋角色名牌，仍可能顯示隊友名稱。發生異常時，管理員可查看包含角色名稱和狀態列的遊戲截圖，最多保留 7 日。</p>':''}
    <p class="fine">登出後，已啟動的工作仍會繼續。</p>`)
}

function stageName(q){return q?q.title+(q.event?' · '+q.level:''):'舊關卡'}
function strategyLabel(key){return current()?.strategies.find(s=>s.id===key)?.label||'未選擇'}
function segment(key,items,selected){
  return `<div class="segment">${Object.entries(items).map(([value,title])=>`<button type="button" data-act="${key}" data-value="${value}" aria-pressed="${value===selected}">${e(title)}</button>`).join('')}</div>`
}
function ended(q){
  if(usesVmos(current()))return false
  return !!(q?.expired||(q?.until&&Date.parse(q.until)<=Date.now()))
}
function stageRow(q){
  const picked=q.id===store.choice.id
  return `<button type="button" class="stage" data-act="stage" data-id="${e(q.id)}" aria-pressed="${picked}" ${dis(q.unlock||ended(q))}>
    ${emblem(q)}
    <span class="col"><b>${e(q.title)}</b><small>${e(q.jp)}</small></span>
    <span class="stage-price">${ico('energy',16)}${number(q.stp)} <small>STP</small></span>
    <i>${ico('check',15)}</i></button>`
}
function stageCost(q){
  return q.stp==null?'STP 待確認':number(q.stp)+' STP'
}
function estimate(q,count){
  return q?.stp==null?'STP 待確認':'預計 '+number(q.stp*count)+' STP'
}
function observedLevel(level,until){
  const details=[level.name]
  if(level.access!=='open')details.push(level.access==='locked'?'未解鎖':'解鎖狀態待確認')
  if(!until)details.push('時限未確認')
  details.push(stageCost(level))
  return `<p class="fine">${details.map(x=>e(x)).join(' · ')}</p>`
}
function stageGrid(){
  const g=current(),event=store.filter==='event'
  const quests=g.catalogue.filter(q=>!!q.event===event)
  if(!event)return `<div class="normal-list">${quests.map(stageRow).join('')||emptyRow('暫無可選關卡')}</div>`
  const lists=new Map()
  const key=(name,at)=>name+'@'+(at||'')
  const scan=g.activities||{}
  for(const row of scan.rows||[]){
    const k=key(row.title,row.until)
    if(!lists.has(k))lists.set(k,{...row,items:[]})
  }
  for(const report of scan.observations||[]){
    const k=key(report.title,report.until)
    if(!lists.has(k))lists.set(k,{title:report.title,until:report.until,items:[]})
    lists.get(k).observed=report.levels
  }
  for(const q of quests){
    const k=key(q.jp,q.until)
    if(!lists.has(k))lists.set(k,{title:q.jp,until:q.until,locked:[],items:[]})
    lists.get(k).items.push(q)
  }
  const rank=r=>ended(r)?2:r.items.length?0:1
  const rows=[...lists.values()].sort((a,b)=>rank(a)-rank(b))
  return `<div class="scanbar"><span>${ico('clock',14)} ${scan.at?date(scan.at)+' 更新':'尚未掃描'}</span>
    ${g.canOperate&&g.linked?button('events','掃描活動','refresh','text-btn',taskAttrs(g)):''}</div>
    <div class="event-list">${rows.map(row=>{
      const done=ended(row),ok=row.items.some(q=>!q.unlock&&!ended(q))
      const observed=q=>row.observed?.find(t=>t.name===q.level)
      const shared=q=>usesVmos(g)&&!scan.keys?.includes(q.id)&&!observed(q)
      const access=q=>{
        if(!usesVmos(g))return ''
        const state=observed(q)?.access
        return state==='open'?'':state==='locked'?'<small>掃描時未解鎖</small>':'<small>解鎖狀態待確認</small>'
      }
      const deadline=!row.until?'時限未確認':usesVmos(g)?'掃描所見時限 '+date(row.until):date(row.until)+' 截止'
      const tag=done?'已截止':!ok?'待核對':row.items.every(shared)?'共用活動':usesVmos(g)?'可選擇':'開放中'
      return `<article class="mission">
        <div class="mission-head">${emblem()}<div class="col"><h3>${e(row.title)}</h3><small>${deadline}</small></div>${badge(tag,ok?'mint':done?'':'amber')}</div>
        ${row.items.length?`<div class="difficulties">${row.items.map(q=>`<button type="button" class="difficulty" data-act="stage" data-id="${e(q.id)}" aria-pressed="${store.choice.id===q.id}" ${dis(q.unlock||done||ended(q))}>
          <b>${e(q.level)}</b>${access(q)}<small>${q.unlock?ico('lock',14)+'尚未解鎖':ico('energy',14)+stageCost(q)}</small></button>`).join('')}</div>`:''}
        ${(row.observed||[]).filter(t=>!row.items.some(q=>q.level===t.name&&!shared(q)))
          .map(t=>observedLevel(t,row.until)).join('')}
        ${row.locked?.length?`<div class="gates">${ico('lock',14)}<span>未解鎖</span>${row.locked.map(n=>`<span>★ ${number(n)}</span>`).join('')}</div>`:''}
        ${!ok&&!done?'<p class="fine">尚未確認可用難度，請稍後重新掃描。</p>':''}
      </article>`
    }).join('')||emptyRow(scan.at?'沒有可顯示的活動。':'掃描活動，找出可選的關卡。')}</div>`
}
function activityStatus(g){
  const scan=g.activities||{},last=g.history.find(j=>['events','sync','link'].includes(j.action))
  const {message,partial}=logSummary(last)
  const at=Date.parse(scan.at),start=Date.parse(last?.started),end=Date.parse(last?.updated)
  // The catalogue may survive an unsuccessful scan. Only the server can confirm its result.
  if(last&&(!scan.at||!Number.isFinite(end)||at<=end)){
    if(last.action==='events'&&last.result!=='success')return hint(message||'上次活動掃描未完成。','warn')
    if(partial)return hint('部分完成 · '+message,'warn')
    if(message.includes('保留上次活動紀錄'))return hint(message,'warn')
  }
  if(!scan.at||g.catalogue.some(q=>q.event&&!q.unlock&&!ended(q)))return ''
  const scanned=last?.action==='events'&&last.result==='success'&&at>=start&&at<=end
  return hint((scanned?'掃描完成，':'')+'目前未有可選的活動難度。')
}
function questPanel(){
  return `<div class="section-head"><h2>選擇關卡</h2>
    ${segment('category',{normal:'普通',event:'活動'},store.filter)}</div>${stageGrid()}`
}
function questBanner(q,live=false){
  const kind=q?.event?'event':['red','blue','green'].includes(q?.id)?q.id:'grass'
  return `<div class="quest-banner paint ${kind}">
    <div class="slash"></div>${mascot()}
    <div class="mission-label">${spark()}${live?'進行中':q?q.event?'限時活動':'普通地下城':'準備出發'}</div>
    <h2>${e(q?stageName(q):'選擇關卡')}</h2>
    <div class="stage-options">
      ${!live?button('pick-stage',q?'更換關卡':'選擇關卡','switch','mobile-pick','aria-controls="stages" aria-expanded="false"'):''}
      ${q?`<div class="stage-info">${ico('energy',16)}${stageCost(q)} / 輪</div>`:''}
    </div>
  </div>`
}
function presets(g){
  const options=[1,3,5,10].filter(n=>n<g.limit)
  options.push(g.limit)
  return options.map(n=>`<button type="button" data-act="count" data-n="${n}" aria-pressed="${n===store.choice.count}">${n} 輪</button>`).join('')
}
function countPrompt(q){
  return q?.stp!=null&&value('stp')!=null&&value('stp')<q.stp*store.choice.count?
    hint('上次記錄的體力可能不足。體力不足時會停止，不會使用龍石。','warn'):''
}
function runActions(q){
  const c=store.choice,g=current()
  const selected=q&&!q.unlock&&!ended(q)
  if(!g.canOperate)return hint(g.paused?'已暫停管理，恢復後可提交新任務。':'這個角色只供檢視。')
  return `<div class="launch-actions">
    ${button('run','開始刷關','play','pop launch',taskAttrs(g,!selected||!(g.linked||g.saved)||g.active))}
    ${button('preview','試跑','eye','test-run',dis(!q||q.unlock||g.active||!g.linked)+' title="先檢查關卡路線，不消耗體力"')}
    </div>
    <div class="estimate" aria-live="polite"><span>${number(c.count)} 輪</span>${ico('energy',16)}<strong>${estimate(q,c.count)}</strong></div>`
}
function choicePanel(){
  const g=current(),c=store.choice
  const event=store.filter==='event',status=event?activityStatus(g):''
  const q=!!chosen()?.event===event?chosen():null
  if(!q)return `${questBanner(null)}<div class="plan-body">${status||emptyRow(event?'選擇活動難度，或掃描新活動。':'請先選擇關卡。')}
      ${store.filter==='event'&&g.canOperate&&g.linked?button('events','掃描活動','refresh','primary wide',taskAttrs(g)):''}
      ${store.filter==='event'?button('category','回到普通關卡','back','wide',pick('value','normal')):''}
      </div>`
  const locked=!g.canOperate||g.active
  const changed=['id','sp','count','deckGroup','spGroup'].some(k=>c[k]!==g.prefs[k])
  const saved=entry(g.prefs.id)
  const skill=g.strategies.find(s=>s.id===c.sp)
  return `${questBanner(q)}
    <div class="plan-body">
      ${status}
      <div class="rounds">
        <div class="section-head"><h3>刷關輪數</h3>
          <div class="counter">
            ${iconBtn('less','minus','減少一輪',dis(locked||c.count<=1))}
            <input type="number" inputmode="numeric" aria-label="刷關輪數" min="1" max="${g.limit}" value="${c.count}" id="runs" ${dis(locked)}>
            ${iconBtn('more','plus','增加一輪',dis(locked||c.count>=g.limit))}
          </div>
        </div>
        ${!locked&&g.limit>1?`<div class="presets">${presets(g)}</div>`:''}
      </div>
      ${usesVmos(g)?`<div class="inputgrid">${[['deckGroup','主卡組編號'],['spGroup','SP 裝備組別']].map(([id,label])=>
        `<label>${label}<input id="${id}" type="number" min="1" step="1" inputmode="numeric" placeholder="沿用目前設定" value="${e(c[id]??'')}" ${dis(locked)}></label>`).join('')}</div>`:''}
      <div class="strategy">
        <label for="strategy">SP 策略</label>
        <select id="strategy" ${dis(locked)}>${g.strategies.map(s=>`<option value="${e(s.id)}" ${sel(s.id,c.sp)} ${dis(!s.enabled)}>${e(s.label)}${s.enabled?'':' · 未解鎖'}</option>`).join('')}</select>
      </div>
      <div class="prefbar"><small id="strategy-tip">${e(skill?.description)}</small>
        ${!locked?`<div>${saved&&!saved.unlock&&!ended(saved)?button('restore','還原','refresh','text-btn',changed?'':'hidden'):''}
          ${button('prefs','儲存預設','star','text-btn',dis(!changed))}</div>`:''}
      </div>
      <div id="warning" aria-live="polite">${countPrompt(q)}</div>
      <div id="play">${runActions(q)}</div>
    </div>`
}
function syncStatus(g){
  const last=g.history.find(item=>item.action==='sync')
  if(!last||last.result==='success'||g.active)return ''
  if((usesVmos(g)?['stp','stones']:['stp','stones','deck','sp']).every(k=>Date.parse(g.profile[k]?.at)>=Date.parse(last.started)))return ''
  return `<div class="banner snapshot" role="status">${ico('info',17)}<span>上次同步未完成，顯示先前的紀錄。</span>
    ${button('log','查看詳情','next','text-btn',pick('job',last.job))}</div>`
}
function farm(){
  const g=current()
  if(g.active)return `${poolControls(g)}<div id="live">${livePanel(g.active)}</div>`
  return `<h1 class="sr-only">刷關</h1>${poolControls(g)}${syncStatus(g)}
    <div class="farm-grid">
      <div class="stage-column">
        <section class="panel routes" id="stages">${questPanel()}</section>
        ${g.history.length?`<section class="panel recent">${cardHead('最近紀錄',navLink('history','查看全部'))}${logTable(g.history.filter(showLog).slice(0,2),true)}</section>`:''}
      </div>
      <section class="panel plan">${choicePanel()}</section>
    </div>`
}
function meter(title,a,b,style){
  const n=value(a),max=value(b)
  return `<div class="gauge ${style}"><small>${title}</small>
    <progress aria-label="${title}" value="${Math.min(n||0,max||0)}" max="${max||1}"></progress><span>${number(n)} / ${number(max)}</span></div>`
}
function overview(){
  const g=current()
  const stats={level:'等級',power:'戰鬥力',stones:'龍石',gold:'金幣',materials:'素材',bag:'持有卡片'}
  const tools=button('sources','資料來源','clock')+equipmentActions()
  return `${header('角色資料','',tools)}${syncStatus(g)}
    <section class="panel stats">
      <div class="gauges">${meter('HP','hp','maxHp','health')}${meter('EXP','exp','nextExp','experience')}</div>
      <div class="statlist">${Object.entries(stats).map(([k,v])=>`<div><span class="metric-icon ${k}">${['level','materials','bag'].includes(k)?ico(k==='level'?'crown':k==='bag'?'bag':'sp',24):gem(k)}</span>
        <div class="col"><small>${v}</small><b>${k==='bag'?cardSlots():number(value(k))}</b></div></div>`).join('')}</div>
    </section>
    ${!g.linked?'':`<section class="panel recent">${cardHead('最近紀錄',navLink('history','查看全部'))}${logTable(g.history.filter(showLog).slice(0,4))}</section>`}`
}
function equipmentActions(){
  const g=current()
  if(!g.canOperate||g.active)return ''
  const manual=!g.linked&&!g.reserved&&(isAdmin()||!store.cloud)?button('manual','編輯資料','edit'):''
  const advanced=isAdmin()&&(g.linked||!store.cloud)?button('advanced','進階工具','settings'):''
  return manual+advanced
}
function stamp(k,full=false){
  const d=profile(k)
  return d?`${sources[d.source]||'紀錄'} · ${date(d.at,full)}${d.beforeBattle?' · 出發前':''}`:'未有紀錄'
}
function observationLog(){
  const items={level:'等級',stp:'STP 體力',capacity:'STP 上限',stones:'龍石總數',paidStones:'有償龍石',gold:'金幣',
    materials:'素材',power:'戰鬥力',hp:'HP',maxHp:'HP 上限',exp:'經驗值',nextExp:'升級所需',bag:'持有卡片',
    bagLimit:'卡片上限',deck:'主卡組',sp:'SP 裝備'}
  popup(current().character+' · 資料來源',`<p class="fine">每項顯示最後一次可確認的資料。上載截圖以匯入時間為準，體力只顯示實際讀數。</p>
    <div class="readings">${Object.entries(items).map(([key,title])=>{
      const val=value(key)
      return `<div class="splitline"><span>${title}<small>${stamp(key,true)}</small></span><b>${val?.slots?'第 '+val.index+' 組':number(val)}</b></div>`
    }).join('')}</div>`,'','','medium')
}
function deck(){
  const g=current(),slots=value('deck')?.slots,sp=value('sp')?.slots
  const names=['A','火','水','森']
  const review=slots?.filter(c=>c.review).length||0
  const policy=store.choice.sp
  const tools=(store.cloud?button('sources','資料來源','clock'):'')+equipmentActions()
  return `${header('主卡組與 SP',g.character+(usesVmos(g)?' · 歷史紀錄，出發組別請到刷關頁設定':' · 已裝備的遊戲資料'),tools)}
  <div class="loadout-grid"><section class="panel">
    ${cardHead('主卡組'+(slots?' '+value('deck').index:''),badge(slots?slots.filter(i=>i.name).length+' / 13 張'+(review?' · '+review+' 待覆核':''):'待更新',review?'amber':''))}
    ${slots?`<div class="cardsgrid">${names.map((name,index)=>{
      const group=index===0?[slots[0]]:slots.slice(1+(index-1)*4,1+index*4)
      return `<div class="cardrow group${index}"><div class="element">${name}</div>${group.map(card=>`<div class="realcard ${!card.name?'absent':''}">
        <div class="cardface">${thumb(card.thumb)}${card.rarity?badge(card.rarity,'rarity'):''}</div>
        <div class="caption${card.review?' review':''}">${e(card.name||'待確認')}${card.review?'<small>待覆核</small>':''}</div>
      </div>`).join('')}${!index?`<div class="aceinfo"><small>ACE</small><b>${e(group[0].name||'待確認')}</b><p>袋內卡片 &nbsp; ${cardSlots()}</p></div>`:''}</div>`
    }).join('')}</div>`:emptyRow('未有卡組資料')}
    <p class="fine">${stamp('deck',true)}</p>
    ${review?hint('標示「待覆核」的卡片有遮擋或文字不清。重新同步可更新辨認結果。','warn'):''}</section>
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

function accountSubtitle(g){
  return g.personal&&g.name===g.character?'':`<b>${e(g.character)}</b>`
}
function removalNotice(g){
  const kind=isAdmin()&&!g.personal?'租戶':'遊戲帳號'
  return `<div class="banner" role="status">${ico('clock',17)}<span>系統正在停止目前的任務，稍後會自動移除這個${kind}。</span></div>`
}
function removalButton(g){
  const action=removalAction(g)
  return action?button(action,'移除','close','danger',pick('id',g.id)+' '+dis(g.removing)):''
}
function accountStatus(g){
  if(g.removing)return badge('移除中','amber')
  if(g.busy)return workBadge(g.work)
  if(g.paused)return badge('已暫停','amber')
  if(!g.canOperate&&!g.poolOwner&&!g.canLink)return badge('只供檢視','amber')
  if(store.updateRequired&&usesVmos(g)&&(g.linked||g.saved))return badge('等候更新','amber')
  return g.linked?badge('可使用','mint'):badge(g.saved?'待首次同步':'待設定','amber')
}
function myAccounts(){
  const roles=store.games.filter(g=>g.enabled&&(g.poolOwner||!g.personal&&(!isAdmin()||g.canLink||g.canAutomate)))
  if(!roles.length)return noGame()
  return header('我的遊戲帳號','每個角色獨立保存引繼資料、刷關設定及進度。',button('new-account','新增遊戲帳號','plus','primary'))+
    `<div class="tenant-grid">${roles.map(g=>{
      const target=pick('id',g.id)+' '+dis(g.removing)
      return `<section class="panel tenantcard"${g.removing?' data-removing':''}><div class="section-head"><h2>${e(g.name)}</h2>${accountStatus(g)}</div>
        <div class="who">${gameBadge(g)}<div>${accountSubtitle(g)}
        <small>Lv. ${number(g.level)} · ${number(g.stp)} / ${number(g.capacity)} STP</small></div></div>
        ${g.removing?removalNotice(g):g.busy==='run'?`<div>刷關進度　${number(g.work?.done)} / ${number(g.work?.count)} 輪</div>`:''}
        <div class="actions">${button('view-task',g.busy?'查看進度':!g.canOperate&&!g.poolOwner&&!g.canLink?'查看角色':g.linked||g.saved?'前往刷關':'設定引繼','arrow','primary',target)}
          ${g.poolOwner?button('edit-account','編輯','edit','quiet',target):g.canAutomate?button('automate','設定自動管理','key','quiet',target):''}
          ${removalButton(g)}</div></section>`
    }).join('')}</div>`
}
function newAccount(){
  popup('新增遊戲帳號',`<input type="hidden" name="nonce" value="${crypto.randomUUID()}">
    ${label('帳號別名','<input name="alias" placeholder="例如 主號、小號 1" maxlength="48" required autofocus>')}
    ${credentialFields({personal:true,name:'',character:'',saved:false})}`,'新增並保存','new-account')
}
function editAccount(g){
  if(!g?.poolOwner)return
  if(g.removing)return popup('移除中 · '+g.name,removalNotice(g))
  const target=pick('id',g.id)
  popup('編輯 · '+g.name,`<p>${g.personal&&g.name===g.character?'':e(g.character)+' · '}${g.saved?'引繼資料已保存　••••••••':'請設定引繼資料'}</p>
    ${g.active?`${hint('更新前會先停止目前工作。請核對遊戲進度，未完成的輪數不會自動重送。','warn')}${button('stop-edit','停止並更新引繼資料','stop','wide danger',target)}`:
    `${g.personal?button('rename-account','修改別名','edit','wide'):''}
     ${button('change-credentials',g.saved?'更新引繼資料':'設定引繼資料','key','primary wide')}
     ${g.saved||!g.personal?button('pool-revoke','刪除引繼資料','close','wide quiet'):''}`}
    ${g.personal?button('remove-account','移除遊戲帳號','close','wide danger',target):''}`)
}
function editCredentials(g){
  if(!g?.poolOwner||g.removing||g.active)return
  popup('更新引繼資料 · '+g.character,credentialFields(g),'保存引繼資料','transfer')
}
function resumeEdit(g){
  const form=modal.querySelector('[data-form=wait-edit]')
  if(!form)return
  if(!g?.poolOwner||g.removing||g.id!==form.dataset.tid||g.active&&g.active.job!==form.dataset.job)return dismiss()
  if(!g.active&&form.dataset.paused==='yes')editCredentials(g)
}
function credentialFields(g){
  const input='type="password" required maxlength="96" autocomplete="one-time-code" autocapitalize="off" spellcheck="false" data-private'
  return `<p>請輸入${g.personal&&g.name===g.character?'':'「'+e(g.character)+'」的'}引繼資料。可在遊戲「メニュー → ヘルプ → 機種変更 → パスキー発行」取得。</p>
    ${store.cloud&&g.personal&&g.id&&!g.saved?'<small>如已保存過同一引繼碼，請返回帳號列表，在原帳號按「編輯」更新。</small>':''}
    ${label('引繼碼 · PassKey',`<input ${input} aria-label="引繼碼" placeholder="輸入遊戲引繼碼">`)}
    ${label('引繼密碼',`<input ${input} aria-label="引繼密碼" placeholder="輸入引繼密碼">`)}
    ${hint('引繼碼和密碼會經 HTTPS 傳送，並以明文保存於資料庫。資料庫擁有人可讀取引繼碼和密碼。請勿重用其他服務的密碼。','warn')}
    <label class="tick"><input type="checkbox" required>我同意保存引繼資料，並授權在我提交任務時自動引繼、登入、下載及換機續跑。可隨時暫停或刪除資料。</label>
    <small>保存時不會登入。${g.personal?'請確認引繼資料屬於此帳號，並保留自行登入的方法。':'首次同步或更新後會重新核對角色，請保留自行登入的方法。'}</small>`
}
function credentialAlert(message,other){
  const edit=other?.poolOwner&&other.personal&&!other.removing?
    button('edit-account','編輯「'+other.name+'」','edit','text-btn',pick('id',other.id)):''
  return `<p class="note warn" data-credential-warning role="alert">${ico('info',17)}<span>${e(message)}${edit}</span></p>`
}
function duplicateWarning(g){
  if(g?.removing)return credentialAlert('原帳號正在移除，請等候移除完成後再新增。')
  return credentialAlert('你已使用這組引繼碼。請編輯原帳號以更新引繼資料。',g)
}
function poolControls(g){
  if(g.canAutomate&&!g.active)return `<div class="banner pool-controls"><span>此角色沿用舊有登入。</span>${button('automate','設定自動管理','key','quiet',pick('id',g.id))}</div>`
  if(!g.pooled||(!g.poolOwner&&!isAdmin()))return ''
  if(g.paused&&g.poolOwner&&!g.active&&g.recoverable)return `<div class="banner pool-controls">
    <span>上次綁定未完成。請選擇接續後要同步還是試刷。</span>
    <div class="actions">${button('recover-sync','接續同步','refresh','quiet',taskAttrs(g))}${button('recover-grass','接續試刷 1 輪','play','primary',taskAttrs(g))}${button('edit-account','編輯帳號','edit','quiet')}</div></div>`
  const control=g.paused?(g.poolOwner&&!g.active?button('pool-resume','恢復管理','play','quiet'):''):button('pool-pause','暫停管理','stop','quiet')
  const savedText=g.personal?'已保存引繼資料。首次同步或刷關時會自動引繼。':'已保存引繼資料。首次同步或刷關時會核對角色，請留意名牌提示。'
  const text=g.paused?'管理已暫停，請核對角色及最後一輪結果。':
    !g.saved?'請先保存引繼資料。':g.linked?'自動管理中':savedText
  return `<div class="banner pool-controls"><span>${text}</span>
    <div class="actions">${g.saved||g.active||g.paused?control:''}${g.poolOwner?button('edit-account','編輯帳號','edit','quiet'):''}</div></div>`
}
function transferForm(g,job=''){
  if(g.pooled)return `<form data-form="transfer" data-tid="${e(g.id)}" data-rev="${g.revision}" autocomplete="off">
    ${credentialFields(g)}<div class="errorbox" role="alert" hidden></div>${btnSubmit('保存引繼資料','check','pop')}</form>`
  const input='type="password" required maxlength="96" autocomplete="one-time-code" autocapitalize="off" spellcheck="false" data-private'
  return `<form data-form="transfer" data-tid="${e(g.id)}" data-job="${e(job)}" autocomplete="off">
    <p>在遊戲選單「メニュー → ヘルプ → 機種変更 → パスキー発行」取得引繼碼。</p>
    ${label('引繼碼 · PassKey',`<input ${input} placeholder="輸入遊戲引繼碼" aria-label="引繼碼">`)}
    ${label('引繼密碼',`<input ${input} placeholder="輸入發行引繼碼時設定的密碼" aria-label="引繼密碼">`)}
    <small class="assurance">${ico('lock',15)}瀏覽器加密傳送。引繼後，原本的遊戲登入可能失效。</small>
    <div class="errorbox" role="alert" hidden></div>
    ${btnSubmit('引繼並綁定角色','arrow','pop',job?'':taskAttrs(g))}
  </form>`
}
function onboarding(g){
  const last=g.history.find(j=>j.action==='link')
  const account=store.games.length>1?`<div class="subhero">${identity(g)}</div>`:''
  let panel=''
  if(g.pooled&&g.poolOwner)panel=transferForm(g)
  else if(g.pooled)panel=hint(g.paused?'已暫停管理。':'等候指定持有人確認。')
  else if(isAdmin())panel=adminBinding(g)
  else if(g.canLink){
    if(g.canTransfer)panel=transferForm(g)
    else panel=`<p>繼續確認「${e(g.character)}」的遊戲資料，無需再次輸入引繼碼。</p>${button('link','繼續綁定','arrow','pop wide',taskAttrs(g))}`
  }else{
    const note=g.enabled?'請聯絡管理員開放角色綁定。準備好後，便可在這裡輸入引繼碼。':'角色已停用。'
    panel=`<p>${e(note)}</p>${button('reload','重新整理','refresh')}`
  }
  return `${account}${poolControls(g)}<section class="join">
    ${poster('角色綁定','DRAGON POKER  /  LINK')}
    <div class="bind-body"><small class="kicker">${ico('link',16)}${g.pooled?'保存引繼資料':g.moving?'轉移角色':'首次綁定'}</small>
      <h1>${e(g.character)}</h1>
      ${last&&last.result!=='success'?hint(cleanText(last.message,g.personal?'上次綁定未完成，請核對引繼資料。':'上次綁定未完成，請確認角色名稱。'),'warn'):''}
      ${panel}
    </div></section>`
}
function logTitle(j){
  if(j.action==='run'||j.action==='preview'){
    const title=cleanText(j.target,stageName(entry(j.id)))
    return (j.action==='preview'?'試跑 · ':'')+title
  }
  return j.action==='refresh'&&!isAdmin()?'狀態更新':actions[j.action]||'遊戲工作'
}
function logSummary(j){
  const message=cleanText(j?.message)
  if(j?.result!=='success'||j.scanPartial===false)return {message}
  // Older scans only recorded their caveat in the message or warning timeline.
  if(j.scanPartial!==true&&!['events','sync','link'].includes(j.action))return {message}
  const caveat=/未能核對|未能確認|仍待核對|未能從首頁開啟|未能完整核對活動|活動清單未能更新|保留上次活動紀錄|選單(?:核對)?結果不一致/
  const warning=(j.events||[]).filter(row=>row.tone==='warn').map(row=>cleanText(row.text)).find(text=>caveat.test(text))
  if(j.scanPartial!==true&&!caveat.test(message)&&!warning)return {message}
  const detail=/^(已?完成|成功)[。！]?$/.test(message)?'':message
  const reason=warning&&!detail.includes(warning)?warning:''
  return {partial:true,message:[detail,reason].filter(Boolean).join(' ')||'部分活動仍待核對。'}
}
function logResult(j,partial){
  if(partial)return badge('部分完成','amber')
  return badge(results[j.result]||'待確認',j.result==='success'?'mint':j.result==='error'?'rose':j.result==='incomplete'?'amber':'')
}
function logId(job){
  return `<div class="log-id"><span><small>紀錄 ID</small><code>${e(job)}</code></span>
    ${button('copy-log-id','複製','copy','quiet','aria-label="複製紀錄 ID"')}</div>`
}
function eventStream(j,limit=70){
  const rows=(j.events||[]).map(item=>({...item,text:cleanText(item.text)})).filter(item=>item.text)
  const elapsed=t=>`+${pad(Math.floor(t/60))}:${pad(t%60)}`
  return `<div class="timeline">${rows.slice(-limit).reverse().map(row=>`<div class="logline ${['warn','good'].includes(row.tone)?row.tone:''}">
    <time>${elapsed(row.t)}</time><span>${e(row.text)}</span></div>`).join('')||emptyRow(j.active?workPhase(j):'沒有其他紀錄')}</div>`
}
function showLog(j){return isAdmin()||j.action!=='refresh'}
function logTable(rows,simple=false){
  return `<div class="logs ${simple?'simple':''}">${rows.map(j=>{
    const {message,partial}=logSummary(j)
    const showMessage=message&&(partial||j.action==='events'||['error','incomplete'].includes(j.result))
    return `<button type="button" data-act="log" data-job="${e(j.job)}" class="logrow${showMessage?' show-message':''}">
    <span class="logicon ${e(j.action)}">${ico(({credentials:'lock',run:'run',preview:'eye',sync:'cards',refresh:'phone',link:'link',events:'refresh'})[j.action])}</span>
    <span class="loginfo"><b>${e(logTitle(j))}</b><small>${date(j.started)} · ${duration(j.seconds||0)}</small></span>
    ${simple&&!showMessage?'':`<span class="logmsg">${e(message)}</span>`}
    <span class="logcount">${j.action==='run'?number(j.done)+' / '+number(j.count)+' 輪':''}</span>
    ${logResult(j,partial)}${ico('next',15)}</button>`
  }).join('')||emptyRow('完成一次冒險後，就能在這裡查看結果。')}</div>`
}
function historyPage(){
  const g=current(),rows=g.history.filter(j=>showLog(j)&&(store.logFilter==='all'||j.action===store.logFilter))
  const tabs={all:'全部',run:'刷關',sync:'同步',link:'引繼',events:'活動',preview:'試跑'}
  if(isAdmin())tabs.refresh='裝置'
  return `${header('執行紀錄','最近 40 次操作',button('reload','重新整理','refresh'))}
    <section class="panel">${segment('log-filter',tabs,store.logFilter)}${logTable(rows)}</section>`
}
function logDetail(j){
  if(!j||!showLog(j))return
  const {message,partial}=logSummary(j)
  const finance=isAdmin()&&j.balanceChangeCents!=null
  popup(logTitle(j),`<div class="facts">${logResult(j,partial)}<span>${date(j.started,true)}</span><span>${duration(j.seconds)}</span></div>
    ${logId(j.job)}
    ${message&&(partial||['error','incomplete'].includes(j.result))?hint(message,'warn'):message?`<p>${e(message)}</p>`:''}
    ${j.action==='run'?`<div class="facts"><span>完成 ${number(j.done)} / ${number(j.count)} 輪</span><span>確認出牌 ${number(j.verified)} / ${number(j.sent)} 手</span>
      <span>${e(strategyLabel(j.sp))}</span></div>`:''}
    ${finance?`<p class="fine">共用餘額變化 US$ ${(j.balanceChangeCents/100).toFixed(2)}，可能包含其他裝置或延後結算。</p>`:''}
    ${isAdmin()&&j.power?`<p class="fine">結束時手機狀態 · ${e(powers[j.power])}</p>`:''}
    ${eventStream(j)}`,'','','medium')
}
function workPhase(j){
  if(j?.stopping)return j.stopping==='finish'?'本輪後停止':'正在停止'
  if(isAdmin()){
    if(j?.phase==='play'&&playHelp[j.playStep])return '等候管理員核對'
    if(j?.phase==='handoff'&&j.playStep==='opened')return '等候遊戲引繼'
    return adminPhases[j?.phase]||phases[j?.phase]||'準備中'
  }
  return phases[j?.phase]||'準備中'
}
function workBadge(job){return badge(workPhase(job),isAdmin()&&needsAdmin(job)?'amber':'mint')}
function liveInput(g,j){
  if(j.stopping||j.action!=='link')return ''
  if(j.phase==='role'&&g.canLink)return `<div class="handoff"><h3>核對遊戲角色名牌</h3>
    <p>請在三分鐘內輸入名牌上的角色名稱。</p>${button('role-check','核對角色名稱','check','primary',pick('job',j.job))}</div>`
  if(canTransfer(g,j.job)&&!transferBusy(j.job))return transferForm(g,j.job)
  if(isAdmin()){
    if(g.managedPlay&&['play','handoff'].includes(j.phase))return playPanel(g,j)
    if(g.canLink&&j.phase==='handoff')return handoffPanel(g,j)
  }
  if(transferBusy(j.job))return `<div class="handoff"><h3>正在綁定角色</h3><p>系統準備好後會自動加密提交，請保留這個頁面。</p></div>`
  if(j.phase==='handoff')return hint('遊戲仍在準備中，請稍候。')
  return ''
}
function elapsedLabel(j){
  const t=Math.floor((Date.now()-Date.parse(j.started))/1000)
  return duration(Math.max(0,t))
}
function liveScreenPanel(){
  return `<button type="button" data-act="live-screen" aria-expanded="false" aria-controls="live-screen">
    ${ico('eye',23)}<span>即時畫面</span><b>${ico('more',17)}</b>
    </button>
    <figure id="live-screen" hidden>
      <figcaption data-screen-status></figcaption>
      <div class="screen-window">
        <img alt="刷關即時畫面" draggable="false" hidden>
        <span>${ico('shield',34)}登入及引繼時會隱藏畫面</span>
      </div>
    </figure>`
}
function livePanel(j){
  const g=current(),run=j.action==='run'
  return `<div class="live-grid">
    <section class="panel play-live">
      <div class="quest-banner paint live-poster"><div class="slash"></div>${mascot(run)}
        <div class="mission-label"><i class="pulse"></i><span id="live-phase" role="status">${e(workPhase(j))}</span></div>
        <h1>${e(logTitle(j))}</h1>
        <div class="stage-info">${ico('clock',16)}<span id="elapsed">${elapsedLabel(j)}</span></div>
      </div>
      <div class="plan-body">
        ${run?`<div class="live-count"><div class="section-head"><h2>刷關進度</h2><strong><span id="done">${number(j.done)}</span> / ${number(j.count)} 輪</strong></div>
          <progress id="progress" aria-label="刷關進度" value="${j.done||0}" max="${j.count||1}"></progress>
          <div class="splitline"><span id="cards-played">已出牌 ${number(j.verified)} / ${number(j.sent)} 手</span><span>${e(strategyLabel(j.sp))}</span></div>
          </div>`:''}
        <div id="live-input">${liveInput(g,j)}</div>
        ${(g.canOperate||g.poolOwner&&j.action==='credentials')&&(j.action!=='link'||isAdmin()||g.canLink)&&j.action!=='refresh'?`<div class="actions live-actions">
          ${run?button('finish','本輪後停止','flag','',dis(j.stopping)):''}${button('stop','立即停止','stop','danger',dis(j.stopping==='stop'))}</div>`:''}
      </div>
    </section>
    <div class="stack">
      <div class="panel screen-panel">${canViewScreen(g)?liveScreenPanel():''}</div>
      <section class="panel progress-log">${cardHead('即時進度',badge(g.character,'blue'))}
        <div id="log-body">${eventStream(j,7)}</div>
      </section>
    </div>
  </div>`
}
function patchLive(before,j){
  const textAt=(id,v)=>{const el=$(id);if(el&&el.textContent!==v)el.textContent=v}
  textAt('#background-status',workPhase(j))
  if(!$('#live'))return
  textAt('#elapsed',elapsedLabel(j))
  textAt('#live-phase',workPhase(j))
  textAt('#done',number(j.done))
  textAt('#cards-played','已出牌 '+number(j.verified)+' / '+number(j.sent)+' 手')
  if($('#progress'))$('#progress').value=j.done||0
  for(const act of ['finish','stop']){
    const btn=$('#live [data-act="'+act+'"]')
    if(btn)btn.disabled=act==='stop'?j.stopping==='stop':!!j.stopping
  }
  const g=current()
  const panel=$('#live .screen-panel')
  if(!canViewScreen(g))panel.replaceChildren()
  else if(!panel.firstElementChild)panel.innerHTML=liveScreenPanel()
  scheduleLiveScreen()
  if(!before||['phase','transferStep','playStep','installNeeded','stopping','alreadySent','checkDownload'].some(k=>before[k]!==j[k])){
    $('#live-input').innerHTML=liveInput(g,j)
  }
  if(!before||before.phase!==j.phase||JSON.stringify(before.events)!==JSON.stringify(j.events)){
    $('#log-body').innerHTML=eventStream(j,7)
  }
}
