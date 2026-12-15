'use strict'
const $=s=>document.querySelector(s)
const $$=s=>[...document.querySelectorAll(s)]
const safe=value=>String(value??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))
const marks={
 pad:'M7 6h10q3 0 4 6l1 5q0 4-4 2l-3-3H9l-3 3q-4 2-4-2l1-5q1-6 4-6Z M6 11h4M8 9v4M16 12h.1M18 10h.1',
 history:'M3 12a9 9 0 1 1 2.6 6.4M3 5v7h6M12 7v5l3 2',
 refresh:'M21 10a9 9 0 0 0-15-5L3 9m0-6v6h6M3 14a9 9 0 0 0 15 5l3-4m0 6v-6h-6',
 check:'M5 12l4 4L19 6',map:'M3 5l6-2 6 3 6-2v15l-6 2-6-3-6 2ZM9 3v15M15 6v15',
 bolt:'M13 2L4 14h7l-1 8 10-13h-8Z',time:'M12 3a9 9 0 1 1 0 18 9 9 0 0 1 0-18Zm0 4v5l3 2',
 star:'M12 2l3 6 7 1-5 5 1 7-6-3-6 3 1-7-5-5 7-1Z',
 plus:'M5 12h14M12 5v14',minus:'M5 12h14',right:'M9 6l6 6-6 6',back:'M15 5l-7 7 7 7',
 lock:'M6 10h12a2 2 0 0 1 2 2v7a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2v-7a2 2 0 0 1 2-2ZM8 10V7a4 4 0 0 1 8 0v3M12 14v3',
 play:'M6 4Q6 2 8 3L20 11Q21 12 20 13L8 21Q6 22 6 20Z',
 power:'M12 2v10M6 5a9 9 0 1 0 12 0',
 screen:'M3 4h18v13H3ZM9 21h6M12 17v4M10 8l4 2.5-4 2.5Z',
 signal:'M4 18v-3M9 18v-6M14 18V9M19 18V5',
 alert:'M12 3a9 9 0 1 1 0 18 9 9 0 0 1 0-18ZM12 11v5M12 7v.2',
 close:'M6 6l12 12M6 18L18 6',stop:'M5 5h14v14H5Z',
 list:'M5 4h14v16H5ZM9 8h6M9 12h6M9 16h3',
 cloud:'M6 18a4 4 0 1 1 0-8 6 6 0 0 1 12 1 3.5 3.5 0 0 1 .5 7Z',
 flag:'M5 21V4q3-2 7 0t7 0v10q-3 2-7 0t-7 0',
}
const icon=(k,size=17)=>`<svg aria-hidden="true" width="${size}" height="${size}" viewBox="0 0 24 24" fill="${['play','stop','star','bolt'].includes(k)?'currentColor':'none'}" stroke="currentColor" stroke-linecap="round" stroke-linejoin="round" stroke-width="1.8"><path d="${marks[k]}"/></svg>`
$$('[data-icon]').forEach(el=>el.outerHTML=icon(el.dataset.icon,18))
const fmtTime=(date,seconds=false)=>new Intl.DateTimeFormat('zh-HK',{timeZone:'Asia/Hong_Kong',hourCycle:'h23',month:'numeric',day:'numeric',hour:'2-digit',minute:'2-digit',...(seconds?{second:'2-digit'}:{})}).format(new Date(date))
const duration=sec=>[Math.floor(sec/3600),Math.floor(sec/60)%60,Math.floor(sec)%60].slice(sec>=3600?0:1).map(n=>String(n).padStart(2,'0')).join(':')
const steps={check:'準備中',boot:'正在開機',login:'等候遊戲載入',navigate:'前往關卡',battle:'戰鬥中',results:'結算中',returned:'已回到選單',shutdown:'正在關機',off:'已核對關機',preview:'離線辨認中'}
const outcomes={success:'完成',stopped:'已停止',incomplete:'未完成',error:'異常'}
const states={stopped:'已關機',busy:'使用中',running:'運行中',starting:'開機中',unknown:'待核對'}
const modes={off:'只出牌',absolute:'絶発',both:'絶発＋洗牌 3'}
const modeNotes={off:'只按牌型及技能選牌，不會操作 SP 選單。',absolute:'全 CPU 隊伍中，遇到合適的攻擊牌時嘗試發動技能。',both:'全 CPU 組隊時可用絶発，末兩手欠缺關鍵牌時也可洗牌。'}
let entries=[],device={},historyRows=[],current=null,last=null
let id='grass',normalId='grass',eventId='ranma-easy',count=1,sp='absolute',offline=false
let tab='home',pending=false,refreshing=false,importing=false,stopping='',ready=false,offlineError=false
let historyMode='all',selectedHistory=null,noteTimer=null
const art={}
const byId=key=>entries.find(q=>q.id===key)
const pick=()=>byId(id)
const ended=q=>q.expired||Boolean(q.until&&Date.now()>=Date.parse(q.until))
const lock=()=>pending||current||refreshing||importing||offlineError
const dis=b=>b?' disabled':''
const title=q=>q.event?q.title+' · '+q.level:q.title
const groupOf=q=>q.custom?JSON.stringify([q.jp,q.until]):'base'
const groupLevels=q=>entries.filter(e=>e.event&&groupOf(e)===groupOf(q))
function eventMenu(q){
  const groups=new Map()
  for(const e of entries.filter(x=>x.event)) if(!groups.has(groupOf(e)))groups.set(groupOf(e),e)
  const menu=groups.size>1?
    `<select id="event-menu" aria-label="選擇活動"${dis(lock())}>${[...groups.values()].map(e=>`<option value="${e.id}"${groupOf(e)===groupOf(q)?' selected':''}>${e.custom?'本機 · '+safe(e.jp):'亂馬 ½ 聯動'}${ended(e)?'（已截止）':''}</option>`).join('')}</select>`:
    `${icon('flag',16)}スペシャルダンジョン`
  return `<div class="trail">${menu}<button class="link push" data-act="import"${dis(lock()||offline)}>${icon('plus',14)}${importing?'辨認中…':'匯入活動'}</button></div>`
}
const layout=key=>(art[key]??=scene(key))
const renderStatus=x=>{if($('#sr').textContent!==x)$('#sr').textContent=x}
function post(data){
  if (!window.webkit?.messageHandlers?.drapo) return offlineMessage()
  window.webkit.messageHandlers.drapo.postMessage(data)
}
function offlineMessage(){
  offlineError=true
  $('#loading').hidden=true
  notice('控制程式未連接。請從專案目錄開啟 Drapo.app。',true)
  if(ready) render()
}
function notice(text,sticky=false){
  clearTimeout(noteTimer)
  $('#notice').hidden=!text
  $('#notice').innerHTML=icon('alert')+'<span>'+safe(text)+'</span><button data-act="dismiss" aria-label="關閉提示">'+icon('close')+'</button>'
  if(text&&!sticky) noteTimer=setTimeout(()=>{$('#notice').hidden=true},6500)
}
function renderAccount(){
  const state=states[device.state]||'待核對'
  const time=device.time?'上次核對 '+fmtTime(device.time,true):'尚未取得雲手機狀態'
  $('#account').innerHTML=`<span class="machine" title="${safe(time)}"><span class="dot ${device.state==='stopped'?'idle':device.state==='unknown'?'warning':''}"></span>
    <span>Clousd</span>${current?.mode==='run'||!device.time||device.state==='unknown'?state:'上次'+state}</span>
    <span class="money" title="${safe(time)}">${device.balance?'US'+safe(device.balance):'—'}</span>
    <button class="icon-button ${refreshing?'turn':''}" data-act="refresh" title="${safe(time)} · 只查詢，不開機" aria-label="更新餘額及電源狀態"${dis(lock()||offline)}>${icon('refresh',16)}</button>`
}
function renderSelection(){
  const q=pick(),event=q.event
  const top=`<div class="title-row"><h1>選擇關卡</h1><div class="switch">
    <button data-kind="normal" aria-pressed="${!event}"${dis(lock())}>普通地下城</button>
    <button data-kind="event" aria-pressed="${event}"${dis(lock())}>限時活動</button>
    </div></div>`
  const normal=()=>`<div class="trail">${icon('map',16)} 旅立ちエリア ${icon('right',12)} はじまりの草原</div><div class="stages">${entries.filter(e=>!e.event).map(e=>`
    <button class="stage ${e.id===id?'selected':''}" aria-pressed="${e.id===id}" data-id="${e.id}" ${dis(lock())}>
    ${layout(e.id)}
    <span class="stp">${icon('bolt',13)} ${e.stp} STP</span>
    <span class="tick">${icon('check',18)}</span>
    <span class="caption"><strong>${safe(e.title)}</strong><span lang="ja">${safe(e.jp)}</span></span>
    </button>`).join('')}</div>`
  const eventView=()=>`${eventMenu(q)}
    <div class="events">
      <div class="stage event-banner selected">
        ${layout('event')}
        <span class="stp">${icon('time',14)}${ended(q)?'已截止':'至 '+fmtTime(q.until)+' 香港時間'}</span>
        <span class="tick">${icon('check',18)}</span>
        <div class="caption"><strong>${q.custom?safe(q.jp):'亂馬 ½ 聯動'}</strong><span lang="ja">${q.custom?'已匯入 · '+safe(q.level):safe(q.jp)}</span></div>
      </div>
      <div class="closed"><div class="thumb">${layout('night')}</div><div><b>覚醒の断頭台</b>
        <small>${Date.now()>=Date.parse('2026-12-18T02:59:00Z')?'本期已截止':'鬼級起需解鎖 ★13 · 18/12 10:59 截止'}</small></div><span>${icon('lock',14)}未開放</span></div>
      <div class="closed"><div class="thumb">${layout('moon')}</div><div><b>カグヤ姫伝</b>
        <small>${Date.now()<Date.parse('2026-12-25T03:00:00Z')?'25/12 維護後重開 · 目前只有獎勵頁':'等待重新核對活動及難度'}</small></div><span>${icon('time',14)}待更新</span></div>
    </div>`
  $('#selection').innerHTML=top+(event?eventView():normal())
}
function levels(q){
  if(!q.event) return `<div class="level-summary"><span>難度 <b class="star">${icon('star',16)} 1</b></span><span>每輪 <b>3 戰</b></span><span>最多 <b>9 STP</b></span></div>`
  return `<div class="field levels"><div class="label"><h3>選擇難度</h3><small>${q.stp} STP 內 · 3 戰</small></div>
    <div class="difficulty">${groupLevels(q).map(e=>`<button data-id="${e.id}" aria-pressed="${id===e.id}" ${dis(lock()||e.unlock||ended(e))}>
      <span>${safe(e.level)}</span>${e.unlock?`<small>${icon('lock',12)}★${e.unlock}</small>`:`<small>${e.stp} STP</small>`}</button>`).join('')}</div>
    <small class="hint">${q.custom?'只列出已匯入的難度。建議先離線試跑。':q.id==='ranma-hard'?'需 60 STP，難度較高。已核對出發頁，尚未實戰。':'鎖頭標示解鎖條件。Sora 在初級也曾戰敗，建議先試 1 輪。'}</small></div>`
}
function liveSettings(d){
  const preview=d.mode==='preview'
  const state=stopping==='stop'&&!['shutdown','off'].includes(d.phase)?'準備停止':steps[d.phase]
  const hand=(ranks,mark=false)=>ranks?.length?ranks.map(c=>`<b class="${mark&&c===d.rank?'chosen':''}">${safe(c)}</b>`).join(''):'—'
  const mode=preview?'離線選單核對':modes[d.sp]
  return `<div class="title-row"><h2>${preview?'離線試跑':'執行進度'}</h2><time class="chrono">${elapsed(d)}</time></div>
    <div class="quest-summary"><strong>${safe(title(byId(d.id)))}</strong><span>${mode}</span></div>
    <div class="live-title"><span class="spin"></span>${safe(state)}
      <span class="push">${preview?'本機樣本':d.done+' / '+d.count+' 輪'}</span></div>
    <progress max="${preview?6:d.count}" value="${preview?Math.min(6,d.events.length-1):d.done}"></progress>
    ${!preview?`<div class="last-hand"><div>上手場牌<span></span>${hand(d.field)}</div>
      <div>上手手牌<span></span>${hand(d.hand,true)}</div></div>`:''}
    <div class="log-title">最新動態<span class="push">${preview?'不產生費用':'已確認 '+d.verified+' / '+d.sent+' 手'}</span></div>
    ${timeline(d,preview?7:4)}
    <div class="action-footer"><div class="actions active">${actionButtons()}</div></div>`
}
function renderSettings(){
  const q=pick(),locked=lock(),active=Boolean(current)
  if(active){$('#settings').innerHTML=liveSettings(current);return}
  $('#settings').innerHTML=`<div class="title-row"><h2>刷關設定</h2>
    <span class="profile"><b>S</b>Sora <span>日版 PvE</span></span></div>
    <div class="quest-summary"><strong>${safe(title(q))}</strong>${q.custom?'':`<span lang="ja">${safe(q.jp)}</span>`}</div>
    ${levels(q)}
    <div class="field runs">
      <div class="label"><h3>輪數</h3><small>1 – 20 輪</small></div>
      <div class="run-row">
        <div class="stepper"><button aria-label="減少一輪" data-step="-1" ${dis(locked||count===1)}>${icon('minus',16)}</button>
        <input id="count" type="number" inputmode="numeric" min="1" max="20" aria-label="刷關輪數" value="${count}" ${dis(locked)}>
        <button aria-label="增加一輪" data-step="1" ${dis(locked||count===20)}>${icon('plus',16)}</button></div>
        ${[1,3,5,10].map(n=>`<button data-count="${n}" aria-pressed="${n===count}"${dis(locked)}>${n}</button>`).join('')}
      </div>
    </div>
    <div class="field skills"><div class="label"><h3>SP 技能</h3></div>
      <div class="switch">${Object.keys(modes).map(k=>`<button data-sp="${k}" aria-pressed="${sp===k}"${dis(locked)}>${modes[k]}</button>`).join('')}</div>
      <small class="hint">${modeNotes[sp]}</small>
    </div>
    <div class="action-footer">
      <div class="summary"><span>${icon('bolt',15)} 最多 <b id="total">${count*q.stp} STP</b></span><span>${icon('power',15)} 結束自動關機</span></div>
      <div class="actions ${active?'active':''}">${actionButtons()}</div>
    </div>`
}
function actionButtons(){
  const q=pick(),atEnd=['shutdown','off'].includes(current?.phase)
  if(!current) return `<button class="secondary" data-act="preview"${dis(lock())}>${icon('screen',18)}離線試跑</button>
      <button class="primary" data-act="start"${dis(lock()||offline||ended(q))}>${icon('play',16)}${ended(q)?'活動已截止':'開始刷關'}</button>`
  if(atEnd)return `<button class="secondary" disabled>${steps[current.phase]}</button>`
  if(current.mode==='preview')return `<button class="secondary" data-act="stop"${dis(stopping)}>取消離線試跑</button>`
  return `<button class="secondary" data-act="finish"${dis(stopping||!['battle','results'].includes(current.phase))}>${stopping==='finish'?'本輪後停止':'完成本輪後停止'}</button>
    <button class="danger" data-act="stop"${dis(stopping==='stop')}>${icon('stop',14)}${stopping==='stop'?'正在停止':'立即停止'}</button>`
}
function importDialog(){
  const popup=$('#review')
  popup.innerHTML=`<div class="modal-icon">${icon('map',24)}</div>
    <h2 id="reviewTitle">從截圖加入活動</h2>
    <p>一次選取同一活動的四張 Sora 截圖，順序不限。用完整直向畫面，比例 20:9，闊度 540 至 2160 像素，每張 PNG 或 JPEG 最多 12 MB。</p>
    <ol class="import-list"><li>活動列表，需看見活動名及完整日期</li><li>活動詳情，需看見紅色地下城入口</li><li>難度列表，需看見難度、STP 和戰數</li><li>該難度的出發確認頁，停在按 OK 之前</li></ol>
    <p>支援與本期相同版面、兩位數 STP、全 3 戰的日版活動。每個難度匯入一次。只在 Mac 辨認並保留關卡標籤，不會開機或上傳。</p>
    <div class="actions"><button class="secondary" data-act="cancel">取消</button><button class="primary" data-act="pick-activity">選擇四張截圖</button></div>`
  popup.showModal()
}
function review(){
  const q=pick()
  if(lock()||ended(q)||offline)return
  const popup=$('#review')
  popup.innerHTML=`<div class="modal-icon">${icon('cloud',24)}</div>
    <h2 id="reviewTitle">啟動雲手機刷關？</h2>
    <p>將使用 Clousd 現有餘額，開機時間及串流流量按服務商計費。</p>
    <div class="recap"><div>測試角色<b>Sora · 日版 PvE</b></div><div>目標<b>${safe(q.jp)} · ${safe(q.level)}</b></div>
    <div>輪數及體力<b>${count} 輪 · 最多 ${count*q.stp} STP</b></div>
    <div>SP 技能<b>${modes[sp]}</b></div></div>
    ${id==='ranma-hard'?'<p class="warn">上級尚未實戰。若實機少於 60 STP，會停止並關機，仍會產生開機費用。</p>':''}
    <p>保持 Mac 連線及程式開啟。體力不足時停止，不購買或補充體力。結束後會嘗試關機並核對。</p>
    <div class="actions"><button class="secondary" data-act="cancel" autofocus>取消</button><button class="primary" data-act="confirm">確認開機</button></div>`
  popup.showModal()
}

