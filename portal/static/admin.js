'use strict'
const adminPhases={boot:'啟動手機',rent:'核對 VMOS 日租',restore:'還原 VMOS 備份',provision:'建立 Clousd 手機',play:'設定 Google Play',shutdown:'關機中',off:'已結束連線'}
groups.diagnostics=['任務診斷','book']
groups.incidents=['未知畫面','eye']
function adminPage(){
  const tabs=['tenants','users','audit','diagnostics']
  if(store.cloud)tabs.push('incidents')
  const subnav=`<nav class="management" aria-label="管理員選單">${tabs.map(menuItem).join('')}</nav>`
  if(!store.admin)return subnav+emptyRow('正在載入管理資料…')
  return subnav+({tenants,users,audit,incidents,diagnostics})[store.tab]()
}
function adminBinding(g){
  if(g.reserved){
    if(g.provider==='vmos'&&g.canLink&&g.vmosSetup==='assigned'&&g.canTransfer)return transferForm(g)
    return enrolPrompt(g)
  }
  if(!g.enabled)return `<p>此租戶已停用。</p>${navLink('tenants','租戶管理')}`
  const target=pick('id',g.id)
  return `<p>為這個角色選擇引繼方式。可以自己接回角色，或讓有權限的成員在這裡輸入引繼資料。</p>
    ${store.cloud?button('provider','安排 VMOS 引繼','link','primary wide',target+' '+pick('provider','vmos')):''}
    ${button('link-phone',store.cloud?'其他裝置選項':'安排引繼','phone',store.cloud?'wide':'primary wide',target)}
    ${button('manual','手動記錄遊戲資料','edit','text-btn',dis(g.busy))}`
}
function confirmLink(g){
  if(!g.canLink||g.active)return
  const vmos=g.vmosSetup==='new'
  if(!vmos&&g.cloudSetup!=='new')return launch('link')
  const body=vmos?`<p>租用一部香港 V08，24 小時內供「${e(g.character)}」使用。不自動續租。</p>
    <p>共用餘額會扣除 US$1。請準備遊戲引繼碼與引繼密碼，原有登入可能失效。</p>`:
    `${profileBox()}<p>將為「${e(g.character)}」建立並啟動 Clousd 專屬手機。共用餘額按量收費，開機參考費用 US$0.24／小時，住宅流量另計 US$2.50／GB。</p>`
  popup(vmos?'確認日租':'確認建立裝置',`<input type="hidden" name="nonce" value="${crypto.randomUUID()}">${body}`,vmos?'確認租用 · US$1':'建立並啟動','paid-link')
  if(!vmos&&!store.cloud)refreshProfile().catch(message)
}
function operatorLaunch(g,action,form){
  if(action==='link'){
    if(g.vmosSetup==='new'||g.cloudSetup==='new'){
      if(!form?.has('nonce'))throw new Error('請重新核對新裝置費用。')
    }
    if(g.cloudSetup==='new')return {createCloud:true}
    if(g.provider==='vmos')return {rentVmos:g.vmosSetup==='new',vmosTransfer:!!g.canTransfer,vmosDownload:!!g.canDownload}
  }
  if(store.cloud||!form)return {}
  return {
    knownResources:form.has('knownResources'),restartOnError:form.has('restartOnError'),
    ...(form.has('codexRecovery')?{codexRecovery:true,agentActions:form.get('agentMode')==='act',agentLimit:Number(form.get('agentLimit'))}:{})
  }
}
function localOptions(action){
  const g=current()
  if(store.cloud||!isAdmin()||action==='events'&&!g.router.codex)return launch(action)
  popup('本次執行設定',`<input type="hidden" name="action" value="${action}">
    <input type="hidden" name="nonce" value="${crypto.randomUUID()}">
    <p>角色「${e(g.character)}」 · ${actions[action]}</p>
    ${g.router.codex?`<label class="tick"><input type="checkbox" name="codexRecovery">啟用 Recovery Agent</label>
      <div id="agent-options" hidden>
        ${label('處理方式','<select name="agentMode"><option value="act">可操作</option><option value="read">只判讀選單</option></select>')}
        ${label('本次呼叫上限','<select name="agentLimit"><option value="1">1 次</option><option value="2">2 次</option><option value="3">3 次</option></select>')}
        <small>經 codex-proxy 把遮罩後的提示或牌點傳給 OpenAI，使用 Codex 額度。可操作模式能點擊已核對的按鈕或出牌，操作過程會記錄在本機。</small></div>`:''}
    ${action==='sync'?'<label class="tick"><input type="checkbox" name="knownResources">允許一次已核對的 20 或 21 MB 資源下載</label><label class="tick"><input type="checkbox" name="restartOnError">下載失敗時可重開遊戲一次</label>':''}`,
    '開始'+actions[action],'local-options')
}
function mcp(){
  if(!isAdmin())return
  popup('MCP 連線',`<p>管理員可透過 MCP 唯讀查詢角色、關卡、進度及任務紀錄。將權杖填入用戶端的 Bearer Token 欄位，請勿加進網址。</p>
    ${label('伺服器網址',`<input id="mcp-address" readonly value="${e(store.mcpEndpoint||location.origin+'/mcp')}">`)}
    ${button('copy','複製網址','copy','text-btn',pick('field','mcp-address'))}
    <p class="fine">從「紀錄」複製紀錄 ID，用 <code>get_job_log(job_id)</code> 查詢任務。若有可用的截圖，再用 <code>get_job_screenshot(job_id, incident_id)</code> 讀取診斷截圖。截圖可能顯示角色名稱和狀態列。</p>
    <div id="mcp-result" role="status"></div>
    <p class="fine">權杖長期有效，登出不影響使用。重新產生、撤銷、停用帳號、取消管理員權限或更改密碼都會令舊權杖失效。舊版短期權杖請重新產生。</p>
    <div class="actions">${button('issue-token','產生權杖','key','primary')}${button('revoke-token','撤銷權杖','stop','danger')}</div>
    ${store.cloud?button('test-grant','設定實機測試授權','play','wide'):''}`)
}
async function mcpToken(action){
  const box=$('#mcp-result')
  if(!box||!isAdmin())return
  const token=box.querySelector('[data-secret]')
  if(token)token.value=''
  box.replaceChildren()
  const controls=$$('#dialog-form [data-act$="-token"]')
  for(const control of controls)control.disabled=true
  let data
  try{data=await api('/api/mcp/token',{action})}
  finally{for(const control of controls)control.disabled=false}
  if(!box.isConnected||!isAdmin())return
  if(action==='revoke'){
    box.textContent='此帳號的權杖已撤銷。'
    return
  }
  if(typeof data.token!=='string'||!data.token||data.expires!==null)throw new Error('未收到有效的長效權杖，請重試。')
  box.innerHTML=`${label('存取權杖','<input id="mcp-token" readonly autocomplete="off" data-secret>')}
    ${button('copy','複製權杖','copy','wide',pick('field','mcp-token'))}
    ${hint('長效權杖只顯示這一次。請妥善保存，切勿分享或貼到對話。','warn')}`
  $('#mcp-token').value=data.token
}
const testGrantApi='/api/mcp/test-grant'
async function testGrant(action='status',payload={}){
  const form=$('#dialog-form')
  const {grant,token,endpoint}=await api(testGrantApi,{action,...payload})
  if(!form.isConnected||!isAdmin())return
  if(action==='revoke')showToast('已撤銷測試權杖。')
  const games=store.games.filter(g=>usesVmos(g)&&g.linked&&g.canOperate)
  const game=store.games.find(g=>g.id===grant?.game_id)
  const account=g=>g.name===g.character?g.name:g.name+' · '+g.character
  const summary=grant?`<section class="stack">
    <b>${Date.parse(grant.expires)<=Date.now()?'已到期':'已授權'} · ${e(game?account(game):grant.game_id)}</b>
    <p>每批 ${grant.rounds} 輪。${grant.expires?"到期時間 "+date(grant.expires,true):"長期有效，可隨時撤銷"}。</p>
    <p>${[grant.all_stages&&"所有開放關卡",grant.scan_events&&"掃描活動",grant.sync_role&&"同步角色"].filter(Boolean).join(" · ")}</p>
    <p>${grant.automatic_pool?'自動派機，可能產生日租及引繼':'只用原機'}</p>
    <p>${grant.budget_micro_usd==null?'未設定 Gemini 費用門檻':'Gemini 費用門檻 US$ '+grant.budget_micro_usd/1e6}</p>
    <details><summary>授權關卡 ID（${grant.stage_ids.length}）</summary>${grant.stage_ids.map(id=>`<p><code>${e(id)}</code></p>`).join('')}</details>
    ${button('test-revoke','撤銷測試權杖','stop','danger')}</section>`:''
  if(token){
    popup('測試授權已建立',`${label('測試伺服器網址',`<input readonly id="test-endpoint" value="${e(endpoint)}">`)}
      ${button('copy','複製網址','copy','text-btn',pick('field','test-endpoint'))}
      ${label('測試權杖','<input id="test-token" readonly autocomplete="off" data-secret>')}
      ${button('copy','複製測試權杖','copy','wide',pick('field','test-token'))}
      ${hint('測試權杖只顯示一次。請填入用戶端的 Bearer Token 欄位，勿貼到網址或對話。','warn')}${summary}`)
    $('#test-token').value=token
    return
  }
  const choices=games.map(g=>`<option value="${e(g.id)}">${e(account(g))}</option>`).join('')
  popup('MCP 實機測試',`${summary}
    ${choices?`${hint('允許用戶端啟動及停止指定關卡的實機測試，會消耗體力和 Gemini 費用。產生新測試權杖會撤銷舊測試權杖，唯讀權杖不受影響。','warn')}
    ${label('測試帳號',`<select id="test-game" name="game_id" required><option value="">請選擇帳號</option>${choices}</select>`)}
    <label class="tick"><input type="checkbox" name="persistent">長期有效，忽略有效時數。可隨時撤銷。</label>
    <label class="tick"><input type="checkbox" name="all_stages">此帳號現在及日後所有已解鎖且開放的關卡</label>
    <label class="tick"><input type="checkbox" name="scan_events">允許掃描活動</label>
    <label class="tick"><input type="checkbox" name="sync_role">允許同步角色</label>
    <div id="test-stages" role="group" aria-label="可測試關卡" aria-live="polite"></div>
    <div class="inputgrid">
      ${label('每批輪數','<input type="number" name="rounds" min="1" max="10" value="3" required>')}
      ${label('有效時數','<input type="number" name="hours" min="1" max="168" value="6" required>')}
      ${label('Gemini 門檻（US$）','<input type="number" name="budget" min="0.000001" step="0.000001" placeholder="選填">')}
    </div>
    <label class="tick"><input type="checkbox" name="automatic_pool" disabled>
      允許自動派機及引繼。無可用手機時可租用 V08（每部每日 US$1），日租另計，不受 Gemini 費用門檻限制。未勾選只用原機。</label>
    <small>授權期間不限批次。若設定費用門檻，每批開始前會檢查累計費用。最後一批可能超過門檻。</small>`:
    '<p>目前沒有可操作且已綁定的 VMOS 帳號。</p>'}`,choices?'產生測試權杖':'','test-grant')
  if(choices){
    const fields=$('#test-game').form.elements
    fields.persistent.onchange=()=>{fields.hours.disabled=fields.persistent.checked}
    fields.all_stages.onchange=()=>{$('#test-stages').hidden=fields.all_stages.checked}
  }
  if(games.length===1){
    $('#test-game').value=games[0].id
    await testStages($('#test-game'))
  }
}
async function testStages(select){
  const id=select.value,box=$('#test-stages')
  const automatic=select.form.elements.automatic_pool
  for(const name of ['all_stages','scan_events','sync_role'])select.form.elements[name].checked=false
  box.hidden=false
  automatic.checked=false
  automatic.disabled=true
  box.textContent=id?'正在載入可測試關卡…':''
  if(!id)return
  const game=await api(path(id))
  if(!select.isConnected||select.value!==id)return
  automatic.disabled=!(game.poolOwner&&game.selfService&&game.saved&&game.linked&&!game.paused)
  const rounds=select.form.elements.rounds
  rounds.max=Math.min(10,game.limit||10)
  if(rounds.valueAsNumber>Number(rounds.max))rounds.value=rounds.max
  const stages=game.catalogue.filter(q=>!q.expired&&!q.unlock)
  box.innerHTML=stages.length?'<b>可測試關卡（可多選）</b>'+stages.map(q=>
    `<label class="tick"><input type="checkbox" name="stage_ids" value="${e(q.id)}"><span>${e(q.title)} · ${e(q.level)}<small> · ${stageCost(q)}</small></span></label>`).join(''):'沒有可測試關卡。'
}
const powers={leased:'日租中',connecting:'連線中',stopped:'已關機',busy:'使用中',running:'運作中',starting:'開機中',unknown:'待核對',ready:'自管裝置就緒',attached:'已連接 ADB'}
function phoneStatus(t){
  const state=t.phone?.state||'unknown'
  if(t.pooled)return badge(t.paused?'管理暫停':t.saved?'自動管理':'待設定',t.paused?'amber':'mint')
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
function diagnostics(){
  const g=current()
  const tools=(store.games.length>1||!g?button('switch','選擇角色','switch'):'')+
    (g?button('recoveries','Agent 紀錄','book')+button('reload','重新整理','refresh'):'')
  const heading=header('任務診斷',g?g.character+' · 目前任務及最近 40 筆紀錄':'請先選擇角色',tools)
  if(!g)return heading
  const rows=[g.active,...g.history].filter(j=>j&&(j.routes||j.route||j.usage))
  return heading+`<div class="stack">${rows.map(j=>`<section class="panel">
    ${cardHead(logTitle(j),j.active?workBadge(j):logResult(j))}
    <p class="fine">${date(j.started,true)}</p>${logId(j.job)}${routeInfo(j)}${roundUsage(j)}
  </section>`).join('')||emptyRow('尚無任務診斷資料')}</div>`
}
function roundUsage(j){
  const rows=Object.entries(j.usage||{})
  if(!rows.length)return ''
  const sum=key=>rows.reduce((total,[,r])=>total+(r[key]||0),0)
  const usd=n=>'US$ '+(n/1e6).toFixed(6)
  const cost=({calls=0,unpriced=0,micro_usd=0})=>unpriced===0?usd(micro_usd):
    (calls>unpriced?'已知 '+usd(micro_usd)+' · ':'')+number(unpriced)+' 次未報價'
  const seconds=ms=>((ms||0)/1000).toFixed(2)+' 秒'
  const percent=(value,total)=>value!=null&&total>0?(100*value/total).toFixed(1)+'%':'—'
  const diagnostics=r=>{
    const labels={no_memory:'無相關記憶',visual_mismatch:'畫面不符',target_missing:'找不到目標',
      ambiguous:'候選衝突',stale_frame:'畫面已變',no_progress:'操作未推進',wait_expired:'等待後重新判斷'}
    const items=Object.entries(labels).filter(([key])=>r['nav_miss_'+key]>0)
      .map(([key,label])=>label+' '+number(r['nav_miss_'+key]))
    return items.length?'<br>導航診斷 · '+items.join(' · '):''
  }
  const predictions=r=>r.graph_predictions==null?'':`<br>Graph 預測 ${number(r.graph_predictions)} 次
    · 命中 ${number(r.graph_hits)} 次（${percent(r.graph_hits,r.graph_predictions)}）
    · 動態特徵命中 ${number(r.adaptive_hits)} 次
    · 戰況與結算接管率 ${percent(r.result_replays,r.result_replays+(r.outcome||0))}`
  const rates=r=>`導航記憶接管率 ${percent(r.nav_replays,r.nav_replays+(r.navigation||0))}
    · 戰鬥本機觀察時間佔比 ${percent(r.local_observe_ms,r.battle_ms)}
    · 重播成功率 ${percent(r.replay_success,r.replayed)}${predictions(r)}`
  const total=Object.fromEntries(['calls','unpriced','micro_usd','navigation','wait','images_sent','images_repeated',
    'graph_predictions','graph_hits','adaptive_hits','result_replays','outcome',
    'nav_replays','replayed','replay_success','local_observe_ms','battle_ms'].map(k=>[k,sum(k)]))
  if(!rows.some(([,r])=>r.graph_predictions!=null))total.graph_predictions=null
  if(rows.some(([,r])=>r.outcome&&r.result_replays==null))total.result_replays=null
  if(rows.some(([,r])=>r.navigation&&r.nav_replays==null))total.nav_replays=null
  if(rows.some(([,r])=>r.battle_ms&&r.local_observe_ms==null))total.battle_ms=null
  if(rows.some(([,r])=>r.replayed&&r.replay_success==null))total.replay_success=null
  const tiers=sum('new_tiers')
  const tierCost=tiers&&!total.unpriced?usd(total.micro_usd/tiers):'—'
  const metrics=`<p class="fine">${rates(total)}
    <br>Gemini 等待 ${number(total.wait)} 次 · 本機觀察 ${total.battle_ms?seconds(total.local_observe_ms)+' / '+seconds(total.battle_ms):'—'}
    ${total.images_sent?`<br>Gemini 已回報輸入 ${number(sum('input_tokens'))} tokens · 已送 ${number(total.images_sent)} 張影像（重送 ${number(total.images_repeated)} 張） · 重送比例 ${percent(total.images_repeated,total.images_sent)}`:''}
    ${j.action==='events'||tiers?`<br>公共知識命中 ${number(sum('public_hits'))} 次 · NEW 難度 ${number(tiers)} 個 · 平均每個 NEW 難度 ${tierCost}`:''}</p>`
  const average=j.done&&!total.unpriced&&!j.active&&j.done===j.count?' · 平均每輪 '+usd(total.micro_usd/j.done):''
  return `<details><summary>Gemini 累計 ${number(total.calls)} 次 · ${seconds(sum('elapsed_ms'))} · ${cost(total)}${average}</summary>${metrics}
    ${rows.map(([n,r])=>`<p class="fine"><b>${n==='0'?'準備及其他':'第 '+number(n)+' 輪'}</b>
    · ${number(r.calls||0)} 次（等待 ${number(r.wait||0)}、導航 ${number(r.navigation||0)}、戰況與結算 ${number(r.outcome||0)}）
    · 累計推理 ${seconds(r.elapsed_ms)} · ${cost(r)}
    ${n!=='0'?`<br>${rates(r)} · 影像重送比例 ${percent(r.images_repeated,r.images_sent)}`:''}
    <br>記憶候選 ${number(r.memory)} · 執行 ${number(r.replayed)} · 成功 ${number(r.replay_success)}
    · 本地等待 ${number(r.local_waits)} · 自然轉換 ${number(r.wait_success)}${diagnostics(r)}</p>`).join('')}</details>`
}
function routeInfo(j){
  const r=j.route
  const jev=store.cloud&&j.routes?.jev!=null?`<span>Jev 選單 ${number(j.routes.jev)} 次</span>`:''
  const replay=j.routes?.replayed!=null?` · 執行 ${number(j.routes.replayed)} 次 · 成功 ${number(j.routes.replay_success||0)} 次`:''
  const vision=store.cloud&&(r||j.routes?.memory!=null||j.routes?.vision!=null)?`<span>記憶候選 ${number(j.routes?.memory||0)} 次${replay} · Gemini ${number(j.routes?.vision||0)} 次</span>`:''
  if(!r)return jev||vision?`<div class="route-info">${jev}${vision}</div>`:''
  const names={login:'登入',lobby:'角色首頁',events:'活動與選關',inventory:'卡組與 SP',results:'結算',battle:'對局',loading:'載入中',recovery:'重新觀察'}
  const source=r.source==='local'?(r.handler==='battle'?'OpenCV · Poker Engine':store.cloud?'Worker 畫面核對':'本機畫面辨認'):r.source?.startsWith('systemone')?'System One（舊紀錄）':r.source==='disagreement'?'判斷不一致':'本機視覺規則'
  return `<div class="route-info"><b>${e(names[r.handler]||'待確認')}</b><span>${source}</span>${r.frames?`<span>連續 ${number(r.frames)} 幀 · ${number(r.span)} ms</span>`:''}
    ${j.routes?.recovery?`<span>重新觀察 ${number(j.routes.recovery)} 次</span>`:''}
    ${jev}
    ${vision}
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
function grantStatus(g){
  if(!g.grantUntil)return ''
  const expired=Date.parse(g.grantUntil)<=Date.now()
  return hint(expired?'未啟動的引繼授權已到期。請取消預留，再重新安排。':'指定持有人須在 '+date(g.grantUntil,true)+' 前啟動引繼。',expired?'warn':'')
}
function vmosPrompt(g){
  const status=g.vmosSetup
  const expired=Date.parse(g.leaseUntil)<=Date.now()
  const blocked=status==='uncertain'||expired
  const notes={
    new:'預裝日版 Dragon Poker。首次確認後才會扣款 US$1。請提前準備遊戲引繼資料。',
    locate:'核對已送出的訂單，繼續同一部日租機。不會重複扣款。',
    restoring:'已送出還原請求。繼續核對原批次，不會再次還原。',
    uncertain:'還原結果未明，請先在 VMOSCloud 核對原批次。已停止派工。',
    existing:'沿用已引繼的原機，只核對角色和同步資料。不會再次引繼或還原。',
    assigned:'使用已還原的專屬手機，繼續引繼或核對遊戲首頁。'
  }
  return `<section class="panel onboarding"><div><h2>${e(g.character)} · VMOS 香港 V08</h2>
    <p>${e(expired?'這部裝置的租期已結束。':blocked||g.canLink?notes[status]:'等待指定持有人完成角色綁定。')}</p>
    <small>${e(vmosTime(g))} · 請在租期結束前安排角色轉出</small></div>
    ${g.canLink&&!blocked?button('link',status==='new'?'核對日租安排':status==='existing'?'接回原機':'繼續原工作','link','primary',taskAttrs(g)):''}
    ${grantStatus(g)}${blocked?vmosLink():''}</section>`
}
async function vmosSetup(t){
  if(!isAdmin()||!store.cloud||!t||t.busy)return
  const switching=!!t.canSwitchVmos
  popup('VMOSCloud · 香港 V08',`<p role="status">正在由東京 Worker 核對已授權的原機、備份和日租報價…</p>
    ${hint('查詢期間不會下單、開啟 ADB 或更改原機。')}`)
  const panel=$('#dialog-form')
  const [{devices,offer}]=await Promise.all([api('/api/admin/devices?provider=vmos'),loadAdmin()])
  if(!isAdmin()||!panel.isConnected||panel!==$('#dialog-form'))return
  const ready=offer?.available&&offer.price===100
  const rows=devices.map(d=>`<label class="vm-option"><input type="radio" required name="device" value="${e(d.id)}">
    <span><b>接回已引繼的原機</b><small>${e(d.label)} · 不再扣費</small></span></label>`).join('')
  const state=!offer?'備份或報價未能核對，暫停新租。':!offer.stock?'香港 V08 暫時缺貨。':!ready?'VMOS 餘額不足，不會自動增值。':''
  const device=`<label class="vm-option"><input type="radio" required name="device" value="new" ${dis(!ready)}>
    <span><b>新租 V08 · 24 小時 · US$1</b><small>Android 13 · 還原已預裝遊戲的母機備份 · 不續租</small></span></label>`
  popup('VMOSCloud · '+t.name,`<input type="hidden" name="target" value="${e(t.id)}">
    <input type="hidden" name="revision" value="${t.revision}"><input type="hidden" name="provider" value="vmos">

    ${t.linked?'<input type="hidden" name="replace" value="yes">':''}
    <div class="cloud-plan"><div>${ico('phone',23)}<span><b>香港 V08 · ${e(t.character)}</b><small>專屬預留</small></span></div>
    ${offer?`<span>VMOS 餘額 US$${(offer.balance/100).toFixed(2)}</span>`:''}</div>
    <div class="vm-choices">${rows}${device}</div>
    <input type="hidden" name="owner" value="${store.u.id}">
    ${state?hint(state,'warn'):''}
    ${switching?`<label class="tick"><input name="switchVmos" type="checkbox" required>保留原有 Clousd 手機「${e(t.deviceLabel||t.setupLabel)}」，將此租戶的裝置預留改為 VMOS。原機不會被清除或轉給別人。</label>`:''}
    ${t.linked?hint('請先從原機取得引繼資料。換機過程會暫停刷關，只有同一角色能完成綁定。','warn'):''}
    ${devices.length?hint('接回原機前，請先核對到期時間和遊戲角色「'+t.character+'」。若名稱不同，請在「租戶管理」為該角色新增租戶。','warn'):''}
    ${hint('這裡只供處理舊有專屬角色。個人遊戲帳號請用「帳號」新增。')}`,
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
function needsAdmin(job){
  return isAdmin()&&!job?.stopping&&((job?.phase==='play'&&!!playHelp[job.playStep])||(job?.phase==='handoff'&&job.playStep==='opened'))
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
  return `${header('租戶管理','每位角色有獨立的設定和紀錄。',(store.cloud?button('pool','裝置池','phone')+button('master-backup','母機備份','refresh','primary')+button('new-account','新增遊戲帳號','plus','primary'):button('play-settings','Google Play','key')+button('cost','成本試算','settings')+button('new-game','新增租戶','plus','primary')))}
    <div class="tenant-grid">${store.games.map(g=>`<section class="panel tenantcard"${g.removing?' data-removing':''}>
    <div class="section-head"><h2>${e(g.name)}</h2>${g.removing?badge('移除中','amber'):g.enabled?(g.busy?workBadge(g.work):phoneStatus(g)):badge('已停用','amber')}</div>
    <div class="who">${gameBadge(g)}<div>${accountSubtitle(g)}<small>Lv. ${number(g.level)} · 上限 ${g.limit} 輪</small></div></div>
    <div class="tenantstats"><div>${gem('stp')}<span>STP</span><b>${number(g.stp)} / ${number(g.capacity)}</b></div><div>${gem('stones')}<span>龍石</span><b>${number(g.stones)}</b></div></div>
    ${g.removing?removalNotice(g):equipmentSummary(g)+grantStatus(g)}
    ${g.busy&&!g.removing?`<button type="button" class="tenant-task" data-act="view-task" data-id="${e(g.id)}">
      <i class="pulse"></i>${e(actions[g.busy])}${g.busy==='run'?' · '+number(g.work?.done)+' / '+number(g.work?.count)+' 輪':''}
      <span>${needsAdmin(g.work)?'前往處理':'查看進度'} ${ico('next',14)}</span></button>`:''}
    <p class="device">${ico('phone',15)}${g.deviceLabel?(g.provider==='vmos'?'VMOSCloud':g.provider==='adb'?'自管 ADB':'Clousd')+' · '+e(g.deviceLabel):'尚未指定裝置'}</p>
    <div class="actions">${button('view-game','查看帳號','arrow','',pick('id',g.id)+' '+dis(g.removing))}
      ${g.removing?'':`
      ${g.personal?'':button('edit-game','設定','settings','quiet',pick('id',g.id)+' '+dis(g.busy))}
      ${!g.pooled&&!g.linked&&!g.reserved&&g.enabled?button('link-phone','安排引繼','link','quiet',pick('id',g.id)+' '+dis(g.busy)):''}
      ${g.linked&&!g.pooled&&g.enabled?button('link-phone','換機','link','quiet',pick('id',g.id)+' '+dis(g.busy)):''}
      ${switchVmos(g)}
      ${g.checkOldPhone?button('check-old','核對 Clousd 電源','refresh','',pick('id',g.id)+' '+dis(g.busy)):''}
      ${g.canRelease&&g.enabled?button('release','取消預留','close','quiet',pick('id',g.id)+' '+dis(g.busy)):''}`}
      ${removalButton(g)}</div>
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
    ${hint('可操作的成員能使用已綁定角色。成員首次引繼前，管理員須在租戶管理授權日租。只讀成員可以查看遊戲資料及執行紀錄。')}`
}
function audit(){
  return `${header('操作紀錄','最近 70 項登入、權限及遊戲操作。',button('reload','重新載入','refresh'))}
    <section class="panel auditlist">${store.admin.audit.map(row=>`<div class="auditrow"><time>${date(row.at,true)}</time>
    <span>${e(row.actor)}</span><b>${e(row.event)}</b><span>${e([row.tenant,row.note].filter(Boolean).join(' · '))}</span>
    </div>`).join('')||emptyRow('暫時沒有紀錄')}</section>`
}
const incidentPath='/api/admin/screen-incidents'
const incidentPhase={...phases,home:'角色首頁',everyone:'選擇冒險方式',areas:'選擇地區',stage:'選擇關卡',confirm:'出發確認',
  return:'返回選單',menu:'遊戲選單',sync:'同步遊戲',events:'活動',event_list:'活動清單',collab:'活動詳情',
  category:'活動分類',cards:'卡片選單',deck:'主卡組',sp:'SP 裝備',
  difficulty:'選擇難度',return_home:'返回角色首頁',unknown:'未知階段'}
const incidentAction={tap:'點擊',swipe:'滑動',screenshot:'重新看畫面',finish:'交回任務核對',resume:'交回 Jev',wait:'等候',notice:'處理公告',download:'下載資源',transfer:'遊戲引繼',stop:'停止',rescan:'重新判讀',unknown:'未能判斷',
  home:'角色首頁',cards:'卡片選單',deck:'主卡組',sp:'SP 裝備',scroll:'捲動',special:'特別地下城',event_list:'活動清單',
  collab:'活動詳情',difficulty:'難度清單',category:'活動分類',entrance:'活動入口',back:'返回',dungeon:'普通地下城',
  everyone:'一起冒險',area:'地區',stage:'關卡',depart:'出發',confirm:'確認',results:'結算',teammates:'組隊畫面',
  victory:'回報本局勝利',returned:'已返回',observe:'觀察',done:'完成',ack:'操作回覆'}
const incidentModels={'google/gemini-4-neon':'Gemini 4 Neon','typesafe/jev-1.16':'Jev 1.16',agent:'模型',local:'本機'}
const incidentOutcome={proposed:'已建議',executed:'已執行',stopped:'已停止',waiting:'等候中',rejected:'已拒絕',failed:'失敗',
  acknowledged:'手機已回覆',verified:'結果已核實',learned:'已記下經驗'}
const incidentReason={risk:'操作有風險',protected:'受保護畫面',timeout:'判讀逾時',low_confidence:'信心不足',unavailable:'暫時無法判讀',
  tool_count:'沒有單一完整工具呼叫',tool_args:'工具參數無效',tool_forbidden:'此階段未提供該工具',
  invalid:'回應無效',stale:'畫面已過期',duplicate:'重複操作',cancelled:'任務已取消',no_action:'沒有可用操作',blocked:'操作受限',limit:'已達次數上限',
  ocr_unavailable:'暫時無法辨認文字',keyboard:'鍵盤仍開啟',keyboard_unavailable:'未能讀取鍵盤狀態',
  not_ready:'畫面尚未就緒',model_timeout:'模型逾時',no_progress:'未有進展',late:'回覆已過期',missing_target:'未找到目標',
  invalid_target:'目標位置無效',low_probability:'選項機率不足',low_validity:'未能確認目標可用',low_box_confidence:'定位信心不足',
  ambiguous:'目標不明確',mismatch:'結果不符',memory_hit:'找到相符經驗',memory_miss:'未找到相符經驗',memory_conflict:'經驗有衝突',
  menu_unverified:'未能核對選單',menu_changed:'選單已變更',model_disagreement:'模型判讀結果不一致',unconfirmed_input:'未能確認操作結果',
  incomplete_tiers:'未能核對所有難度',no_recognized_action:'未能辨認可用操作',home_unverified:'未能確認角色首頁',stp_unverified:'未能核對體力',
  stp_unavailable:'體力不足',cost_changed:'所需體力已變更',clear_unverified:'未能確認通關',quest_closed:'關卡已關閉',defeat:'戰敗',
  session_conflict:'登入衝突',login_unavailable:'未能登入遊戲',unknown_screen:'未能辨認畫面',recovery_unverified:'未能確認恢復結果',
  stream_error:'畫面串流異常',setup_error:'準備工作失敗',worker_error:'Worker 執行失敗',profile_unverified:'未能核對角色資料',unknown:'原因不明'}
const incidentLabel=(labels,key,fallback)=>Object.hasOwn(labels,key)?labels[key]:fallback
function decisionRow(d){
  const model=incidentLabel(incidentModels,d.model,'模型')
  const meta=[date(d.timestamp),d.called||d.model==='local'?model:'未呼叫模型']
  if(Number.isFinite(d.confidence))meta.push('信心 '+Math.round(d.confidence*100)+'%')
  if(Number.isFinite(d.elapsed_ms))meta.push(number(d.elapsed_ms)+' ms')
  if(Number.isInteger(d.http_status))meta.push('HTTP '+d.http_status)
  if(d.provider_code!=null)meta.push('供應商代碼 '+e(String(d.provider_code)))
  if(d.provider_message)meta.push(e(d.provider_message))
  if(d.input_tokens>0)meta.push('輸入 '+number(d.input_tokens)+' tokens')
  if(Number.isFinite(d.cost))meta.push('US$'+d.cost.toLocaleString('en-US',{maximumFractionDigits:10}))
  else if(d.called&&d.frame_ids?.length)meta.push('費用未提供')
  const frames=[]
  if(d.frame_ids?.length){
    const order=d.frame_ids.map((id,i)=>'#'+number(id)+(d.frame_ages_ms[i]?'（早 '+number(d.frame_ages_ms[i])+' ms）':''))
    frames.push(number(order.length)+' 幀',order.join(' → '))
    if(d.span_ms)frames.push('涵蓋 '+number(d.span_ms)+' ms')
    if(d.duplicates)frames.push('已略去 '+number(d.duplicates)+' 幀重複畫面')
  }
  const tone=['executed','verified','learned'].includes(d.outcome)?'mint':['failed','rejected','stopped'].includes(d.outcome)?'amber':'blue'
  return `<div class="incident-decision">
    ${badge(incidentLabel(incidentOutcome,d.outcome,'待核對'),tone)}
    <span><b>${incidentLabel(incidentAction,d.action,'未能判斷')}</b>${d.reason?' · '+incidentLabel(incidentReason,d.reason,'原因不明'):''}
      <small>${meta.join(' · ')}</small>${frames.length?'<small>'+frames.join(' · ')+'</small>':''}</span></div>`
}
function incidentRow(item,index,filtered){
  const target=pick('row',index),rows=item.decisions.map(decisionRow)
  const available=Number.isSafeInteger(item.id)&&item.id>0&&item.image===incidentPath+'/image?id='+item.id
  return `<article class="incident-row">
    <div><h2>${e(item.name||'已移除的帳號')}</h2><small>${date(item.created,true)}</small>
      ${badge(incidentLabel(incidentPhase,item.phase,'未知階段'),'amethyst')}</div>
    <div>${rows.pop()||'<small>尚未有判斷結果</small>'}
      ${rows.length?`<details><summary>較早的判斷（${rows.length}）</summary>${rows.reverse().join('')}</details>`:''}</div>
    <div class="incident-tools"><small>事件 ID ${e(item.id)} · 模型呼叫 ${number(item.attempts)} 次</small>
      ${available?button('incident-image','查看截圖','eye','quiet',target):'<small>無可用截圖</small>'}
      ${filtered?'':button('incident-job','只看此任務',null,'text-btn',target)}</div>
    </article>`
}
function incidents(){
  if(!store.cloud||!isAdmin())return ''
  if(!store.admin.screenPage)loadIncidents()
  const {job,cursors,data,failed}=store.admin.screenPage
  const sub=data?`${job?'此任務':'全部任務'} · ${number(data.episodes)} 次未知畫面 · 模型呼叫 ${number(data.calls)} 次`:''
  const tools=(job?button('incident-all','全部任務','back','text-btn'):'')+button('incident-refresh','重新整理','refresh','',dis(!data&&!failed))
  const head=header('未知畫面',sub,tools)
  if(!data)return head+`<div role="status">${emptyRow(failed?'未能讀取未知畫面，請重新整理。':'正在讀取未知畫面…')}</div>`
  const rows=data.incidents.map((item,i)=>incidentRow(item,i,!!job)).join('')
  return head+(job?logId(job):'')+`<section class="panel incident-list" aria-label="未知畫面紀錄">${rows||emptyRow('暫時沒有未知畫面')}</section>
    <div class="splitline"><small>診斷截圖最多保留 7 日，可能顯示角色名稱和狀態列。按「只看此任務」取得紀錄 ID，管理員可配合事件 ID 透過 MCP 讀取截圖。</small>
    <nav class="actions" aria-label="未知畫面分頁">${button('incident-prev','上一頁','back','quiet',dis(!cursors.length))}
      <small>第 ${number(cursors.length+1)} 頁</small>${button('incident-next','下一頁','next','quiet',dis(!data.next))}</nav></div>`
}
async function loadIncidents(job='',cursors=[]){
  if(!isAdmin()||!store.cloud||store.tab!=='incidents'||!store.admin)return
  const page={job,cursors},before=cursors.at(-1)
  const prior=store.admin.screenPage
  store.admin.screenPage=page
  if(prior)render()
  const query=new URLSearchParams({limit:'20'})
  if(job)query.set('job',job)
  if(before)query.set('before',before)
  try{
    const data=await api(incidentPath+'?'+query)
    if(Array.isArray(data.incidents))page.data=data
    else page.failed=true
  }catch{page.failed=true}
  if(store.admin?.screenPage===page&&isAdmin()&&store.cloud&&store.tab==='incidents')render()
}
async function showIncidentImage(item){
  if(!Number.isSafeInteger(item?.id)||item.id<=0||item.image!==incidentPath+'/image?id='+item.id)return
  popup('未知畫面 · '+date(item.created,true),'<p role="status">正在載入截圖…</p><img class="incident-image" alt="未知畫面截圖" hidden>')
  const img=modal.querySelector('.incident-image'),status=modal.querySelector('[role="status"]')
  const unavailable=()=>{status.textContent='截圖已過期或暫時無法讀取。'}
  try{
    const response=await fetch(item.image,{credentials:'same-origin',cache:'no-store',redirect:'error'})
    if(!img.isConnected)return
    if(response.status===401)return revoke()
    if(!response.ok||response.headers.get('Content-Type')!=='image/jpeg')return unavailable()
    const file=await response.blob()
    if(!img.isConnected)return
    const reader=new FileReader()
    img.onload=()=>{status.hidden=true;img.hidden=false}
    img.onerror=reader.onerror=unavailable
    reader.onload=()=>{if(img.isConnected&&store.cloud&&isAdmin())img.src=reader.result}
    reader.readAsDataURL(file)
  }catch{unavailable()}
}
function incidentActionClick(b){
  const page=store.admin?.screenPage
  if(!isAdmin()||!store.cloud||store.tab!=='incidents'||!page||!b.isConnected)return
  const {job,cursors,data}=page
  const item=data?.incidents[Number(b.dataset.row)]
  switch(b.dataset.act){
    case 'incident-all':return loadIncidents()
    case 'incident-refresh':return loadIncidents(job)
    case 'incident-prev':if(cursors.length)return loadIncidents(job,cursors.slice(0,-1));return
    case 'incident-next':if(data?.next)return loadIncidents(job,[...cursors,data.next]);return
    case 'incident-job':if(item?.job)return loadIncidents(item.job);return
    case 'incident-image':return showIncidentImage(item)
  }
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
    <div id="global-note" ${admin?'':'hidden'}>${hint('管理員可以檢視執行狀態和管理成員。個人引繼資料只可由持有人更新。','warn')}</div>
    <div id="grants" ${admin?'hidden':''}><h3>舊有角色指派</h3>
    ${store.games.filter(g=>!g.personal).map(g=>{
      const m=u?.tenants.find(v=>v.id===g.id)
      return `<label class="grant"><span>${e(g.name)} · ${e(g.character)}${g.enabled?'':'（停用）'}</span>
      <select name="grant-${g.id}"><option value="">無權限</option><option value="read" ${m&&!m.operate?'selected':''}>只供檢視</option>
      <option value="operate" ${m?.operate?'selected':''}>可操作</option></select></label>`
    }).join('')||emptyRow('尚未建立租戶')}</div>
    ${u?`<label class="tick"><input type="checkbox" name="active" ${u.active?'checked':''}> 啟用帳號</label>
       <label class="tick"><input type="checkbox" name="reset"> 重設密碼並產生新邀請</label>
       <small>停用、重設密碼或更改角色會令舊登入失效。移除操作權限也會要求停止相應工作。</small>`:''}
    ${hint('玩家可自行新增遊戲帳號。開始任務時可自動使用租機資源，請只邀請信任的成員。')}`,u?'儲存權限':'建立邀請','user','medium')
}
function invite(d){
  const local=location.hostname==='127.0.0.1'
  popup('邀請已建立',`<p>請把此連結私下交給 <b>${e(d.user.username)}</b>。限用一次，24 小時內有效。</p>
    ${label('邀請連結',`<input type="text" autocomplete="off" id="invite-link" readonly value="${e(d.invite)}">`)}
    ${button('copy','複製邀請連結','copy','wide primary')}
    ${local?hint('這個網址只可在本機開啟。成員請用另一個瀏覽器或私人視窗設定密碼。'):''}`)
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
  if(usesVmos(g))return popup('雲端辨認',`<b>共用遊戲控制器</b>
    <p>同步、活動掃描和刷關共用同一套畫面辨認流程。刷關會依照選定的關卡、輪數和 SP 策略執行。</p>
    ${hint('引繼表單由系統在本機處理。遊戲確認引繼後，Jev 可判讀選單，Gemini 可接手操作並查看每一步的結果。')}
    <p>畫面經 OpenRouter 傳送，會遮蓋狀態列、角色名牌和底部系統列。其他位置的遊戲 ID、訊息和隊友名稱仍可能出現在畫面中。</p>`)
  if(store.cloud)return popup('雲端辨認',`
    <b>角色視覺記憶</b>
    <p>這個角色有 ${number(g.router.verified)} 個已核對步驟。首次遇到新選單時，Worker 會將裁剪後的選單標籤交給 Gemini 全球端點判讀，可能產生費用。每次工作最多呼叫 24 次。</p>
    <p>Worker 會重新核對角色、按鈕和目標關卡。收到操作確認並觀察到預期畫面後，才會將視覺特徵及結果寫入資料庫。</p>
    <b>OpenCV + Poker Engine</b><p>即時出牌和 SP 在 Worker 內處理。Google Play 登入、遊戲更新等舊裝置提示由管理員處理。</p>`)
  popup('進階工具',`<p>VMOS 同步只更新首頁數值。活動可在刷關頁另行掃描。在無法讀取遊戲時，也可選用以下備用方式。</p>
    <div class="actions">${button('profile-import','匯入角色截圖','upload') }${button('event-import','匯入活動截圖','upload')}</div>
    <div class="divider"></div><b>OpenCV + Poker Engine</b>
    <p>出牌與 SP 在本機判斷，會核對最近 1.35 秒內的連續畫面。活動名稱及體力等文字也在本機讀取。</p>
    <b>Recovery Agent</b><p>${g.router.codex?'已找到 codex-proxy。使用 GPT-6.2-Sol · Ultrafast · low。選單卡住或有倒數但無法讀牌時，可讓 Agent 接手。登入和引繼期間不使用。':'這裡啟動的工作只會在本機重讀畫面，仍無法辨認時就停止。'}</p>
    ${button('local-run','進階刷關設定','run','wide')}${button('local-sync','進階同步設定','refresh','wide')}${button('local-events','進階掃描設定','refresh','wide')}${button('recoveries','查看 Agent 紀錄','book','wide')}`)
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
  const request=Symbol()
  box.playRequest=request
  const info=await api('/api/admin/google-play')
  if(!isAdmin()||!box.isConnected||box.playRequest!==request)return
  const ready=info.status==='ready',text=({ready:'已設定',missing:'未設定',locked:'請解鎖鑰匙圈',unavailable:'無法讀取'})[info.status]||'待核對'
  box.hidden=ready&&!!box.closest('[data-form=paid-link]')
  box.innerHTML=`<div class="splitline"><b>${ico('key',16)}Google Play</b>${badge(text,ready?'mint':'amber')}</div>
    ${info.window?'<small>請在 Mac 的設定視窗完成操作。</small>':!ready?'<small>在執行 Drapo 的 Mac 設定一次，完成後才可建立新手機。</small>':''}
    <div class="actions">${info.canConfigure?button('open-play-settings',ready?'更改或移除帳戶':'在 Mac 設定帳戶','settings','narrow',dis(info.window)):''}
    ${button('check-play-settings','重新核對','refresh','narrow')}</div>`
}
window.addEventListener('focus',()=>{
  if(isAdmin()&&!store.cloud&&modal.open&&$('[data-profile=play]'))refreshProfile().catch(message)
})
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
  const users=store.admin.users.filter(u=>u.active&&(store.cloud?u.id===store.u.id:u.role==='admin'||u.tenants.some(x=>x.id===t.id&&x.operate)))
  const candidates=store.admin.users.filter(u=>!store.cloud&&u.active&&u.role==='user'&&!u.tenants.some(x=>x.id===t.id))
  const extra=candidates.length?`<optgroup label="未分配此租戶 · 需要授權">${candidates.map(u=>`<option value="${u.id}" data-grant="yes">${e(u.username)}</option>`).join('')}</optgroup>`:''
  popup('建立專屬雲手機 · '+t.name,`
    <input type="hidden" name="target" value="${t.id}"><input type="hidden" name="revision" value="${t.revision}">
    <input type="hidden" name="provider" value="clousd"><input type="hidden" name="device" value="new">
    <div class="cloud-plan"><div>${ico('phone',23)}<span><b>Clousd · 日本</b><small>Android 14 · 日本住宅網絡</small></span></div>
      ${badge('共用餘額','mint')}</div>
    ${profileBox()}
    ${label('啟動持有人',`<select name="owner" required>${users.map(u=>`<option value="${u.id}" ${sel(u.id,store.u.id)}>${e(u.username)}${u.id===store.u.id?'（你）':''}</option>`).join('')}${extra}</select>`,store.cloud?'由管理員處理舊裝置。需要成員自行引繼時，請改用 VMOS。':'持有人可以在 Drapo 啟動設定。只有管理員可以處理手機上的提示及確認引繼。')}
    <label id="grant-operator" class="tick" hidden><input type="checkbox" name="grantOperator" required disabled>同時授予此成員操作本租戶的權限，包括使用共用餘額開機和刷關。取消預留後仍保留權限，可在「成員與權限」撤銷。</label>
    <ol class="transfer-steps"><li>持有人確認後自動建立及啟動一部新手機，往後沿用。</li>
    <li>${store.cloud?'持有人直接在手機上登入 Google Play、安裝日版遊戲並完成引繼。':'自動登入 Google Play、安裝及開啟日版遊戲。管理員在遊戲內完成引繼。'}</li>
    <li>核對角色首頁後同步資料，完成或逾時會嘗試關機。</li></ol>
    ${hint('預留不扣費。開機參考費用 US$0.24／小時，住宅流量另計 US$2.50／GB。')}`,
    '預留新機','reserve')
  return refreshProfile()
}
async function provider(t,source){
  if(!t||!isAdmin())return
  if(source==='vmos')return vmosSetup(t)
  await loadAdmin()
  if(source==='clousd')return cloudSetup(t)
  if(source==='existing')source='clousd'
  const seq=serial,local=source==='adb'
  popup('讀取可用裝置',emptyRow('正在核對預留狀態…'))
  const form=$('#dialog-form')
  const response=await api('/api/admin/devices?provider='+source)
  if(seq!==serial||form!==$('#dialog-form'))return
  if(!response.devices.length){
    popup('暫時沒有可用裝置',`<p>${local?'請由管理員用 scripts.register_android 登記已授權的自管 Android 裝置。':'需要名稱唯一、已關機且未分配的 Clousd 手機。這次查詢沒有開機或租用新裝置。'}</p>${button('link-phone','返回裝置來源','arrow','',pick('id',t.id))}`)
    return
  }
  const users=store.admin.users.filter(u=>u.active&&(store.cloud?u.id===store.u.id:u.role==='admin'||u.tenants.some(x=>x.id===t.id&&x.operate)))
  popup('預留專屬裝置 · '+t.name,`<input type="hidden" name="target" value="${t.id}"><input type="hidden" name="revision" value="${t.revision}"><input type="hidden" name="provider" value="${source}">
    ${t.linked?`<label class="tick"><input required type="checkbox" name="replace">確認為 ${e(t.character)} 換機。引繼開始前可取消預留，完成後舊裝置不會分配給其他人。</label>`:''}
    ${label(local?'自管 Android':'Clousd 手機',`<select name="device" required><option value="">請選擇裝置</option>${response.devices.map(d=>`<option value="${e(d.id)}">${e(d.label)}</option>`).join('')}</select>`)}
    ${label('引繼持有人',`<select name="owner" required><option value="">請選擇有操作權限的成員</option>${users.map(u=>`<option value="${u.id}">${e(u.username)}</option>`).join('')}</select>`)}
    ${hint('舊裝置由管理員處理。第一次開啟引繼後，此裝置會保留給這個角色。','warn')}`,'預留裝置','reserve')
}


async function submitAdmin(op,fd,d,tid,revision){
  if(!isAdmin()||op==='estimate')return
  if(op==='test-grant'){
    const all_stages=fd.has('all_stages'),stage_ids=all_stages?[]:fd.getAll('stage_ids')
    if(!all_stages&&!stage_ids.length)throw new Error('請選擇至少一個測試關卡。')
    return testGrant('issue',{game_id:d.game_id,stage_ids,rounds:Number(d.rounds),
      persistent:fd.has('persistent'),all_stages,scan_events:fd.has('scan_events'),sync_role:fd.has('sync_role'),
      hours:Number(d.hours),automatic_pool:fd.has('automatic_pool'),budget_micro_usd:d.budget?Math.round(Number(d.budget)*1e6):null})
  }
  if(op==='pool-master')return submitMaster(fd,revision)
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
    if(op==='reserve'&&Number(d.owner)===store.u.id&&(d.provider==='vmos'||d.device==='new')){
      await enter(d.target,'farm')
      if(current()?.id===d.target&&current()?.canLink&&(current().cloudSetup==='new'||current().vmosSetup==='new'))return confirmLink(current())
      return
    }
    await enter(d.target,'tenants')
    showToast(op==='reserve'?'已安排引繼。持有人可在控制台直接開始。':'已取消預留。')
    return
  }
  if(!tid||tid!==current()?.id||revision!==current().revision)throw new Error('租戶已更新，請重新核對。')
  if(op==='paid-link')return launch('link',revision,fd)
  if(op==='local-options')return launch(d.action,revision,fd)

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

async function adminAction(b){
  const d=b.dataset,g=current()
  if(d.act.startsWith('incident-'))return incidentActionClick(b)
  switch(d.act){
    case 'pool':return poolPanel()
    case 'master-backup':return poolPanel(true)
    case 'master-update':case 'master-resume':case 'master-abandon':return confirmMaster(b)
    case 'mcp':return mcp()
    case 'test-grant':return testGrant()
    case 'test-revoke':return testGrant('revoke')
    case 'issue-token':return mcpToken('issue')
    case 'revoke-token':return mcpToken('revoke')
    case 'refresh':return launch('refresh')
    case 'new-game': return gameForm()
    case 'edit-game': return gameForm(store.games.find(t=>t.id===d.id))
    case 'link-phone': return bind(store.games.find(t=>t.id===d.id))
    case 'check-old':
      await navigate('farm',d.id)
      if(current()?.id===d.id&&current().checkOldPhone)return launch('refresh')
      return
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

      return
    }
    case 'advanced':return advanced()
    case 'open-store':{
      if(!isAdmin()||g.managedPlay||g.active?.job!==d.job||g.active.phase!=='handoff'||!g.active.installNeeded)return
      await api(path(g.id,'open-store'),{job:d.job})
      showToast('已要求雲手機重開日版遊戲的商店頁。')

      return
    }
    case 'home-ready':{
      if((g.managedPlay?!isAdmin():!g.canLink)||g.active?.job!==d.job||g.active.phase!=='handoff')return
      await api(path(g.id,'ready'),{job:d.job,home:true})
      showToast('已提交，正在核對角色首頁。')

      return
    }
    case 'new-user': return userForm()
    case 'edit-user': return userForm(store.admin.users.find(t=>t.id===Number(d.id)))
    case 'copy': {
      const link=document.getElementById(d.field||'invite-link')
      if(!link)return
      link.select()
      try{await navigator.clipboard.writeText(link.value);b.textContent='已複製'}
      catch{throw new Error('已選取文字，請按 ⌘C 複製。')}
      return
    }

    case 'profile-import': return importDialog('profile')
    case 'event-import': return importDialog('activity')
    case 'recoveries':return agentHistory(d.job||'',d.before||'')
    case 'export-cases':return exportCases(d.scope)
    case 'zoom-evidence':{
      const box=b.closest('.agent-images')
      const large=box.classList.toggle('zoomed')
      b.setAttribute('aria-pressed',String(large))
      for(const figure of box.children)figure.hidden=large&&!figure.contains(b)
      return
    }
  }
}
function adminChange(el){
  if(el.id==='test-game')return testStages(el).catch(message)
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
}

async function poolPanel(focusMaster=false){
  if(!store.cloud||!isAdmin())return
  popup('裝置池概況','<p role="status">正在讀取任務及使用狀態…</p>')
  const first=$('#dialog-form')
  const summary=await api('/api/admin/pool')
  if(first!==$('#dialog-form'))return
  showPool(summary)
  if(focusMaster)$('#pool-master')?.focus()
}
function showPool(summary){
  if(!store.cloud||!isAdmin())return
  const states={busy:'執行中',idle:'可回收',retired:'已退役',quarantined:'隔離待核對',expired:'已到期'}
  const rows=summary.slots.map(s=>`<div class="cloud-plan"><span><b>${e(s.id.slice(0,6))} · ${e(s.role||'未分配')} · ${e(states[s.state]||'待核對')}</b>
      <small>${s.days} 日 · ${s.until?e(date(s.until,true))+' 到期':'尚未確認派機'}</small></span></div>`).join('')
  popup('裝置池概況',`<p>執行中 ${summary.busy}　可回收 ${summary.idle}　排隊 ${summary.waiting}　隔離 ${summary.quarantined}</p>
    ${hint('優先重用空閒位置。需要新機時自動租用香港 V08 一日，沒有可用位置時排隊。')}
    <section id="pool-master" tabindex="-1" aria-label="母機備份"></section>
    ${rows||emptyRow('尚未使用裝置。')}${button('pool','重新整理','refresh','wide')}`,'','','',null)
  paintMaster($('#dialog-form'),summary,120)
}

const masterForms=new WeakMap()
const masterStates={idle:'可更新',queued:'排隊中',running:'更新中',ready:'已啟用',failed:'更新失敗',review:'待核對',cleanup_pending:'待清理舊備份'}
const masterSteps={drain:'等候現有工作完成',verify:'核對母機及備份',version:'核對遊戲版本',calculate:'估算備份容量',submitting:'提交備份',
  backup:'建立備份',publish:'驗證並啟用備份',cleanup:'清理更早的備份',done:'完成',source:'核對來源',interrupted:'工作中斷',blocked:'暫時無法更新',
  outdated:'遊戲版本過舊',changed_version:'無法核對備份的遊戲版本'}
const masterGeneration=n=>n?'第 '+number(n)+' 版':'初始備份'
const masterGame=(version,code)=>version?`${e(version)}${Number.isSafeInteger(code)?'（'+code+'）':''}`:'未記錄'
function masterAction(m){
  if(!Number.isSafeInteger(m?.revision)||m.revision<0)return ''
  if(m.state==='review'&&['missing_batch','changed_version'].includes(m.step))return 'abandon'
  if(['review','cleanup_pending'].includes(m.state))return 'resume'
  return ['idle','ready','failed'].includes(m.state)?'update':''
}
function paintMaster(form,summary,remaining){
  const box=form.querySelector('#pool-master'),m=summary.master
  if(!m||!Object.hasOwn(masterStates,m.state)||!Number.isSafeInteger(m.generation)||m.generation<0){
    box.innerHTML=hint('暫時未能核對母機備份，請重新整理。','warn')
    return
  }
  const action=masterAction(m),busy=['queued','running'].includes(m.state)
  const abandon=action==='abandon'
  const label=abandon?'放棄本次更新':action==='resume'?(m.state==='cleanup_pending'?'繼續清理舊備份':'繼續核對備份'):'更新母機備份'
  const blocked=m.updateRequired&&['idle','ready'].includes(m.state)
  const tone=blocked?'amber':m.state==='ready'?'mint':busy?'blue':m.state==='idle'?'':'amber'
  const step=Object.hasOwn(masterSteps,m.step)?masterSteps[m.step]:''
  const previous=Number.isSafeInteger(m.previousGeneration)&&m.previousGeneration>=0
  const instruction=busy?'備份期間請勿操作母機。':action==='update'?'請先更新母機上的 Dragon Poker，再發布備份。':''
  const required=Number.isSafeInteger(m.blockedVersion)?'版本代碼須高於 '+m.blockedVersion+'。':''
  masterForms.set(form,summary)
  box.dataset.masterState=m.state
  box.dataset.masterGeneration=m.generation
  box.innerHTML=`<div class="master-heading"><h3>母機備份</h3>${badge(blocked?'需更新遊戲':masterStates[m.state],tone)}</div>
    <div class="master-meta">
      <span><small>目前備份</small><b>${masterGeneration(m.generation)}</b></span>
      <span><small>Dragon Poker（版本代碼）</small><b>${masterGame(m.gameVersion,m.versionCode)}</b></span>
      <span><small>保留的上一版</small><b>${previous?masterGeneration(m.previousGeneration):'尚無'}</b>
        ${previous?`<small>Dragon Poker ${masterGame(m.previousGameVersion,m.previousVersionCode)}</small>`:''}</span>
      <span><small>更新時間</small><b>${m.updated?e(date(m.updated,true)):'尚未更新'}</b></span>
    </div>
    ${m.updateRequired?hint('已暫停新的 VMOS 遊戲任務。'+instruction+required,'warn'):''}
    <div role="status">${!blocked&&step?`<b>${e(step)}</b>`:''}${!blocked&&m.message?`<p>${e(m.message)}</p>`:''}</div>
    ${button('master-'+(action||'update'),label,abandon?'close':'refresh',abandon?'danger wide':'wide',dis(!action))}
    ${busy?'<small data-master-poll>自動更新進度，關閉視窗不會中斷工作。</small>':''}`
  if(!busy)return
  const note=box.querySelector('[data-master-poll]')
  if(!remaining){note.textContent='已暫停自動更新，請按「重新整理」查看進度。';return}
  modal.expiry=setTimeout(async()=>{
    if(!box.isConnected||!store.cloud||!isAdmin())return
    try{
      const fresh=await api('/api/admin/pool')
      if(!box.isConnected||!store.cloud||!isAdmin())return
      if(fresh.master?.revision<m.revision)throw new Error()
      paintMaster(form,fresh,remaining-1)
    }catch{
      if(note.isConnected)note.textContent='未能更新進度，請按「重新整理」再核對。'
    }
  },5000)
}
function confirmMaster(b){
  const summary=masterForms.get(b.form),m=summary?.master,action=masterAction(m)
  if(!store.cloud||!isAdmin()||!b.isConnected||!action||b.dataset.act!=='master-'+action)return
  if(action==='abandon'){
    const reason=m.step==='changed_version'?'遊戲版本記錄缺失、與母機不符或版本過舊，無法啟用此批次。':'未收到備份批次編號。'
    popup('放棄本次更新',`<p>${reason}放棄後保留原有備份，Drapo 不會更改 VMOS 上的資料，也不會自動重試。</p>
      ${hint('若本次上傳已建立額外備份，請自行在 VMOS 核對及清理。','warn')}
      <label class="tick"><input name="confirmed" type="checkbox" required>
        我已在 VMOS 手動核對這部母機本次備份的上傳狀態，確認放棄本次更新。</label>`,
      '確認放棄','pool-master','',{revision:m.revision})
    masterForms.set($('#dialog-form'),summary)
    return
  }
  const resume=action==='resume',cleanup=m.state==='cleanup_pending'
  const title=cleanup?'繼續清理舊備份':resume?'繼續核對備份':'更新母機備份'
  const detail=cleanup?'新備份已啟用。系統會保留上一版，只清理更早由 Drapo 管理的備份。':
    (resume?'系統會繼續核對上一次的備份，不會再建立一份。':'系統會等現有任務完成，從指定母機建立新備份。')+'核對遊戲版本及備份後才會啟用，保留上一版，只清理更早由 Drapo 管理的備份。'
  const confirm=cleanup?'我已核對目前及保留的備份，確認繼續清理。':
    '我已在指定母機更新 Dragon Poker。遊戲已清除資料或從未啟動，沒有玩家登入或引繼資料，通知提示已停用。母機已開機且在線。'
  popup(title,`<p>${e(detail)}</p>
    ${cleanup?'':hint('備份期間請勿操作母機。共用機會在下次派發任務時核對版本，需要時才還原及重新引繼。')}
    <label class="tick"><input name="confirmed" type="checkbox" required>
      ${e(confirm)}</label>`,
    resume?'確認繼續':'確認更新','pool-master','',{revision:m.revision})
  masterForms.set($('#dialog-form'),summary)
}
async function submitMaster(fd,revision){
  const form=$('#dialog-form'),summary=masterForms.get(form),action=masterAction(summary?.master)
  if(!store.cloud||!isAdmin()||!action||!fd.has('confirmed')||revision!==summary.master.revision)return
  const submit=form.querySelector('[type=submit]')
  if(submit.disabled)return
  submit.disabled=true
  try{
    const {master}=await api('/api/admin/pool/master',{action,revision,confirmed:true})
    if(form.isConnected)showPool({...summary,master})
  }catch(err){
    if(!form.isConnected||!store.cloud||!isAdmin())return
    popup('核對母機備份',hint(err.status===409?'備份狀態已變更，請重新整理再核對。':'未能確認提交結果，請先重新整理查看進度。','warn')+
      button('pool','重新整理','refresh','wide'))
  }
}
