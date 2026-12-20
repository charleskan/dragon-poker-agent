/* Exercise the real web UI and API with independent browser sessions. */
'use strict'
const {chromium}=require('playwright')
const assert=require('node:assert/strict')
const {randomBytes,randomUUID}=require('node:crypto')
const path=require('node:path')
const base=process.env.DRAPO_ORIGIN
assert.equal(process.env.DRAPO_TESTING,'1')
assert.match(base,/^http:\/\/127\.0\.0\.1:\d{4,5}$/)
assert.ok(path.basename(process.env.DRAPO_WEB_STATE).startsWith('drapo-check-'))
const fs=require('node:fs')
const mode=process.argv[2]
const password=()=>randomBytes(24).toString('base64url')
const button=(p,id)=>p.locator('[data-act="'+id+'"]:visible').first()
const click=(p,id)=>button(p,id).click()
const submit=p=>p.locator('form:visible button[type=submit]').first().click()
const closed=p=>p.waitForSelector('dialog',{state:'hidden'})
const read=(p,selector)=>p.locator(selector).first().innerText()
const tab=async(p,name)=>{
  if(['users','audit','incidents','diagnostics'].includes(name)&&!await p.locator('.management').count())await tab(p,'tenants')
  await p.locator('.navitem[data-tab="'+name+'"]:visible').first().click()
  await p.waitForSelector('.page.'+name)
}
const tabsIn=(p,selector)=>p.locator(selector+' .navitem').evaluateAll(items=>items.map(b=>b.dataset.tab))
async function accountNav(p,admin){
  assert.deepEqual(await tabsIn(p,'#top .tabs'),admin?['accounts','tenants']:['accounts'])
  assert.ok(await p.locator('.navitem[data-tab=accounts][aria-current=page]').isVisible())
}
async function accountList(p,admin=false){
  await p.waitForSelector('.page.accounts')
  await accountNav(p,admin)
  assert.equal(await p.locator('.account-tabs').count(),0)
}
async function gameNav(p,name,admin=false){
  await p.waitForSelector('.page.'+name+' .account-tools [data-act=tab][data-tab=accounts]')
  await accountNav(p,admin)
  assert.deepEqual(await tabsIn(p,'.account-tabs'),['farm','deck','history'])
  assert.ok(await p.locator('.account-tabs [data-tab="'+name+'"][aria-current=page]').isVisible())
}
async function openFarm(p,id,admin=false){
  await accountList(p,admin)
  await p.locator('.tenantcard [data-act=view-task][data-id="'+id+'"]').click()
  await gameNav(p,'farm',admin)
}
async function call(p,url,data){
  return p.evaluate(async({url,data})=>{
    const csrf=(await (await fetch('/api/session')).json()).csrf
    const r=await fetch(url,data?{method:'POST',headers:{'X-CSRFToken':csrf,'Content-Type':'application/json'},body:JSON.stringify(data)}:{})
    return [r.status,await r.json()]
  },{url,data})
}
async function layout(p){
  assert.ok(await p.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1))
  if(await p.locator('.modalbody:visible').count()){
    assert.ok(await p.evaluate(()=>document.querySelector('.modalbody').scrollWidth<=document.querySelector('.modalbody').clientWidth+1))
  }
}
async function cardSlots(p,expected){
  const loot=p.locator('.player .loot')
  assert.equal(await loot.locator('[data-card-slots] b').innerText(),expected)
  assert.equal(await loot.locator('[data-card-slots] small').innerText(),'卡位')
  assert.match(await loot.innerText(),/龍石/)
  assert.doesNotMatch(await loot.innerText(),/金幣|1,284,579|1284579/)
}
async function preview(p,name,fullPage=true){
  await layout(p)
  if(!process.env.NEON_QA)return
  const dir=process.env.NEON_QA
  assert.ok(path.basename(dir).startsWith('drapo-neon.'))
  await p.screenshot({path:path.join(dir,name+'.png'),fullPage,animations:'disabled'})
}
async function setPassword(p){
  const pwd=password()
  await p.fill('input[name=password]',pwd)
  await p.fill('input[name=again]',pwd)
  await submit(p)
  await closed(p)
  await p.waitForSelector('[data-act=account]')
  assert.equal(p.url(),base+'/')
  return pwd
}
async function invite(owner,p,name,grants){
  await tab(owner,'users')
  await click(owner,'new-user')
  await owner.fill('#dialog-form [name=username]',name)
  for(const [id,access] of grants)await owner.selectOption('[name="grant-'+id+'"]',access)
  await submit(owner)
  const link=await owner.inputValue('#invite-link')
  assert.ok(link.startsWith(base+'/#invite='))
  await click(owner,'dismiss')
  await p.goto(link)
  await p.waitForSelector('form[data-form=activate]')
  const pwd=await setPassword(p)
  assert.equal(await p.locator('[data-tab=users],[data-tab=tenants]').count(),0)
  assert.equal((await call(p,'/api/activate',{token:link.split('=')[1],password:pwd}))[0],410)
  return pwd
}
async function mcp(owner){
  const viewport=owner.viewportSize()
  await click(owner,'account')
  await click(owner,'mcp')
  assert.equal(await owner.inputValue('#mcp-address'),base+'/mcp')
  const info=await read(owner,'dialog')
  assert.match(info,/get_job_log\(job_id\)/)
  assert.match(info,/get_job_screenshot\(job_id, incident_id\)/)
  assert.match(info,/長期有效，登出不影響使用/)
  assert.match(info,/舊版短期權杖請重新產生/)
  await layout(owner)
  const issued=owner.waitForResponse(r=>r.url()===base+'/api/mcp/token')
  await click(owner,'issue-token')
  assert.equal((await (await issued).json()).expires,null)
  await owner.waitForSelector('#mcp-token')
  const token=await owner.inputValue('#mcp-token')
  assert.ok(token.length>80)
  await privateState(owner,[token])
  await owner.setViewportSize({width:320,height:800})
  await layout(owner)
  const rpc=()=>owner.request.post(base+'/mcp',{headers:{'Authorization':'Bearer '+token,'Accept':'application/json, text/event-stream'},
    data:{jsonrpc:'2.0',id:1,method:'tools/list',params:{}}})
  const tools=(await (await rpc()).json()).result.tools
  assert.deepEqual(tools.map(t=>t.name).sort(),['get_job_log','get_job_screenshot','get_progress','list_characters','list_stages'])
  await click(owner,'dismiss')
  await closed(owner)
  await privateState(owner,[token])
  await owner.setViewportSize(viewport)
  await click(owner,'account')
  await click(owner,'mcp')
  assert.equal(await owner.locator('#mcp-token').count(),0)
  await click(owner,'revoke-token')
  await owner.waitForFunction(()=>document.querySelector('#mcp-result')?.textContent.includes('撤銷'))
  assert.equal((await rpc()).status(),401)
  if(mode==='cloud'){
    await click(owner,'test-grant')
    await owner.waitForSelector('#dialog-form[data-form=test-grant]')
    assert.match(await read(owner,'dialog'),/MCP 實機測試/)
    await layout(owner)
  }
  await click(owner,'dismiss')
  console.log('Administrator MCP tools, token issuance and revocation passed.')
}
const infra=/VMOS|Clousd|雲手機|餘額|費用|扣費|收費|租用|日租|供應商|遠端裝置|Google Play|US\$|Worker/i
async function clean(p,consent=false){
  assert.doesNotMatch(await read(p,'body'),infra)
  assert.doesNotMatch(await read(p,'body'),/Jev|Gemini|Open\s*Router|記憶命中|視覺記憶|OpenCV|Poker Engine|模型呼叫|判讀/i)
  assert.equal(await p.locator('input[type=checkbox]').count(),consent?1:0)
  if(consent){
    const notice=await read(p,'[data-form=new-account]')
    assert.match(notice,/HTTPS/)
    assert.match(notice,/明文保存於資料庫/)
    assert.match(notice,/資料庫擁有人可讀取引繼碼和密碼/)
    assert.doesNotMatch(notice,/加密保存/)
    assert.ok(!await p.isChecked('[data-form=new-account] .tick input:required'))
  }
  assert.equal(await p.locator('a[target=_blank]').count(),0)
}
async function directSave(p,form,path,expected){
  const url=base+path
  const pending=p.waitForResponse(r=>r.request().method()==='POST'&&r.url()===url)
  await form.locator('button[type=submit]').click()
  const response=await pending
  assert.ok(response.request().headers()['x-csrftoken'])
  assert.deepEqual(response.request().postDataJSON(),{...expected,confirmed:true})
  assert.equal(response.status(),200)
  return response.json()
}
async function privateState(p,values){
  for(const v of values){
    assert.ok(!await p.evaluate(v=>JSON.stringify([localStorage,sessionStorage,document.body.innerHTML,location.href]).includes(v),v))
  }
}
async function createPersonal(p,alias,privateValues,{duplicateId,reloadBeforeReply=false}={}){
  await click(p,'new-account')
  const form=p.locator('dialog form[data-form=new-account]')
  await form.locator('[name=alias]').fill(alias)
  assert.equal(await form.locator('[name=character]').count(),0)
  const nonce=await form.locator('input[type=hidden][name=nonce]').inputValue()
  assert.ok(nonce)
  await clean(p,true)
  await layout(p)
  await form.locator('input[type=password][aria-label=引繼碼]').fill(privateValues[0])
  await form.locator('input[type=password][aria-label=引繼密碼]').fill(privateValues[1])
  await form.locator('.tick input').check()
  if(reloadBeforeReply){
    // Allow the real POST to finish, but withhold its response from the app until navigation.
    await p.evaluate(()=>{
      const send=window.fetch
      window.fetch=async(...args)=>{
        const response=await send(...args)
        if(new URL(response.url).pathname==='/api/my-games'){
          window.saveInFlight=args[1].keepalive&&args[1].redirect==='error'
          await response.arrayBuffer()
          return new Promise(()=>{})
        }
        return response
      }
    })
  }
  const [code,password]=privateValues
  const created=await directSave(p,form,'/api/my-games',{alias,nonce,code,password})
  if(duplicateId){
    assert.deepEqual(created,{duplicateAccount:duplicateId})
    await form.locator('[data-credential-warning]').waitFor()
    return
  }
  assert.ok(created.id)
  assert.deepEqual(created,{id:created.id,saved:true})
  if(reloadBeforeReply){
    assert.ok(await p.evaluate(()=>window.saveInFlight))
    assert.ok(await form.locator('[data-private]').evaluateAll(fields=>fields.length===2&&fields.every(f=>!f.value)))
    await p.reload()
    await openFarm(p,created.id)
  }
  await closed(p)
  await p.waitForSelector('.page.farm .farm-grid')
  const saved=(await call(p,'/api/games/'+created.id))[1]
  assert.ok(saved.saved&&!saved.linked&&!saved.active)
  for(const v of privateValues)assert.ok(!JSON.stringify(saved).includes(v))
  await privateState(p,privateValues)
  assert.equal(await p.locator('[data-form=transfer]').count(),0)
  assert.equal(saved.name,alias)
  assert.equal(await read(p,'.identity b'),alias)
  return created.id
}
async function duplicateTransfer(p,owned,privateValues,sent){
  await tab(p,'accounts')
  const ids=async()=>((await call(p,'/api/games'))[1].games.map(g=>g.id).sort())
  const before=await ids()
  const start=sent.length
  const newPassword='offline-duplicate-password'
  await createPersonal(p,'Alt copy',[privateValues[0],newPassword],{duplicateId:owned.id})
  const form=p.locator('dialog form[data-form=new-account]')
  const edit=form.locator('[data-act=edit-account][data-id="'+owned.id+'"]')
  assert.ok((await edit.innerText()).includes('編輯'))
  assert.deepEqual(await ids(),before)
  const unchanged=(await call(p,'/api/games/'+owned.id))[1]
  assert.ok(unchanged.saved&&!unchanged.active)
  for(const v of [...privateValues,newPassword])assert.ok(!JSON.stringify([sent,unchanged]).includes(v))
  await privateState(p,[...privateValues,newPassword])
  await edit.click()
  await p.waitForSelector('dialog [data-act=change-credentials]')
  assert.equal(await p.getAttribute('#dialog-form','data-tid'),owned.id)
  assert.equal(await read(p,'#modal-title'),'編輯 · '+owned.name)
  await click(p,'change-credentials')
  const fields=p.locator('dialog [data-form=transfer] [data-private]')
  await fields.first().waitFor()
  assert.equal(await p.getAttribute('#dialog-form','data-tid'),owned.id)
  assert.ok(await fields.evaluateAll(items=>items.length===2&&items.every(f=>!f.value)))
  await click(p,'dismiss')
  await openFarm(p,owned.id)
  assert.deepEqual(sent.slice(start).map(([url])=>url),[base+'/api/my-games'])
  console.log('Duplicate code opened the original edit dialog without a second account or worker launch.')
}
async function slowStart(page,pwd,art){
  // Hold the session handshake. The form must be usable immediately, preserve
  // both inputs and wait for a real CSRF token before posting exactly once.
  let release
  const wait=new Promise(resolve=>{release=resolve})
  const requests=[],images=[]
  page.on('request',req=>{
    const u=new URL(req.url())
    if(req.resourceType()==='image')images.push(u)
    if(u.pathname==='/api/login')requests.push(!!req.headers()['x-csrftoken'])
  })
  await page.route('**/api/console',async route=>{
    await wait
    await route.fallback()
  },{times:1})
  try{
    await page.goto(base+'/',{waitUntil:'domcontentloaded'})
    await page.fill('[name=username]','admin')
    await page.fill('[name=password]',pwd)
    await submit(page)
    await page.waitForSelector('.loginform[aria-busy=true]')
    assert.equal(requests.length,0)
    await page.locator('.poster .mascot').evaluate(img=>img.decode())
    assert.deepEqual(images.filter(u=>u.pathname.startsWith('/assets/hero')).map(u=>u.pathname),[art])
    assert.ok(images.every(u=>u.searchParams.has('v')))
  }finally{release()}
  await page.waitForSelector('[data-act=account]')
  if(mode==='cloud')await accountList(page,true)
  assert.deepEqual(requests,[true])
  await page.reload()
  await page.waitForSelector('[data-act=account]')
  if(mode==='cloud')await accountList(page,true)
  assert.equal(await page.locator('form[data-form=login]').count(),0)
  await page.close()
  console.log('Early sign-in preserved input, waited for CSRF, and reused the session on reload.')
}
async function noMasterAccess(page){
  assert.equal(await page.locator('[data-act=pool],[data-act=master-backup],#pool-master,[data-act=master-update],[data-act=master-resume],[data-act=master-abandon]').count(),0)
  assert.equal((await call(page,'/api/admin/pool'))[0],403)
  for(const action of ['update','resume','abandon']){
    assert.equal((await call(page,'/api/admin/pool/master',{action,revision:0,confirmed:true}))[0],403)
  }
}
const incidentPath='/api/admin/screen-incidents'
async function noIncidentAccess(page,image){
  assert.equal(await page.locator('[data-tab=incidents],[data-act=incident-image]').count(),0)
  for(const url of [incidentPath,image]){
    assert.equal(await page.evaluate(async url=>(await fetch(url)).status,url),403)
  }
}
async function screenIncidents(owner,player,viewer,id){
  await tab(owner,'diagnostics')
  await owner.locator('.page.diagnostics h1').waitFor()
  const summary=await owner.evaluate(()=>{
    const g=store.g
    const j={routes:{jev:2,vision:2,memory:3,replayed:2,replay_success:1},action:'run',job:'test',active:true,
      usage:{0:{calls:1,elapsed_ms:1400,micro_usd:50,navigation:1,nav_replays:0,input_tokens:800,images_sent:2,images_repeated:0,public_hits:1,new_tiers:2},
        2:{calls:1,wait:1,unpriced:1,elapsed_ms:200,nav_replays:2,replayed:2,replay_success:1,
          battle_ms:20000,local_observe_ms:16000,local_waits:3,wait_success:2,input_tokens:100,images_sent:2,images_repeated:1}},
      phase:'battle',target:'Test',count:3,done:1,started:new Date().toISOString(),events:[{text:'第 2 / 3 輪 · 戰鬥中',t:1}]}
    try{
      store.g={...g,character:'Test',active:j,history:[]}
      const html=livePanel(j)
      if(html.includes('Gemini')||html.includes('US$')||html.includes('記憶候選')||html.includes('接管率')||html.includes('本機觀察')||!html.includes('第 2 / 3 輪'))throw Error('live progress')
      const summary=diagnostics()
      j.usage[2].unpriced=0
      if(!roundUsage(j).includes('平均每個 NEW 難度 US$ 0.000025'))throw Error('NEW tier cost')
      const old=roundUsage({usage:{1:{navigation:2,calls:2}}})
      if(!old.includes('導航記憶接管率 —')||!old.includes('戰鬥本機觀察時間佔比 —')||!old.includes('重播成功率 —'))throw Error('legacy usage')
      return summary
    }finally{store.g=g}
  })
  for(const label of ['Jev 選單 2 次','Gemini 2 次','Gemini 累計 2 次 · 1.60 秒 · 已知 US$ 0.000050 · 1 次未報價',
    'Gemini 已回報輸入 900 tokens','已送 4 張影像（重送 1 張）','導航記憶接管率 66.7%','戰鬥本機觀察時間佔比 80.0%',
    '重播成功率 50.0%','重送比例 25.0%','Gemini 等待 1 次','本機觀察 16.00 秒 / 20.00 秒','公共知識命中 1 次',
    '平均每個 NEW 難度 —','本地等待 3 · 自然轉換 2','記憶候選 3 次 · 執行 2 次 · 成功 1 次'])assert.ok(summary.includes(label))
  const viewport=owner.viewportSize(),images=[]
  const trace=r=>{if(r.url().startsWith(base+incidentPath+'/image'))images.push(r.url())}
  owner.on('request',trace)
  for(const page of [owner,player]){
    for(const url of ['/api/console?game='+id,'/api/games','/api/games/'+id]){
      const [status,body]=await call(page,url)
      assert.equal(status,200)
      assert.doesNotMatch(JSON.stringify(body),/screen-incidents|"incidents"|google\/gemini-|data:image\/jpeg/)
    }
  }
  const listing=owner.waitForResponse(r=>new URL(r.url()).pathname===incidentPath)
  await tab(owner,'incidents')
  const data=await (await listing).json()
  assert.deepEqual([data.episodes,data.calls,data.incidents.length],[21,22,20])
  assert.doesNotMatch(JSON.stringify(data),/screenshot|data:image|\/9j\//)
  const item=data.incidents[0]
  assert.equal(item.decisions.at(-1).model,'google/gemini-4-neon')
  assert.equal(item.image,incidentPath+'/image?id='+item.id)
  const rows=owner.locator('.incident-row'),latest=rows.first()
  await latest.waitFor()
  assert.equal(await rows.count(),20)
  assert.match(await read(owner,'.page.incidents'),/全部任務 · 21 次未知畫面 · 模型呼叫 22 次/)
  const text=await latest.innerText()
  for(const label of ['Test account','未知階段','Gemini 4 Neon','處理公告','已執行','94%','472 ms',
                      '2 幀','#41（早 625 ms） → #43','涵蓋 970 ms','已略去 1 幀重複畫面','1,040 tokens','US$0.00004']){
    assert.ok(text.includes(label),'Missing incident detail '+label)
  }
  await latest.locator('summary').click()
  assert.match(await latest.innerText(),/HTTP 402 · 供應商代碼 402 · 可用額度不足/)
  await layout(owner)
  await owner.setViewportSize({width:390,height:844})
  await preview(owner,'admin-incidents')
  await latest.locator('[data-act=incident-job]').click()
  await owner.getByText('此任務 · 1 次未知畫面 · 模型呼叫 2 次').waitFor()
  assert.equal(await rows.count(),1)
  assert.equal(await read(owner,'.page.incidents .log-id code'),item.job)
  assert.ok((await latest.innerText()).includes('事件 ID '+item.id))
  await layout(owner)
  assert.deepEqual(images,[])
  const screenshot=owner.waitForResponse(r=>r.url()===base+item.image)
  await click(owner,'incident-image')
  const response=await screenshot
  assert.equal(response.status(),200)
  assert.equal(response.headers()['content-type'],'image/jpeg')
  assert.match(response.headers()['cache-control'],/no-store/)
  const img=owner.locator('dialog .incident-image:visible')
  assert.deepEqual(await img.evaluate(async el=>{await el.decode();return [el.naturalWidth,el.naturalHeight]}),[540,1200])
  await preview(owner,'admin-incident-image')
  await click(owner,'dismiss')
  await closed(owner)
  assert.equal(await owner.locator('.incident-image').count(),0)
  assert.doesNotMatch(await owner.evaluate(()=>JSON.stringify([localStorage,sessionStorage])),/screen-incidents|gemini|\/9j\//)
  await click(owner,'incident-all')
  await click(owner,'incident-next')
  await owner.getByText('第 2 頁').waitFor()
  assert.equal(await rows.count(),1)
  assert.equal(await owner.locator('[data-act=incident-image]').count(),0)
  await click(owner,'incident-prev')
  await owner.getByText('第 1 頁').waitFor()
  assert.deepEqual(images,[base+item.image])
  owner.off('request',trace)
  for(const page of [player,viewer]){
    assert.equal(await page.locator('[data-tab=diagnostics]').count(),0)
    await noIncidentAccess(page,item.image)
  }
  await owner.setViewportSize(viewport)
  await tab(owner,'tenants')
  console.log('Admin unknown screens, totals, job filter, pagination, on-demand mobile JPEG and player denial passed.')
}
async function masterBackup(owner){
  const url='/api/admin/pool',post=url+'/master'
  const [status,summary]=await call(owner,url)
  assert.equal(status,200)
  assert.deepEqual(summary.master,{state:'idle',step:'',revision:0,generation:0,message:summary.master.message,updated:null,
    gameVersion:null,versionCode:null,previousGeneration:null,previousGameVersion:null,previousVersionCode:null,
    updateRequired:false,blockedVersion:null})
  const viewport=owner.viewportSize(),sent=[]
  const form=owner.locator('dialog [data-form=pool-master]')
  const confirm=form.locator('input[name=confirmed][type=checkbox]:required')
  const update=owner.locator('#pool-master [data-act=master-update]')
  const resume=owner.locator('#pool-master [data-act=master-resume]')
  const shown=(state,generation)=>owner.waitForSelector(`#pool-master[data-master-state="${state}"][data-master-generation="${generation}"]`)
  // Only the administrator's writes and subsequent status polls are simulated.
  let master=summary.master
  await owner.route(base+post,route=>{
    const r=route.request()
    sent.push([r.method(),!!r.headers()['x-csrftoken'],r.postDataJSON()])
    const abandon=r.postDataJSON().action==='abandon'
    master={...master,state:abandon?'ready':'queued',step:abandon?'abandoned':'drain',revision:master.revision+1,updated:new Date().toISOString()}
    return route.fulfill({json:{master}})
  })
  assert.equal(await button(owner,'master-backup').innerText(),'母機備份')
  await preview(owner,'admin-master-shortcut')
  await owner.setViewportSize({width:390,height:844})
  await click(owner,'master-backup')
  await shown('idle',0)
  await owner.waitForSelector('#pool-master:focus')
  assert.deepEqual(sent,[])
  assert.equal(await form.count(),0)
  await preview(owner,'admin-master-dialog',false)
  await owner.getByText('尚未使用裝置。').waitFor()
  assert.match(await read(owner,'.master-meta'),/未記錄/)
  assert.equal(await owner.locator('[data-act=pool-enrol],[data-form=pool-capacity]').count(),0)
  await layout(owner)
  await update.click()
  assert.match(await read(owner,'[data-form=pool-master]'),/保留上一版/)
  assert.ok(!await confirm.isChecked())
  await form.locator('[type=submit]').click()
  assert.ok(await confirm.evaluate(el=>el.validity.valueMissing))
  await form.locator('.modalfoot [data-act=dismiss]').click()
  await closed(owner)
  assert.deepEqual(sent,[])
  master={...master,state:'ready',generation:1,gameVersion:'3.7.4',versionCode:374,previousGeneration:0,updateRequired:true,blockedVersion:374}
  await owner.route(base+url,route=>route.fulfill({json:{...summary,master}}))
  await click(owner,'pool')
  await shown('ready',1)
  assert.match(await read(owner,'#pool-master'),/版本代碼須高於 374/)
  assert.match(await read(owner,'.master-meta'),/初始備份/)
  await layout(owner)
  for(const [action,revision,state,step,generation] of [
    ['update',0,'review','backup',1],['resume',3,'cleanup_pending','cleanup',2],['resume',8,'ready','done',2]
  ]){
    assert.equal(await (action==='update'?resume:update).count(),0)
    await (action==='update'?update:resume).click()
    await layout(owner)
    assert.ok(!await confirm.isChecked())
    await confirm.check()
    await form.locator('[type=submit]').click()
    await shown('queued',master.generation)
    assert.deepEqual(sent.splice(0),[['POST',true,{action,revision,confirmed:true}]])
    assert.ok(await update.isDisabled())
    assert.equal(await resume.count(),0)
    master={...master,state,step,generation,revision:revision===0?3:revision+5}
    if(state==='cleanup_pending')Object.assign(master,{gameVersion:'3.7.5',versionCode:375,previousGeneration:1,
      previousGameVersion:'3.7.4',previousVersionCode:374,updateRequired:false,blockedVersion:null})
    // Check automatic polling once, then exercise manual refresh for both resumptions.
    if(action==='resume')await owner.locator('dialog [data-act=pool]').click()
    await shown(state,generation)
  }
  assert.ok(await update.isEnabled())
  assert.equal(await resume.count(),0)
  assert.match(await read(owner,'.master-meta'),/3\.7\.5（375）[\s\S]+3\.7\.4（374）/)
  assert.doesNotMatch(await read(owner,'#pool-master'),/版本代碼須高於/)
  await layout(owner)
  master={...master,state:'review',step:'changed_version',revision:14}
  await owner.locator('dialog [data-act=pool]').click()
  await shown('review',2)
  assert.equal(await resume.count(),0)
  await click(owner,'master-abandon')
  assert.match(await read(owner,'[data-form=pool-master]'),/無法啟用此批次/)
  await confirm.check()
  await form.locator('[type=submit]').click()
  await shown('ready',2)
  assert.deepEqual(sent.splice(0),[['POST',true,{action:'abandon',revision:14,confirmed:true}]])
  await click(owner,'dismiss')
  await owner.unroute(base+post)
  await owner.unroute(base+url)
  await owner.setViewportSize(viewport)
  assert.deepEqual((await call(owner,url))[1].master,summary.master)
  console.log('Master confirmation, required update, version retention, review and cleanup passed with simulated updates.')
}
async function copyLogId(p,expected){
  assert.match(expected,/^[\da-f]{8}-(?:[\da-f]{4}-){3}[\da-f]{12}$/i)
  assert.equal(await read(p,'dialog .log-id code'),expected)
  await p.evaluate(()=>Object.defineProperty(navigator,'clipboard',{configurable:true,value:{
    writeText:async value=>{window.__copiedLogId=value}
  }}))
  await click(p,'copy-log-id')
  await p.locator('dialog [data-act=copy-log-id]:has-text("已複製")').waitFor()
  assert.equal(await p.evaluate(()=>window.__copiedLogId),expected)
  await p.evaluate(()=>{delete navigator.clipboard;delete window.__copiedLogId})
}
async function scanFeedback(p,game){
  // Simulate completed scans using the real snapshot listener and the detail response it reads.
  const url='/api/games/'+game,detail=(await call(p,url))[1],viewport=p.viewportSize()
  const scan={at:'2026-01-01T12:00:01Z',rows:[{title:'活動 A',until:null,locked:[],levels:[]}],keys:[]}
  const levels=[{name:'初級',access:'open',stp:10},{name:'上級',access:'open',stp:null},
    {name:'鬼級',access:'locked',stp:30},{name:'竜級',access:null,stp:40}]
  const stage={event:true,title:'活動 A',jp:'活動 A',until:null,stp:null}
  const events=levels.map(({name,stp},i)=>({...stage,id:'tier-'+i,level:name,stp}))
  events.push({...stage,id:'shared',level:'EX',until:'2020-01-01T00:00:00Z'})
  const retained='掃描活動時未能確認難度，保留上次活動紀錄。'
  const check=async(result,message,started,extra={},entries=[])=>{
    const job={action:'events',job:randomUUID(),result,message,started,updated:'2026-01-01T12:02:00Z',seconds:1,...extra}
    const activities=entries.length?{...scan,observations:[{title:stage.title,until:null,levels}]}:scan
    const data={...detail,activities,catalogue:detail.catalogue.filter(q=>!q.event).concat(entries),history:[job]}
    await p.route(base+url,route=>route.fulfill({json:data}),{times:1})
    await p.evaluate(job=>{
      stream.close()
      const g=current()
      g.active={action:job.action,job:job.job,active:true}
      const progress={...g,active:null,last:job.job}
      const data=JSON.stringify({games:store.games,selected:g.id,progress})
      stream.dispatchEvent(new MessageEvent('snapshot',{data}))
    },job)
    await p.waitForSelector('[data-act=log][data-job="'+job.job+'"]')
    assert.equal(await p.getAttribute('#stages [data-value=event]','aria-pressed'),'true')
    if(!entries.length)assert.equal(await p.locator('[data-act=run]').count(),0)
    await layout(p)
    await clean(p)
    return job.job
  }
  const start='2026-01-01T12:00:00Z'
  await check('success','已掃描 1 個活動，核對到 0 個難度。',start,{scanPartial:false})
  assert.match(await read(p,'.plan'),/掃描完成，目前未有可選的活動難度/)
  await check('success','已記錄 1 個活動、4 個難度，其中 4 個可選。',start,{scanPartial:false},events)
  assert.equal(await p.locator('.event-list [data-act=stage]').count(),5)
  assert.equal(await p.locator('.event-list .mission .fine').count(),0)
  assert.match(await read(p,'.event-list'),/時限未確認/)
  for(const {id,stp} of events){
    const item=p.locator('.event-list [data-id="'+id+'"]')
    assert.ok(await item.isEnabled())
    await item.click()
    assert.ok(await button(p,'run').isEnabled())
    if(id==='tier-2')assert.match(await item.textContent(),/掃描時未解鎖/)
    if(id==='tier-3'||id==='shared')assert.match(await item.textContent(),/解鎖狀態待確認/)
    if(stp==null){
      await p.evaluate(()=>setCount(2))
      assert.equal(await read(p,'.estimate strong'),'STP 待確認')
    }
    await layout(p)
  }
  const partial='已讀取活動，另有 1 個難度需要重新掃描。'
  await check('success',partial,start,{scanPartial:true})
  assert.match(await read(p,'.plan'),/部分完成/)
  assert.ok((await read(p,'.plan')).includes(partial))
  assert.doesNotMatch(await read(p,'.plan'),/掃描完成/)
  assert.equal(await read(p,'.recent .badge.amber'),'部分完成')
  await check('success','看到 2 個活動。未能確認已返回角色首頁。',start)
  assert.match(await read(p,'.plan'),/部分完成.*未能確認已返回角色首頁/)
  await p.setViewportSize({width:320,height:800})
  const warning='部分活動的難度仍待核對。'
  const id=await check('success','已完成。',start,{events:[
    {tone:'warn',text:warning,t:1},{tone:'warn',text:'Worker · Jev · Gemini · OpenRouter · 記憶命中',t:2}
  ]})
  assert.match(await read(p,'.plan'),/部分完成.*仍待核對/)
  assert.equal(await read(p,'.recent .logmsg:visible'),warning)
  await click(p,'log')
  assert.equal(await read(p,'dialog .badge.amber'),'部分完成')
  assert.ok((await read(p,'dialog')).includes(warning))
  await copyLogId(p,id)
  await layout(p)
  await clean(p)
  await click(p,'dismiss')
  await check('incomplete',retained,'2026-01-01T12:01:00Z')
  assert.ok((await read(p,'.plan')).includes(retained))
  assert.doesNotMatch(await read(p,'.plan'),/掃描完成/)
  assert.equal(await read(p,'.recent .logmsg:visible'),retained)
  await tab(p,'history')
  assert.equal(await read(p,'.logs .logmsg:visible'),retained)
  await click(p,'log')
  assert.ok((await read(p,'dialog')).includes(retained))
  await layout(p)
  await click(p,'dismiss')
  await p.setViewportSize(viewport)
  await p.evaluate(game=>enter(game,'farm'),game)
  console.log('Completed, partial and failed scans, legacy warnings and mobile log ID copy passed.')
}
async function simulateGameUpdate(p,updateRequired){
  // Inject a change through the snapshot listener without touching the shared test database.
  await p.evaluate(updateRequired=>{
    const g=current(),progress={...g,last:g.history[0]?.job||null}
    if(updateRequired)stream.close()
    const data=JSON.stringify({games:store.games,selected:g.id,progress,updateRequired})
    stream.dispatchEvent(new MessageEvent('snapshot',{data}))
    if(!updateRequired)connect()
  },updateRequired)
  await p.waitForSelector('[data-update-notice]',{state:updateRequired?'visible':'hidden'})
  if(updateRequired){
    assert.match(await read(p,'[data-update-notice]'),/已排隊的任務/)
    await clean(p)
    await layout(p)
  }
}
async function liveScreen(p,admin,viewer,id,logs){
  const game='/api/games/'+id,url=game+'/live-screen'
  const toggle=button(p,'live-screen'),panel=p.locator('#live-screen'),image=panel.locator('img')
  await toggle.waitFor()
  assert.match(await toggle.innerText(),/即時畫面/)
  assert.equal(await toggle.getAttribute('aria-expanded'),'false')
  assert.ok(await panel.isHidden())
  assert.ok(!logs.includes(url))
  const {active,canWatch}=(await call(p,game))[1]
  assert.equal(canWatch,true)
  const payload={job:active.job}
  const poll=()=>p.waitForResponse(r=>r.url()===base+url)
  const pending=poll()
  await toggle.click()
  const first=await pending
  assert.equal(first.status(),204)
  assert.ok(first.request().headers()['x-csrftoken'])
  assert.deepEqual(first.request().postDataJSON(),payload)
  assert.equal(await toggle.getAttribute('aria-expanded'),'true')
  assert.ok(await panel.isVisible())
  assert.ok(await image.isHidden())
  assert.match(await read(p,'#live-screen .screen-window span'),/等候手機畫面/)
  const frame=await poll()
  assert.match(frame.headers()['cache-control'],/no-store/)
  assert.equal(frame.status(),200)
  assert.equal(frame.headers()['content-type'],'image/jpeg')
  // Chromium may discard the network body after the page consumes it as a Blob.
  await image.waitFor()
  const src=await image.getAttribute('src')
  assert.ok(src.startsWith('data:image/jpeg;base64,/9j/'))
  const jpeg=src.split(',')[1]
  assert.deepEqual(await image.evaluate(async img=>{await img.decode();return [img.naturalWidth,img.naturalHeight]}),[360,800])
  assert.match(await read(p,'[data-screen-status]'),/更新於.*\d{1,2}:\d{2}:\d{2}/)
  assert.ok(await button(p,'stop').isEnabled())
  for(const other of [admin,viewer]){
    const [status,error]=await call(other,url,payload)
    assert.equal(status,403)
    assert.ok(!('jpeg' in error))
  }
  for(const endpoint of [game,'/api/console?game='+id]){
    const data=(await call(p,endpoint))[1]
    assert.ok(!JSON.stringify(data).includes(jpeg))
  }
  assert.ok(!await p.evaluate(v=>JSON.stringify([localStorage,sessionStorage]).includes(v),jpeg))
  const refreshed=await poll()
  assert.deepEqual(refreshed.request().postDataJSON(),payload)
  assert.equal(refreshed.status(),200)
  assert.ok(await image.isVisible())
  await preview(p,'personal-screen')
  const viewport=p.viewportSize()
  await toggle.click()
  assert.equal(await toggle.getAttribute('aria-expanded'),'false')
  assert.ok(await panel.isHidden())
  assert.equal(await panel.locator('img[src]').count(),0)
  await p.setViewportSize({width:390,height:844})
  await toggle.click()
  await image.waitFor()
  assert.ok(await image.evaluate(img=>{
    const {width,top,bottom}=img.getBoundingClientRect()
    return top>=0&&bottom<=innerHeight+1&&Math.abs(width-img.parentElement.clientWidth)<=1
  }))
  await preview(p,'personal-screen-mobile',false)
  await tab(p,'accounts')
  assert.equal(await panel.count(),0)
  await p.setViewportSize(viewport)
  console.log('On-demand live screen, role isolation, native image refresh, display time and clearing on close or navigation passed.')
  return active.job
}
async function cloud(owner,p,viewer,id,logs,inviteURL){
  const path='/api/games/'+id
  const privateValues=['test-transfer-only','offline-input-only']
  assert.ok(inviteURL.startsWith(base+'/#invite='))
  await p.goto(inviteURL)
  await p.waitForSelector('form[data-form=activate]')
  const op=await setPassword(p)
  const runner=String((await call(p,'/api/session'))[1].user.id)
  const assigned=(await call(owner,'/api/games'))[1].games.find(g=>g.name==='Assigned tenant')
  await invite(owner,viewer,'reader',[[id,'read'],[assigned.id,'operate']])
  await openFarm(p,id)
  await openFarm(viewer,id)
  const [status,info]=await call(p,'/api/console')
  assert.equal(status,200)
  assert.deepEqual(info.games.map(g=>g.id),[id])
  assert.equal(info.updateRequired,false)
  assert.ok(!('billing' in info)&&!('provider' in info.detail)&&!('mcpEndpoint' in info))
  assert.equal((await call(p,'/api/mcp/token',{action:'issue'}))[0],403)
  assert.equal((await call(p,'/api/admin'))[0],403)
  assert.equal((await call(viewer,path+'/manual',{revision:1}))[0],403)
  assert.equal((await call(p,path+'/recoveries'))[0],403)
  const hidden=(await call(owner,'/api/games'))[1].games.find(g=>g.id!==id)
  assert.equal((await call(p,'/api/games/'+hidden.id))[0],404)
  await clean(p)
  await tab(owner,'tenants')
  assert.equal(await owner.locator('[name=fundVmos],[data-act=pool-enrol]').count(),0)
  await p.waitForSelector('[data-form=transfer]')
  assert.equal(await p.getAttribute('[data-form=transfer]','data-tid'),id)
  assert.equal(await viewer.locator('[data-form=transfer]').count(),0)
  await clean(p)
  await preview(p,'player-bind')
  const sent=[]
  p.on('request',r=>{
    if(r.method()!=='POST')return
    let body=r.postData()||''
    // Only direct save requests carry these two fields. Never keep them in the trace.
    if(r.url()===base+'/api/my-games'||r.url().endsWith('/pool')&&r.postDataJSON().action==='save'){
      const {code,password,...publicFields}=r.postDataJSON()
      body=JSON.stringify(publicFields)
    }
    sent.push([r.url(),body])
  })
  const fields=p.locator('[data-form=transfer] [data-private]')
  assert.equal(await fields.count(),2)
  for(const [i,v] of privateValues.entries())await fields.nth(i).fill(v)
  await simulateGameUpdate(p,true)
  assert.ok(await p.locator('[data-form=transfer] [type=submit]').isDisabled())
  await simulateGameUpdate(p,false)
  for(const [i,v] of privateValues.entries())assert.equal(await fields.nth(i).inputValue(),v)
  await submit(p)
  await p.waitForSelector('#live')
  await clean(p)
  await p.waitForSelector('[data-act=role-check]')
  await click(p,'live-screen')
  await p.locator('#live-screen img').waitFor()
  await click(p,'live-screen')
  await click(p,'role-check')
  await p.waitForSelector('.vm-tag')
  assert.equal(sent.filter(([url])=>url.endsWith('/transfer/submit')).length,1)
  const [launch]=sent.filter(([url])=>url.endsWith('/launch'))
  assert.doesNotMatch(launch[1],/vmos|rent|fund|createCloud/i)
  for(const v of privateValues){
    assert.ok(!JSON.stringify(sent).includes(v))
    assert.ok(!await p.evaluate(v=>JSON.stringify([localStorage,sessionStorage,document.body.innerHTML]).includes(v),v))
  }
  await clean(p)
  await p.fill('#dialog-form [name=character]','Different')
  await submit(p)
  await p.waitForSelector('dialog .errorbox:visible')
  await p.fill('#dialog-form [name=character]','Test hero')
  await submit(p)
  await closed(p)
  await p.waitForSelector('[data-act=run]')
  await viewer.waitForSelector('.farm-grid')
  assert.equal(await viewer.locator('[data-act=run],[data-act=sync],[data-act=preview]').count(),0)
  await clean(viewer)
  await clean(p)
  await cardSlots(p,'123 / 456')
  await cardSlots(viewer,'123 / 456')
  assert.ok(!logs.includes('/assets/hero-playing.webp'))
  await preview(p,'player-farm')
  await click(p,'pick-stage')
  assert.equal(await button(p,'pick-stage').getAttribute('aria-expanded'),'true')
  await p.locator('[data-act=stage][data-id=green]').click()
  await p.waitForSelector('.quest-banner.green')
  assert.equal(await button(p,'pick-stage').getAttribute('aria-expanded'),'false')
  for(const width of [320,390,768,1024,1360]){
    await p.setViewportSize({width,height:858})
    await layout(p)
  }
  await preview(p,'player-desktop')
  assert.equal(logs.filter(s=>s.includes('admin.js')).length,0)
  assert.ok(logs.includes('/api/events'))
  await p.locator('[data-act=stage][data-id=blue]').click()
  await p.locator('[data-act=count][data-n="3"]').click()
  await click(p,'prefs')
  await p.waitForFunction(()=>document.querySelector('[data-act=prefs]')?.disabled)
  const prefs=(await call(p,path))[1].prefs
  assert.deepEqual(prefs,{id:'blue',count:3,sp:'off'})
  console.log('Invite, role isolation, member authorization, single encrypted delivery, role check and preferences passed.')
  await click(p,'preview')
  await p.waitForSelector('.recent [data-act=log]')
  await p.waitForFunction(()=>!document.querySelector('[data-act=preview]')?.getAttribute('aria-busy'))
  await p.waitForFunction(()=>[...document.querySelectorAll('.recent button')].some(b=>b.textContent.includes('試跑')))
  await click(p,'run')
  await p.waitForFunction(()=>document.querySelector('#done')?.textContent==='1')
  await clean(p)
  await viewer.waitForSelector('#live')
  assert.equal(await viewer.locator('[data-act=live-screen],#live-screen').count(),0)
  const {active}=(await call(viewer,path))[1]
  assert.equal((await call(viewer,path+'/live-screen',{job:active.job}))[0],403)
  const face=await p.locator('.live-poster .mascot').evaluate(async img=>{await img.decode();return img.currentSrc})
  assert.match(face,/\/assets\/hero-playing\.webp\?v=[0-9a-f]{16}$/)
  await preview(p,'player-run')
  const index=logs.length
  await tab(p,'history')
  await gameNav(p,'history')
  await tab(p,'deck')
  await gameNav(p,'deck')
  await click(p,'sources')
  assert.match(await read(p,'dialog'),/Test hero/)
  await click(p,'dismiss')
  await tab(p,'farm')
  await gameNav(p,'farm')
  await tab(p,'accounts')
  await openFarm(p,id)
  await p.waitForTimeout(2300)
  assert.deepEqual(logs.slice(index).filter(x=>x.startsWith('/api/')),[])
  await click(p,'finish')
  await p.waitForSelector('.farm-grid')
  await tab(p,'history')
  const jobId=await button(p,'log').getAttribute('data-job')
  await click(p,'log')
  await copyLogId(p,jobId)
  await layout(p)
  await clean(p)
  await click(p,'dismiss')
  const history=(await call(p,path))[1].history
  assert.equal(history[0].result,'stopped')
  assert.ok(history.every(j=>!('balanceChangeCents' in j)))
  assert.doesNotMatch(JSON.stringify(history),infra)
  assert.equal(logs.filter(x=>x.endsWith('/progress')).length,0)
  await click(p,'account')
  assert.equal(await p.locator('[data-act=mcp]').count(),0)
  await click(p,'logout')
  await p.waitForSelector('form[data-form=login]')
  await p.fill('[name=username]','runner')
  await p.fill('[name=password]',op)
  await submit(p)
  await accountList(p)
  await tab(owner,'tenants')
  await noMasterAccess(p)
  await noMasterAccess(viewer)
  await masterBackup(owner)
  await screenIncidents(owner,p,viewer,id)
  const personalValues=['test-transfer-personal','offline-personal-input']
  const start=sent.length
  await p.evaluate(()=>{
    for(const method of ['importKey','deriveBits','encrypt']){
      crypto.subtle[method]=()=>{throw new Error('Personal saves cannot require browser key exchange')}
    }
  })
  const personalId=await createPersonal(p,'Alt 1',personalValues)
  await tab(p,'accounts')
  await p.reload()
  await openFarm(p,personalId)
  await p.waitForSelector('.farm-grid')
  assert.equal(await p.locator('[data-form=transfer]').count(),0)
  assert.deepEqual(sent.slice(start).map(([url])=>url),[base+'/api/my-games'])
  assert.ok(!logs.some(url=>url.startsWith('/api/games/'+personalId+'/transfer')))
  await privateState(p,personalValues)
  assert.equal(await viewer.locator('[data-form=transfer]').count(),0)
  const owned=(await call(p,'/api/console'))[1].games.find(g=>g.id===personalId)
  assert.ok(owned.personal)
  assert.ok(owned.saved&&!owned.linked&&owned.poolOwner)
  assert.equal(owned.name,'Alt 1')
  assert.equal(owned.character,owned.name)
  assert.equal((await call(viewer,'/api/games/'+owned.id))[0],404)
  await duplicateTransfer(p,owned,personalValues,sent)
  await cardSlots(p,'–')
  assert.equal((await call(owner,'/api/admin/pool'))[1].slots.length,0)
  await click(p,'sync')
  await p.waitForSelector('#live')
  await p.waitForSelector('.farm-grid')
  assert.ok((await call(p,'/api/games/'+owned.id))[1].linked)
  assert.equal(await p.locator('[data-act=live-screen],#live-screen').count(),0)
  await cardSlots(p,'123 / 456')
  await preview(p,'personal-farm')
  await simulateGameUpdate(p,true)
  for(const act of ['run','sync'])assert.ok(await button(p,act).isDisabled())
  for(const act of ['preview','edit-account'])assert.ok(await button(p,act).isEnabled())
  await click(p,'edit-account')
  await click(p,'change-credentials')
  assert.ok(await p.locator('dialog [data-form=transfer] [type=submit]').isEnabled())
  await click(p,'dismiss')
  await p.locator('[data-act=category][data-value=event]').click()
  assert.ok(await button(p,'events').isDisabled())
  await clean(p)
  await p.locator('#stages [data-act=category][data-value=normal]').click()
  assert.ok(await button(p,'run').isDisabled())
  await tab(p,'accounts')
  assert.match(await read(p,'.tenant-grid'),/等候更新/)
  await simulateGameUpdate(p,false)
  assert.doesNotMatch(await read(p,'.tenant-grid'),/等候更新/)
  await openFarm(p,owned.id)
  for(const act of ['run','sync'])assert.ok(await button(p,act).isEnabled())
  console.log('Game update notice preserves transfer inputs, blocks launches and clears on a new snapshot.')
  await scanFeedback(p,owned.id)
  await clean(p)
  assert.equal(await p.inputValue('#strategy'),'off')
  await p.fill('#deckGroup','3')
  await p.fill('#spGroup','7')
  const saveGroups=p.waitForResponse(r=>r.url().endsWith('/settings')&&r.request().method()==='POST')
  await click(p,'prefs')
  const groups=(await (await saveGroups).json()).prefs
  assert.equal(groups.deckGroup,3)
  assert.equal(groups.spGroup,7)
  await p.locator('[data-act=count][data-n="3"]').click()
  await clean(p)
  await p.locator('[data-act=stage][data-id=green]').click()
  await clean(p)
  await p.locator('[data-act=count][data-n="1"]').click()
  await p.locator('[data-act=stage][data-id=grass]').click()
  await clean(p)
  // Preview recovery confirmations for a paused account without submitting a task.
  await p.evaluate(()=>{Object.assign(current(),{paused:true,recoverable:true});render()})
  for(const action of ['recover-sync','recover-grass']){
    await click(p,action)
    assert.match(await read(p,'dialog'),/接續綁定/)
    await clean(p)
    await click(p,'dismiss')
  }
  await p.evaluate(id=>enter(id,'farm'),owned.id)
  console.log('Player scan, farming and recovery confirmations stay free of technical diagnostics.')
  await click(p,'pool-pause')
  await p.waitForSelector('[data-act=pool-resume]')
  await click(p,'pool-resume')
  await p.waitForSelector('[data-act=pool-pause]')
  await layout(p)
  await clean(p)
  assert.ok(!logs.some(url=>url.startsWith('/api/games/'+owned.id+'/transfer')))
  for(const v of personalValues)assert.ok(!JSON.stringify(sent).includes(v))
  await tab(p,'accounts')
  await preview(p,'personal-accounts')
  await click(p,'edit-account')
  await click(p,'rename-account')
  await p.fill('#dialog-form [name=alias]','Alt 2')
  assert.equal(await p.locator('#dialog-form [name=character]').count(),0)
  await submit(p)
  await p.getByText('Alt 2',{exact:true}).first().waitFor()
  const renamed=(await call(p,'/api/games/'+owned.id))[1]
  assert.ok(renamed.saved&&renamed.linked)
  assert.equal(renamed.name,'Alt 2')
  assert.equal(renamed.character,renamed.name)
  await click(p,'edit-account')
  await click(p,'change-credentials')
  await p.waitForSelector('dialog [aria-label=引繼碼]')
  assert.equal(await p.locator('dialog [name=character]').count(),0)
  await click(p,'dismiss')
  await openFarm(p,id)
  assert.equal(await read(p,'.identity b'),'Test hero')
  assert.equal(await p.inputValue('#runs'),'3')
  await p.locator('.page.farm [data-act=tab][data-tab=accounts]').click()
  await openFarm(p,owned.id)
  assert.equal(await read(p,'.identity b'),'Alt 2')
  assert.equal(await p.inputValue('#runs'),'1')
  assert.equal(await p.inputValue('#deckGroup'),'3')
  assert.equal(await p.inputValue('#spGroup'),'7')
  await click(p,'run')
  await p.waitForSelector('#live')
  const runs=sent.filter(([url,data])=>url.endsWith('/launch')&&JSON.parse(data).action==='run')
  assert.equal(JSON.parse(runs[1][1]).deckGroup,3)
  assert.equal(JSON.parse(runs[1][1]).spGroup,7)
  assert.deepEqual(runs.map(([url])=>url),[base+path+'/launch',base+'/api/games/'+owned.id+'/launch'])
  const watched=await liveScreen(p,owner,viewer,owned.id,logs)
  await openFarm(p,id)
  await p.waitForSelector('.farm-grid')
  assert.equal(await p.locator('#live').count(),0)
  assert.equal(await read(p,'.identity b'),'Test hero')
  await tab(p,'accounts')
  await openFarm(p,owned.id)
  await p.waitForSelector('#live')
  assert.equal(await button(p,'live-screen').getAttribute('aria-expanded'),'false')
  assert.equal(await read(p,'.identity b'),'Alt 2')
  console.log('Cloud login shows accounts, each card opens its own preferences and launches only that game.')
  await click(p,'edit-account')
  await click(p,'stop-edit')
  const edit=p.locator('dialog [data-form=transfer]')
  await edit.locator('[aria-label=引繼碼]').fill(personalValues[0])
  await edit.locator('[aria-label=引繼密碼]').fill('offline-input-changed')
  await edit.locator('.tick input').check()
  const url='/api/games/'+owned.id
  const {revision}=(await call(p,url))[1]
  assert.equal((await call(p,url+'/live-screen',{job:watched}))[0],403)
  const editStart=sent.length
  const result=await directSave(p,edit,url+'/pool',{action:'save',revision,code:personalValues[0],password:'offline-input-changed'})
  assert.deepEqual(result,{id:owned.id,saved:true})
  await closed(p)
  await tab(p,'accounts')
  await p.reload()
  await openFarm(p,owned.id)
  await p.waitForSelector('.farm-grid')
  assert.equal(await p.locator('[data-form=transfer]').count(),0)
  assert.deepEqual(sent.slice(editStart).map(([url])=>url),[base+url+'/pool'])
  assert.ok(!logs.some(entry=>entry.startsWith(url+'/transfer')||entry===url+'/progress'))
  await privateState(p,[...personalValues,'offline-input-changed'])
  assert.ok(!JSON.stringify(sent).includes('offline-input-changed'))
  const updated=(await call(p,'/api/games/'+owned.id))[1]
  for(const v of [...personalValues,'offline-input-changed'])assert.ok(!JSON.stringify(updated).includes(v))
  assert.ok(updated.saved&&!updated.linked&&updated.name==='Alt 2')
  assert.equal(updated.character,updated.name)
  await removeRunning(p,owner,updated,id,sent)
  console.log('Direct save and edit persisted across navigation and reload. Automatic rental, pause, resume and removal passed.')
  await tab(owner,'users')
  await owner.click('[data-act=edit-user][data-id="'+runner+'"]')
  await owner.selectOption('[name="grant-'+id+'"]','')
  await submit(owner)
  await closed(owner)
  await p.waitForSelector('.blank')
  assert.doesNotMatch(await read(p,'#app'),/Test hero/)
  assert.equal((await call(p,path))[0],404)
  await p.setViewportSize({width:390,height:844})
  await p.reload()
  await p.waitForSelector('.blank')
  const firstStart=sent.length
  const firstId=await createPersonal(p,'主號',['test-transfer-main','offline-input-main'],{reloadBeforeReply:true})
  assert.deepEqual(sent.slice(firstStart).map(([url])=>url),[base+'/api/my-games'])
  await preview(p,'first-account')
  const first=(await call(p,'/api/console'))[1].games
  assert.equal(first.length,1)
  assert.equal(first[0].id,firstId)
  assert.ok(first[0].personal&&first[0].poolOwner&&first[0].saved)
  assert.equal(first[0].name,'主號')
  assert.equal(first[0].character,first[0].name)
  console.log('One-step creation, rename and credential updates passed without a character input.')
  await tab(owner,'accounts')
  await accountList(owner,true)
  assert.equal(await owner.locator('[data-act=view-task][data-id="'+first[0].id+'"]').count(),0)
  const adminGames=[]
  for(const suffix of ['a','b']){
    const alias='Owner '+suffix.toUpperCase()
    const game=await createPersonal(owner,alias,['test-transfer-admin-'+suffix,'offline-input-admin-'+suffix])
    adminGames.push({game,alias})
    await tab(owner,'accounts')
  }
  assert.notEqual(adminGames[0].game,adminGames[1].game)
  for(const {game,alias} of adminGames){
    await openFarm(owner,game,true)
    assert.equal(await read(owner,'.identity b'),alias)
    assert.equal(await owner.locator('[data-form=transfer]').count(),0)
    await tab(owner,'accounts')
  }
  const [original,other]=adminGames
  await openFarm(owner,other.game,true)
  await click(owner,'edit-account')
  await click(owner,'change-credentials')
  const form=owner.locator('dialog [data-form=transfer]')
  const target='/api/games/'+other.game
  const before=(await call(owner,target))[1]
  const code='test-transfer-admin-a',password='offline-duplicate-password'
  await form.locator('[aria-label=引繼碼]').fill(code)
  await form.locator('[aria-label=引繼密碼]').fill(password)
  await form.locator('.tick input').check()
  const duplicate=await directSave(owner,form,target+'/pool',{action:'save',revision:before.revision,code,password})
  assert.deepEqual(duplicate,{duplicateAccount:original.game})
  await form.locator('[data-credential-warning] [data-act=edit-account][data-id="'+original.game+'"]').waitFor()
  await privateState(owner,[code,password])
  assert.equal((await call(owner,target))[1].revision,before.revision)
  await click(owner,'dismiss')
  await tab(owner,'accounts')
  console.log('Administrator account cards keep personal onboarding separate from management.')
  await removeLegacy(owner,viewer,assigned)
  await tab(owner,'audit')
  assert.match(await read(owner,'.auditlist'),/runner/)
  console.log('Single-click play, progress push, tab changes without refetch, stop, history, logout and live revocation passed.')
}
async function removeLegacy(owner,member,target){
  const url='/api/games/'+target.id,body={action:'remove',revision:target.revision}
  const remove='[data-act=remove-tenant][data-id="'+target.id+'"]'
  const personal='[data-act=remove-account][data-id="'+target.id+'"]'
  const open='[data-act=view-task][data-id="'+target.id+'"]'
  await tab(member,'accounts')
  await member.locator(open).waitFor()
  assert.ok((await call(member,url))[1].canOperate)
  assert.equal(await member.locator(remove+','+personal).count(),0)
  assert.equal((await call(member,url+'/pool',body))[0],403)
  await accountList(owner,true)
  assert.ok(target.canLink&&target.canRemoveTenant)
  assert.ok(await owner.locator(open).isVisible())
  assert.ok(await owner.locator(remove).isVisible())
  assert.equal(await owner.locator(personal).count(),0)
  await tab(owner,'tenants')
  const games=async()=>(await call(owner,'/api/games'))[1].games
  const before=await games()
  for(const g of before.filter(g=>g.personal)){
    assert.equal(await owner.locator('[data-act=remove-tenant][data-id="'+g.id+'"]').count(),0)
    assert.equal(await owner.locator('[data-act=remove-account][data-id="'+g.id+'"]').count(),g.poolOwner?1:0)
  }
  const button=owner.locator('.page.tenants '+remove)
  const dialog=owner.locator('dialog [data-form=remove-tenant][data-tid="'+target.id+'"]')
  const requests=[]
  const record=r=>{if(r.method()==='POST'&&r.url().endsWith('/pool'))requests.push([r.url(),r.postDataJSON()])}
  owner.on('request',record)
  await button.click()
  const text=await dialog.innerText()
  assert.ok(text.includes(target.name)&&text.includes(target.character))
  assert.match(text,/解除所有成員的存取權/)
  assert.match(text,/不會取消雲手機租約/)
  await dialog.locator('.modalfoot [data-act=dismiss]').click()
  await closed(owner)
  assert.deepEqual(requests,[])
  assert.deepEqual(await games(),before)
  await button.click()
  await dialog.locator('button[type=submit]').click()
  await closed(owner)
  owner.off('request',record)
  await owner.waitForSelector('.page.tenants .management')
  assert.deepEqual(requests,[[base+url+'/pool',body]])
  assert.equal(await button.count(),0)
  assert.deepEqual(await games(),before.filter(g=>g.id!==target.id))
  assert.equal((await call(owner,url))[0],404)
  assert.equal((await call(member,url))[0],404)
  await member.locator(open).waitFor({state:'detached'})
  console.log('Only the administrator could remove the assigned legacy tenant. Other accounts were unchanged.')
}
async function removeRunning(p,owner,target,otherId,sent){
  const url='/api/games/'+target.id,other='/api/games/'+otherId
  const before=(await call(p,other))[1]
  assert.ok(before.linked&&!before.active)
  // Rebind with the edited password, then wait for a running battle, not just a queued job.
  await click(p,'sync')
  await p.waitForSelector('#live')
  await p.waitForSelector('.farm-grid')
  await click(p,'run')
  await p.waitForFunction(()=>document.querySelector('#done')?.textContent==='1')
  const running=(await call(p,url))[1].active
  assert.equal(running.action,'run')
  assert.equal(running.phase,'battle')
  const dialog=p.locator('dialog [data-form=remove-account]')
  const start=sent.length
  await click(p,'edit-account')
  await p.locator('dialog [data-act=remove-account]').click()
  assert.equal(await dialog.getAttribute('data-tid'),target.id)
  assert.ok((await dialog.innerText()).includes(target.name))
  assert.match(await dialog.innerText(),/停止/)
  await dialog.locator('.modalfoot [data-act=dismiss]').click()
  await closed(p)
  assert.equal(sent.length,start)
  const retained=(await call(p,url))[1]
  assert.equal(retained.active.job,running.job)
  assert.ok(retained.saved&&retained.linked&&!retained.removing&&!retained.active.stopping)
  await tab(p,'accounts')
  const card=p.locator('.tenantcard').filter({has:p.locator('[data-act=view-task][data-id="'+target.id+'"]')})
  await card.locator('[data-act=remove-account]').click()
  assert.equal(await dialog.getAttribute('data-tid'),target.id)
  await dialog.locator('button[type=submit]').click()
  await closed(p)
  assert.deepEqual(sent.slice(start).map(([url,body])=>[url,JSON.parse(body).action]),[[base+url+'/pool','remove']])
  await accountList(p)
  await p.waitForSelector('.tenantcard[data-removing]')
  assert.match(await card.innerText(),/移除中/)
  assert.equal(await card.locator('button:enabled').count(),0)
  assert.equal((await call(owner,'/api/admin/pool'))[1].busy,1)
  fs.writeFileSync(path.join(process.env.DRAPO_WEB_STATE,'removal-observed'),running.job)
  await card.waitFor({state:'detached'})
  assert.equal((await call(p,url))[0],404)
  const released=(await call(owner,'/api/admin/pool'))[1]
  assert.equal(released.busy,0)
  assert.equal(released.idle,1)
  const unchanged=(await call(p,other))[1]
  assert.equal(unchanged.revision,before.revision)
  assert.ok(unchanged.linked&&!unchanged.active)
  assert.deepEqual(unchanged.prefs,before.prefs)
  assert.deepEqual(unchanged.history,before.history)
  console.log('Cancel kept the same run. Confirm waited for safe release and removed only the selected account.')
}
async function local(owner,id){
  await owner.click('[data-act=view-game][data-id="'+id+'"]')
  await owner.waitForSelector('.page.overview')
  assert.ok(await owner.locator('.navitem[data-tab=overview]').isVisible())
  await tab(owner,'farm')
  await click(owner,'manual')
  await owner.fill('[name=num-stones]','17')
  await owner.fill('[name=deck-0]','A <ace> & B')
  await submit(owner)
  await closed(owner)
  await tab(owner,'deck')
  assert.match(await read(owner,'.page'),/A <ace> & B/)
  assert.equal(await owner.locator('ace').count(),0)
  await tab(owner,'tenants')
  await click(owner,'cost')
  assert.match(await read(owner,'#cost-result'),/86.40/)
  await click(owner,'dismiss')
  await owner.click('[data-act=link-phone][data-id="'+id+'"]')
  await owner.click('[data-act=provider][data-provider=adb]')
  await owner.selectOption('select[name=device]',{index:1})
  await owner.selectOption('select[name=owner]',{index:1})
  await submit(owner)
  await closed(owner)
  assert.ok((await call(owner,'/api/games/'+id))[1].reserved)
  await tab(owner,'tenants')
  await owner.click('[data-act=release][data-id="'+id+'"]')
  await submit(owner)
  await closed(owner)
  assert.equal((await call(owner,'/api/games/'+id))[1].reserved,false)
  console.log('Local manual inventory, escaping, cost calculator and reversible ADB reservation passed.')
}
async function main(){
  const browser=await chromium.launch({headless:true,executablePath:process.env.CHROME_BIN||undefined})
  const errors=[],logs=[]
  async function screen(width,trace=false,deviceScaleFactor=1){
    const p=await browser.newPage({viewport:{width,height:844},deviceScaleFactor})
    p.setDefaultTimeout(10000)
    p.on('pageerror',err=>errors.push(err.message))
    await p.route('**/*',async route=>{
      const req=route.request(),url=new URL(req.url())
      if(url.origin!==base||mode==='local'&&url.pathname.endsWith('/launch')){
        errors.push('Unexpected external or local launch request')
        return route.abort()
      }
      if(trace)logs.push(url.pathname)
      return route.continue()
    })
    return p
  }
  try{
    const owner=await screen(1320)
    const [first,inviteURL]=fs.readFileSync(0,'utf8').trim().split('\n')
    assert.ok(first.startsWith(base+'/#setup='))
    await owner.goto(first)
    await click(owner,'password')
    const adminPwd=await setPassword(owner)
    if(mode==='cloud')await slowStart(await screen(390,false,3),adminPwd,'/assets/hero.webp')
    else await slowStart(await screen(1360,false,2),adminPwd,'/assets/hero-hd.webp')
    await mcp(owner)
    await tab(owner,'tenants')
    if(mode==='local'){
      await noMasterAccess(owner)
      await noIncidentAccess(owner,incidentPath+'/image?id=1')
      assert.equal(await owner.locator('[data-tab=diagnostics]').count(),1)
      await click(owner,'new-game')
      await owner.fill('#dialog-form [name=name]','Test account')
      await owner.fill('#dialog-form [name=character]','Test hero')
      await submit(owner)
      await closed(owner)
    }
    await owner.locator('.tenantcard').filter({hasText:'Test hero'}).waitFor()
    const {id}=(await call(owner,'/api/games'))[1].games.find(g=>g.character==='Test hero')
    if(mode==='cloud')await cloud(owner,await screen(390,true),await screen(768),id,logs,inviteURL)
    else await local(owner,id)
    assert.deepEqual(errors,[])
  }finally{await browser.close()}
}
main().catch(e=>{console.error(e.stack);process.exitCode=1})