function elapsed(d){
  return d===current?duration(Math.max(0,(Date.now()-Date.parse(d.started))/1000)):duration(d.seconds)
}
function stats(d){
  if(d.mode==='preview')return '離線試跑 · 不開機'
  let result=`${d.done} / ${d.count} 輪　·　確認出牌 ${d.verified} / ${d.sent} 手`
  if(d.victories>d.done)result+=`　·　已通關 ${d.victories} 次`
  const change=d.balanceChangeCents
  if(Number.isSafeInteger(change)){
    const movement=(change<0?'−':change>0?'+':'')+'US$'+(Math.abs(change)/100).toFixed(2)
    result+=`　·　<span title="以本次開機前及關機後的帳戶餘額計算，可能有延後入帳或其他使用量。">帳戶餘額變化 ${movement}</span>`
  }
  return result
}
function timeline(d,limit=70){
  return `<ol class="timeline">${d.events.slice(-limit).reverse().map(e=>`<li class="${safe(e.tone)}"><time>${duration(e.t)}</time><span></span>${safe(e.text)}</li>`).join('')}</ol>`
}
function renderActivity(){
  const d=current||last
  const recent=historyRows[0]
  const activity=$('#activity')
  const link=`<button class="link" data-tab="history">查看紀錄 ${icon('right',14)}</button>`
  if(!d){
    activity.innerHTML=`<div class="state-row"><span class="status-icon">${icon('signal',21)}</span>
      <div><h3>待機中</h3><small>${recent?'上次'+(recent.mode==='preview'?'離線試跑':'刷關')+' · '+safe(title(byId(recent.id)))+' · '+outcomes[recent.result]:'離線試跑會核對關卡畫面，不會開啟雲手機。'}</small></div>${link}</div>`
    return
  }
  const active=d===current
  const name=active?(stopping==='stop'&&d.phase!=='shutdown'?'準備停止':steps[d.phase]):(d.mode==='preview'?'離線試跑':'刷關')+outcomes[d.result]
  const info=active?d.events.at(-1)?.text:d.message
  const fine=active||d.result==='success'
  activity.innerHTML=`<div class="state-row">
      <span class="status-icon ${fine?'':'warning'}">${active?'<span class="spin"></span>':icon(fine?'check':'alert',21)}</span>
      <div class="state-text"><h3>${safe(name)}<time id="elapsed">${elapsed(d)}</time></h3>
      <small>${safe(title(byId(d.id)))}　·　${stats(d)}</small></div>
      ${active?'':link}
    </div>
    <div class="detail-row"><span class="${fine?'':'warn'}">${safe(info)}</span>
    ${!active&&d.mode==='run'&&d.power?`<span class="${d.power==='stopped'?'good':'warn'}">${d.power==='stopped'?'已核對關機':'請核對電源狀態'}</span>`:''}</div>
    `
  renderStatus(name+' '+info)
}
function renderHistory(){
  const rows=historyRows.filter(d=>historyMode==='all'||d.mode===historyMode)
  const selected=rows.includes(selectedHistory)?selectedHistory:rows[0]
  $('#history').innerHTML=`<div class="title-row"><h1>執行紀錄</h1>
    <div class="switch">${[['all','全部'],['run','雲端刷關'],['preview','離線試跑']].map(([k,v])=>`<button data-filter="${k}" aria-pressed="${k===historyMode}">${v}</button>`).join('')}</div></div>
    <div class="trail">${icon('history',16)}最近 40 次 · 香港時間</div>
    ${current?`<button class="backlive" data-tab="home">${icon('back',16)} 返回正在執行的任務</button>`:''}
    ${!selected?`<div class="empty box">${icon('list',36)}<h2>還沒有執行紀錄</h2><p>刷關及離線試跑結束後，會在這裡顯示結果。</p><button class="secondary" data-tab="home">返回刷關控制</button></div>`:`
      <div class="history-grid">
        <div class="history-list">${rows.map(d=>`<button class="box record" data-record="${historyRows.indexOf(d)}" aria-pressed="${d===selected}">
          <span class="record-icon">${icon(d.mode==='run'?'cloud':'screen',19)}</span>
          <span><b>${safe(title(byId(d.id)))}</b><small>${fmtTime(d.started)} · ${d.mode==='preview'?'離線試跑':d.done+'/'+d.count+' 輪'}</small></span>
          <span class="push badge ${d.result==='success'?'good':'warn'}">${outcomes[d.result]}</span>
        </button>`).join('')}</div>
        <div class="box record-detail">
          <div class="title-row"><h2>${safe(title(byId(selected.id)))}</h2><time>${duration(selected.seconds)}</time></div>
          <p>${stats(selected)}</p>
          <div class="record-message">${safe(selected.message)}${selected.power==='stopped'?' · 已核對關機':''}</div>
          ${timeline(selected)}
        </div>
      </div>`}`
}
function render(){
  if(!ready)return
  $('#loading').hidden=true
  $('#home').hidden=tab!=='home'
  $('#history').hidden=tab!=='history'
  $$('nav button').forEach(btn=>{
    if(btn.dataset.tab===tab)btn.setAttribute('aria-current','page')
    else btn.removeAttribute('aria-current')
  })
  renderAccount()
  renderSelection()
  renderSettings()
  renderActivity()
  if(tab==='history')renderHistory()
}
function run(mode){
  if(lock())return
  last=null
  stopping=''
  pending=true
  $('#notice').hidden=true
  render()
  post({action:mode,id,count,sp,confirmed:mode==='run'})
}
function choose(key){
  const q=byId(key)
  if(!q||q.unlock||lock())return
  id=q.id
  if(q.event)eventId=id
  else normalId=id
  last=null
  render()
}
function setCount(value){
  count=Math.max(1,Math.min(20,Math.round(Number(value)||1)))
  renderSettings()
}
document.addEventListener('input',e=>{
  if(e.target.id!=='count'||lock())return
  const n=e.target.valueAsNumber
  if(Number.isInteger(n)&&n>0&&n<=20){
    count=n
    $('#total').textContent=(count*pick().stp)+' STP'
    $$('[data-count]').forEach(b=>b.setAttribute('aria-pressed',String(Number(b.dataset.count)===count)))
    $$('[data-step]').forEach(b=>b.disabled=(b.dataset.step==='1'?n===20:n===1))
  }
})
document.addEventListener('change',e=>{
  if(e.target.id==='event-menu'){choose(e.target.value);return}
  if(e.target.id==='count'&&!lock()){
    const n=e.target.valueAsNumber
    if(!(Number.isInteger(n)&&n>0&&n<=20))notice('輪數限 1 至 20 的整數，已調整為有效輪數。')
    count=Math.min(20,Math.max(1,Math.round(n)||1))
    e.target.value=String(count)
    $('#total').textContent=(count*pick().stp)+' STP'
  }
})
document.addEventListener('click',e=>{
  const button=e.target.closest('button')
  if(!ready||!button||button.disabled)return
  const a=button.dataset
  if(a.tab){
    tab=a.tab
    if(tab==='history'){historyMode='all';selectedHistory=null}
    render()
    window.scrollTo(0,0)
    return
  }
  if(a.filter){historyMode=a.filter;renderHistory();return}
  if(a.record){selectedHistory=historyRows[Number(a.record)];renderHistory();return}
  if(a.act==='dismiss'){$('#notice').hidden=true;return}
  if(a.act==='cancel'){$('#review').close();return}
  if(['finish','stop'].includes(a.act)&&current){
    stopping=a.act
    post({action:stopping})
    renderSettings()
    renderActivity()
    return
  }
  if(lock())return
  if(a.kind){choose(a.kind==='event'?eventId:normalId);return}
  if(a.id){choose(a.id);return}
  if(a.sp){sp=a.sp;renderSettings();return}
  if(a.count||a.step){setCount(a.count||count+Number(a.step));return}
  switch(a.act){
    case 'refresh':refreshing=true;render();post({action:'refresh'});break
    case 'preview':run('preview');break
    case 'import':importDialog();break
    case 'pick-activity':
      if(!$('#review').open)return
      $('#review').close()
      importing=true
      render()
      post({action:'pickActivity'})
      break
    case 'start':review();break
    case 'confirm':
      if(!$('#review').open)return
      $('#review').close()
      if(ended(pick())){notice('活動已截止，沒有開機。');render();return}
      run('run')
      break
  }
})
window.drapo=function(msg){
  if(msg.device)device=msg.device
  if(msg.history)historyRows=msg.history
  if(msg.type==='ready'){
    ready=true
    entries=msg.entries
    offline=msg.offline
    current=msg.current
    if(current){id=current.id;count=current.count;sp=current.sp}
  }else if(msg.type==='refreshed'){
    refreshing=false
    notice(msg.error||'已更新餘額和電源狀態，沒有開機。')
  }else if(msg.type==='progress'){
    const first=!current
    current=msg.current
    pending=false
    if(!first){
      renderAccount()
      renderActivity()
      renderSettings()
      return
    }
  }else if(msg.type==='end'){
    current=null
    pending=false
    last=msg.summary
    stopping=''
    selectedHistory=null
    if(last.saveError)notice('無法儲存執行紀錄。',true)
    if(last.result==='error'||last.power==='unknown')notice(last.message,true)
  }else if(msg.type==='issue'){
    pending=false
    refreshing=false
    importing=false
    notice(msg.text,true)
  }else if(msg.type==='imported'){
    entries=msg.entries
    eventId=id=msg.id
    tab='home'
    last=null
    count=1
    importing=false
    notice('已在本機核對並加入 '+title(pick())+'，沒有開啟雲手機。')
  }else if(msg.type==='cancelled'){
    importing=false
  }else if(msg.type==='disconnected'){
    offlineMessage()
    return
  }
  render()
  if(msg.type==='end'&&tab==='home'){
    const target=$('#notice').hidden?$('#activity'):$('#notice')
    target.scrollIntoView({block:'nearest'})
  }
}
setInterval(()=>{
  if(current&&$('#elapsed'))$('#elapsed').textContent=elapsed(current)
  if(current&&$('.chrono'))$('.chrono').textContent=elapsed(current)
  if(ready&&!lock()&&pick().event&&ended(pick())&&!$('[data-act="start"]')?.disabled)render()
},1000)
post({action:'hello'})
