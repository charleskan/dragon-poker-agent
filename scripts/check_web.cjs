/* Exercise the real web UI and API with independent browser sessions. */
'use strict'
const {chromium}=require('playwright')
const assert=require('node:assert/strict')
const {execFileSync}=require('node:child_process')
const {randomBytes}=require('node:crypto')
const path=require('node:path')
const base=process.env.DRAPO_ORIGIN
assert.equal(process.env.DRAPO_TESTING,'1')
assert.match(base,/^http:\/\/127\.0\.0\.1:\d{4,5}$/)
assert.ok(path.basename(process.env.DRAPO_WEB_STATE).startsWith('drapo-check-'))
const bootstrap=()=>execFileSync(process.env.DRAPO_PYTHON,['-c',
  'from portal.launch import django;django.setup();from portal.initialize import local_start;print(local_start())'],{encoding:'utf8'}).trim()
const password=()=>randomBytes(24).toString('base64url')
async function preview(page,name){
  if(process.env.DRAPO_PREVIEW!=='1')return
  const fs=require('node:fs')
  const dir='private/web-previews'
  fs.mkdirSync(dir,{mode:0o700,recursive:true})
  // Test balances and account setup toasts are unrelated to the page preview.
  await page.evaluate(()=>{
    const toast=document.querySelector('#toast')
    if(toast)toast.className=''
    const balance=document.querySelector('.credit')
    if(balance)balance.remove()
  })
  await page.screenshot({path:dir+'/'+name+'.png',fullPage:!name.startsWith('clousd-'),animations:'disabled'})
}
const click=(page,op)=>page.locator('[data-act="'+op+'"]:visible').first().click()
const tab=async(p,k)=>{
  if(await p.isVisible('#drawer'))await p.click('#drawer')
  await p.click('.navitem[data-tab="'+k+'"]')
  await p.waitForSelector('.page.'+k)
}
const submit=p=>p.locator('form:visible button[type=submit]').click()
const read=(p,selector)=>p.locator(selector).first().textContent()
const close=p=>p.waitForSelector('dialog',{state:'hidden'})
const idle=async p=>{
  await p.waitForFunction(()=>!document.querySelector('button[aria-busy=true]'))
}
async function call(p,url,data){
  return p.evaluate(async({url,data})=>{
    const csrf=(await (await fetch('/api/session')).json()).csrf
    const r=await fetch(url,data?{method:'POST',headers:{'X-CSRFToken':csrf,'Content-Type':'application/json'},body:JSON.stringify(data)}:{})
    return [r.status,await r.json()]
  },{url,data})
}
async function main(){
  const errors=[]
  const browser=await chromium.launch({headless:true})
  async function screen(mobile=false){
    const page=await browser.newPage({viewport:mobile?{width:390,height:844}:{width:1300,height:880}})
    page.setDefaultTimeout(9000)
    page.on('pageerror',e=>errors.push(e.message))
    return page
  }
  try{
    const owner=await screen(), operator=await screen(true), observer=await screen()
    const adminPwd=password(), opPwd=password(), roPwd=password()
    const first=bootstrap()
    assert.ok(first.includes('#setup='))
    await owner.goto(first)
    await owner.waitForSelector('.hero')
    assert.equal(owner.url(),base+'/')
    assert.equal(await read(owner,'h1'),'Sora')
    assert.ok((await read(owner,'.metric.stp strong')).includes('66'))
    assert.ok(await owner.isVisible('.credit'))
    await click(owner,'sources')
    assert.match(await read(owner,'dialog'),/實機紀錄/)
    assert.match(await read(owner,'dialog'),/有償龍石/)
    await click(owner,'dismiss')
    const original=(await call(owner,'/api/games'))[1].games[0].id
    await click(owner,'password')
    await owner.fill('input[name=password]',adminPwd)
    await owner.fill('input[name=again]',adminPwd)
    await submit(owner);await close(owner)
    assert.equal(bootstrap(),base+'/')
    await preview(owner,'overview-new')
    const routing=(await call(owner,'/api/games/'+original))[1].router
    assert.equal(routing.engine,'local')
    assert.equal(routing.defaultCodex,routing.codex)
    await click(owner,'sync')
    assert.ok((await read(owner,'dialog')).includes('Sora'))
    assert.equal(await owner.isChecked('input[name=knownResources]'),false)
    assert.equal(await owner.isChecked('input[name=restartOnError]'),false)
    const codex='input[name=codexRecovery]'
    assert.equal(await owner.locator(codex).count(),Number(routing.codex))
    if(routing.codex){
      assert.equal(await owner.isChecked(codex),true)
      assert.equal(await owner.inputValue('select[name=agentMode]'),'act')
      assert.equal(await owner.inputValue('select[name=agentLimit]'),'1')
      await owner.selectOption('select[name=agentMode]','read')
      await owner.selectOption('select[name=agentLimit]','2')
      await owner.uncheck(codex)
      assert.ok(!(await owner.isVisible('#agent-options')))
      assert.match(await read(owner,'dialog'),/OpenAI/)
    }
    await click(owner,'dismiss')
    await click(owner,'run')
    assert.ok((await read(owner,'dialog')).includes('9 STP'))
    if(routing.codex)assert.equal(await owner.isChecked(codex),true)
    await click(owner,'dismiss')
    await tab(owner,'farm')
    await click(owner,'advanced')
    assert.match(await read(owner,'dialog'),/OpenCV \+ Poker Engine/)
    assert.doesNotMatch(await read(owner,'dialog'),/System One/)
    if(routing.codex)assert.match(await read(owner,'dialog'),/codex-proxy/)
    await click(owner,'dismiss')
    assert.equal(await owner.locator('.routes svg.scene,.quick-art').count(),0)
    assert.equal(await owner.locator('.mission').count(),3)
    assert.ok(await owner.isVisible('.difficulty'))
    assert.match(await read(owner,'.event-list'),/銀河竹取物語/)
    assert.match(await read(owner,'.gates'),/4 個難度/)
    await click(owner,'events')
    assert.match(await read(owner,'dialog'),/只讀首頁和活動/)
    assert.equal(await owner.locator('input[name=knownResources]').count(),0)
    if(routing.codex)assert.equal(await owner.isChecked(codex),true)
    await click(owner,'dismiss')
    await preview(owner,'events-new')
    await owner.setViewportSize({width:390,height:844})
    await preview(owner,'events-mobile')
    await owner.setViewportSize({width:1300,height:880})
    assert.match(await read(owner,'.extras'),/W 合體/)
    assert.equal(await owner.locator('[data-mode="wcombo"]').isDisabled(),true)
    await owner.click('[data-act=category][data-value=normal]')
    assert.equal(await owner.locator('.stage').count(),4)
    assert.equal(await owner.locator('.routes .scene').count(),0)
    await owner.click('[data-act=category][data-value=event]')
    assert.match(await read(owner,'.picked b'),/初級/)
    await owner.locator('.difficulty').filter({hasText:'上級'}).click()
    assert.match(await read(owner,'.total b'),/60 STP/)
    const easy=owner.locator('.difficulty').filter({hasText:'初級'})
    const easyId=await easy.getAttribute('data-id')
    assert.match(easyId,/^scan-/)
    await easy.click()
    await owner.click('[data-act=sp][data-mode=both]')
    await click(owner,'more');await click(owner,'prefs')
    await idle(owner)
    const game=await call(owner,'/api/games/'+original)
    assert.deepEqual(game[1].prefs,{id:easyId,count:2,sp:'both'})
    await tab(owner,'tenants')
    await owner.click('[data-act=link-phone][data-id="'+original+'"]')
    assert.match(await read(owner,'dialog'),/安排換機/)
    assert.equal(await owner.locator('[data-provider=clousd]').count(),0)
    await click(owner,'dismiss')
    await click(owner,'cost')
    assert.match(await read(owner,'#cost-result'),/86.40/)
    assert.match(await read(owner,'#cost-result'),/61.95/)
    await preview(owner,'cost-new')
    await owner.fill('input[name=hours]','6')
    assert.match(await read(owner,'#cost-result'),/111.61/)
    assert.match(await read(owner,'#cost-result'),/96.00/)
    await click(owner,'dismiss')
    await click(owner,'new-game')
    await owner.fill('input[name=name]','PvE 02')
    await owner.fill('input[name=character]','Luna')
    await owner.fill('input[name=limit]','4')
    await submit(owner);await close(owner)
    const saved=(await call(owner,'/api/games'))[1].games.find(g=>g.character==='Luna')
    assert.equal(saved.linked,false)
    assert.equal(saved.stones,null)
    const id=saved.id
    assert.equal((await call(owner,'/api/games/'+id))[1].router.defaultCodex,false)
    await owner.click('[data-act=view-game][data-id="'+id+'"]')
    await owner.waitForSelector('h1:text("Luna")')
    await click(owner,'manual')
    for(const [field,val] of Object.entries({'num-level':'22','num-stp':'97','num-capacity':'92','num-stones':'17','deck-0':'A <ace> & B','sp-0':'手札シャッフル3'}))
      await owner.fill('input[name="'+field+'"]',val)
    await owner.selectOption('select[name=deck-index]','4')
    await submit(owner);await close(owner)
    assert.match(await read(owner,'.metric.stones strong'),/^17/)
    await tab(owner,'deck')
    assert.match(await read(owner,'.aceinfo b'),/A <ace> & B/)
    assert.equal(await owner.locator('.aceinfo ace').count(),0)
    assert.match(await read(owner,'.policy'),/只出牌/)
    await tab(owner,'tenants')
    const row=who=>'[data-act=view-deck][data-id="'+who+'"]'
    assert.match(await read(owner,row(id)),/主卡組 4 · 1 \/ 13 張/)
    assert.match(await read(owner,row(id)),/A <ace> & B/)
    assert.equal(await owner.locator('.tenant-loadout ace').count(),0)
    assert.match(await read(owner,row(original)),/スキル絶対発動/)
    assert.ok(!(await read(owner,row(id))).includes('スキル絶対発動'))
    await owner.click(row(original))
    await owner.waitForSelector('.page.deck')
    assert.match(await read(owner,'.skill-list'),/スキル絶対発動/)
    assert.match(await read(owner,'.group2 .caption.review'),/サハギン待覆核/)
    console.log('Owner setup, billing confirmation, event picker and independent game status passed')
    await tab(owner,'users')
    async function invite(name,permissions){
      await click(owner,'new-user')
      await owner.fill('input[name=username]',name)
      for(const [k,v] of Object.entries(permissions))await owner.selectOption('select[name="grant-'+k+'"]',v)
      await submit(owner)
      const link=await owner.inputValue('#invite-link')
      assert.ok(link.startsWith(base+'/#invite='))
      await click(owner,'dismiss')
      return link
    }
    const inviteOp=await invite('runner',{[id]:'operate'})
    const inviteReader=await invite('observer',{[id]:'read',[original]:'read'})
    async function join(p,link,pwd){
      await p.goto(link)
      await p.fill('input[name=password]',pwd)
      await p.fill('input[name=again]',pwd)
      await submit(p)
      await p.waitForSelector('.overview')
      assert.equal(p.url(),base+'/')
      assert.equal(await p.locator('[data-tab=users]').count(),0)
      assert.equal(await p.locator('.credit').count(),0)
    }
    await join(operator,inviteOp,opPwd)
    await join(observer,inviteReader,roPwd)
    assert.equal(await read(operator,'h1'),'Luna')
    assert.equal(await read(observer,'h1'),'Sora')
    const [status,info]=await call(operator,'/api/games')
    assert.equal(status,200)
    assert.deepEqual(info.games.map(t=>t.id),[id])
    assert.ok(!('billing' in info))
    assert.equal((await call(operator,'/api/games/'+original))[0],404)
    assert.equal((await call(operator,'/api/admin'))[0],403)
    assert.equal((await call(observer,'/api/games/'+original+'/manual',{revision:2}))[0],403)
    assert.equal((await call(operator,'/api/activate',{token:inviteOp.split('=')[1],password:opPwd}))[0],410)
    const sample=(await call(observer,'/api/games/'+original))[1]
    assert.ok(sample.history.length>=1&&sample.history.every(j=>!('balanceChangeCents' in j)))
    await tab(observer,'farm')
    assert.equal(await observer.locator('[data-act=run]').count(),0)
    assert.equal(await observer.locator('[data-act=preview]').count(),0)
    assert.equal(await observer.locator('[data-act=sync]').count(),0)
    await observer.click('[data-act=switch].tenant')
    await observer.click('[data-act=select-game][data-id="'+id+'"]')
    await close(observer)
    assert.match(await read(observer,'.picked small'),/Luna/)
    assert.match(await read(observer,'.picked b'),/初始草原/)
    console.log('Fresh invitations, replay denial, cross-tenant rejection and read-only views passed')
    await tab(operator,'farm')
    assert.equal(await operator.locator('.sp-option:disabled').count(),4)
    assert.equal(await operator.locator('[data-act=run]').isDisabled(),true)
    await operator.click('[data-act=stage][data-id=blue]')
    await operator.fill('#runs','3')
    await click(operator,'prefs')
    await idle(operator)
    await click(operator,'preview')
    await operator.waitForSelector('.livecard')
    await operator.waitForSelector('.livecard',{state:'hidden',timeout:16000})
    const luna=(await call(operator,'/api/games/'+id))[1]
    assert.deepEqual(luna.prefs,{id:'blue',count:3,sp:'off'})
    assert.equal(luna.history[0].action,'preview')
    assert.equal(luna.history[0].result,'success')
    assert.equal(luna.router.codex,false)
    assert.equal((await call(operator,'/api/games/'+id+'/recoveries'))[0],403)
    assert.equal(luna.history[0].route.source,'local')
    assert.equal(luna.history[0].routes.codex,undefined)
    assert.ok(luna.history[0].events.every(e=>!e.text.includes('Sora')))
    assert.deepEqual((await call(observer,'/api/games/'+original))[1].prefs,game[1].prefs)
    await tab(operator,'history')
    await click(operator,'log')
    assert.match(await read(operator,'dialog'),/沒有開機/)
    await click(operator,'dismiss')
    await owner.click('[aria-label="編輯 runner"]')
    await owner.selectOption('select[name="grant-'+id+'"]','')
    await submit(owner);await close(owner)
    assert.equal((await call(operator,'/api/games/'+id))[0],404)
    await operator.waitForSelector('.empty h2',{timeout:20000})
    assert.ok(!(await read(operator,'#app')).includes('Luna'))
    console.log('Real offline preview, tenant settings, history and live revocation passed')
    await click(observer,'account');await click(observer,'logout')
    await observer.waitForSelector('.loginform')
    await observer.fill('[name=username]','observer')
    await observer.fill('[name=password]',roPwd)
    await submit(observer)
    await observer.waitForSelector('.overview')
    await tab(owner,'audit')
    assert.ok((await read(owner,'.auditlist')).includes('runner'))
    // Exercise in-flight and incomplete states without a real device.
    const scenario=phase=>execFileSync(process.env.DRAPO_PYTHON,['-c',[
      'from portal.launch import django',
      'django.setup()',
      'from django.conf import settings',
      'assert settings.TESTING and settings.STATE.name.startswith("drapo-check-")',
      'from portal.models import Job, Tenant',
      'from portal.game import stamp',
      't=Tenant.objects.get(original=True)',
      'import sys',
      'if sys.argv[1]=="active":',
      '    from scripts.check_agent_input import example_turn',
      '    turn=Job.objects.create(tenant=t,action="run",active=False,result="success",detail=dict(id="grass",sp="off",started=stamp(),count=1,done=1,sent=1,verified=1,events=[]))',
      '    example_turn(t.folder/"recovery",turn.pk)',
      '    Job.objects.create(tenant=t, action="sync",result="running",detail=dict(phase="download",started=stamp(),events=[]))',
      'elif sys.argv[1]=="missing":',
      '    t.preferences=dict(id="scan-old",count=20,sp="both")',
      '    t.revision+=1',
      '    t.save()',
      'else:',
      '    j=Job.objects.get(tenant=t,active=True)',
      '    j.active=False',
      '    j.result="incomplete"',
      '    j.detail.update(phase="off",seconds=25,power="stopped",message="下載進度最後約 39%。")',
      '    from drapo.agent_trace import Trace',
      '    from scripts.check_agent_input import notice',
      '    from portal.recovery import menu_view, MODEL, TIER, EFFORT',
      '    v=menu_view(notice())',
      '    for good in [False,True]:',
      '        log=Trace(t.folder/"recovery",job=j.pk,operation="sync",reason="menu_stalled",route="home",window={},targets=v.targets,png=v.png,mode="control",context={"model":MODEL,"tier":TIER,"effort":EFFORT,"pattern":"sample"})',
      '        log.add("decision",scene="notice",choice="close")',
      '        if good:',
      '            from drapo.agent_trace import picture',
      '            log.add("validated",image=picture(v.png),sequence=122,box=v.targets["close"])',
      '            log.add("dispatch",action=v.command("close"),sequence=122,size=[1080,2400])',
      '            log.add("ack",sequence=123)',
      '            log.add("changed",sequence=124,known=True)',
      '            log.close("resumed",next="home")',
      '        else: log.close("expired")',
      '    j.detail.update(route=dict(handler="lobby",source="local"),routes=dict(codex=2,agentInputs=1))',
      '    j.save()'
    ].join('\n'),phase],{encoding:'utf8'})
    scenario('active')
    await tab(owner,'tenants')
    assert.match(await read(owner,'.tenantcard:has(.tenant-task)'),/下載資源/)
    await click(owner,'view-task')
    await owner.waitForSelector('.livecard')
    assert.match(await read(owner,'.livecard'),/同步遊戲 · 下載資源/)
    scenario('done')
    await owner.waitForSelector('.livecard',{state:'hidden'})
    await tab(owner,'overview')
    assert.match(await read(owner,'.snapshot'),/同步未完成/)
    await owner.click('.snapshot button')
    assert.match(await read(owner,'dialog'),/39%/)
    await click(owner,'dismiss')
    await tab(owner,'history')
    await click(owner,'recoveries')
    await owner.waitForSelector('.agent-case')
    assert.equal(await owner.locator('.agent-case').count(),3)
    assert.match(await read(owner,'dialog'),/已逾時/)
    assert.match(await read(owner,'dialog'),/已回到選單/)
    await owner.locator('.agent-case summary').first().click()
    assert.match(await read(owner,'.case-body'),/gpt-6.2-sol · ultrafast · low/)
    assert.match(await read(owner,'.case-body'),/點擊/)
    assert.equal(await owner.locator('.agent-case[open] .agent-images circle').count(),1)
    const zoom=owner.locator('.agent-case[open] [data-act="zoom-evidence"]').last()
    await zoom.click()
    assert.equal(await zoom.getAttribute('aria-pressed'),'true')
    await zoom.click()
    assert.equal(await zoom.getAttribute('aria-pressed'),'false')
    const download=owner.waitForEvent('download')
    await owner.click('[data-act="export-cases"][data-scope="verified"]')
    const savedLog=await download
    const records=require('node:fs').readFileSync(await savedLog.path(),'utf8').trim().split('\n').map(JSON.parse)
    assert.equal(records.length,2)
    assert.equal(records[0].action.op,'tap')
    assert.equal(records[0].verified,true)
    assert.match(records[0].events[0].image,/^data:image\/png;base64,/)
    const summary=execFileSync(process.env.DRAPO_PYTHON,
      ['-m','scripts.review_agent','--verified',await savedLog.path()],{encoding:'utf8'}).trim().split('\n').map(JSON.parse)
    assert.deepEqual(summary.flatMap(x=>x.verifiedCases).sort(),records.map(x=>x.id).sort())
    assert.deepEqual(summary.map(x=>x.choice).sort(),['close','play_4'])
    assert.equal((await call(owner,'/api/games/'+id+'/recoveries?job='+records[0].job))[0],404)
    await preview(owner,'agent-review')
    await owner.setViewportSize({width:375,height:812})
    assert.ok(await owner.evaluate(()=>document.querySelector('.modalbody').scrollWidth<=document.querySelector('.modalbody').clientWidth))
    await preview(owner,'agent-review-mobile')
    await owner.locator('.agent-case summary').first().click()
    await owner.locator('.agent-case summary').last().click()
    const hand=owner.locator('.agent-case[open]')
    assert.equal(await hand.locator('.agent-images.hand svg').count(),3)
    assert.equal(await hand.locator('.agent-images.hand rect').count(),1)
    assert.match(await hand.textContent(),/5 → 4/)
    assert.match(await hand.textContent(),/380 ms/)
    await hand.locator('.agent-images').scrollIntoViewIfNeeded()
    assert.ok(await owner.evaluate(()=>document.querySelector('.modalbody').scrollWidth<=document.querySelector('.modalbody').clientWidth))
    await preview(owner,'agent-turn-mobile')
    await owner.setViewportSize({width:1300,height:880})
    await click(owner,'dismiss')
    await tab(owner,'overview')
    console.log('Admin agent case review, mobile layout, tenant isolation and verified-only JSONL export passed')
    await click(owner,'sync')
    assert.match(await read(owner,'dialog'),/按量開機/)
    await click(owner,'dismiss')
    await tab(owner,'tenants')
    await owner.click('[data-act=link-phone][data-id="'+id+'"]')
    await owner.click('[data-act=provider][data-provider=adb]')
    await owner.selectOption('select[name=device]',{index:1})
    await owner.selectOption('select[name=owner]',{label:'admin'})
    await submit(owner);await close(owner)
    await owner.click('[data-act=view-game][data-id="'+id+'"]')
    await click(owner,'link')
    assert.equal(await owner.locator('input[name=codexRecovery]').count(),0)
    assert.match(await read(owner,'dialog'),/遊戲內輸入/)
    assert.equal(await owner.locator('dialog input[type=password]').count(),0)
    assert.equal(await owner.locator('dialog input[type=text]').count(),0)
    await click(owner,'dismiss')
    await tab(owner,'tenants')
    await click(owner,'release')
    await submit(owner);await close(owner)
    assert.equal((await call(owner,'/api/games/'+id))[1].reserved,false)
    // Provisioning uses the real local reservation API. Intercept the launch
    // in the browser so this test can never start a paid device.
    assert.equal((await call(operator,'/api/admin/google-play'))[0],403)
    assert.equal((await call(operator,'/api/admin/google-play/open',{open:true}))[0],403)
    assert.equal((await call(owner,'/api/admin/google-play/open',{open:true}))[0],403)
    const profiles='**/api/admin/google-play'
    const configRoute=profiles+'/open'
    let stored=false, opened=0
    await owner.route(profiles,route=>route.fulfill({status:200,json:{status:stored?'ready':'missing',canConfigure:true,window:false}}))
    await owner.route(configRoute,route=>{
      assert.deepEqual(route.request().postDataJSON(),{open:true})
      stored=true;opened++
      return route.fulfill({status:200,json:{opened:true}})
    })
    await click(owner,'play-settings')
    await owner.waitForSelector('.play-profile .badge')
    assert.match(await read(owner,'.play-profile'),/未設定/)
    assert.equal(await owner.locator('dialog input').count(),0)
    await click(owner,'open-play-settings')
    await owner.waitForSelector('.play-profile .badge:text("已設定")')
    assert.equal(opened,1)
    await preview(owner,'clousd-google-settings')
    await click(owner,'dismiss')
    await owner.unroute(configRoute)
    await owner.click('[data-act=link-phone][data-id="'+id+'"]')
    await owner.click('[data-provider=clousd]')
    await owner.waitForSelector('dialog .cloud-plan')
    assert.match(await read(owner,'dialog'),/共用餘額/)
    assert.match(await read(owner,'dialog'),/Android 14/)
    assert.equal(await owner.locator('select[name=owner] option:not([data-grant])').count(),1)
    assert.doesNotMatch(await read(owner,'select[name=owner]'),/observer/)
    assert.ok(await owner.isHidden('#grant-operator'))
    await preview(owner,'clousd-plan')
    await owner.setViewportSize({width:375,height:812})
    const modalFits=async()=>assert.ok(await owner.evaluate(()=>{
      const body=document.querySelector('dialog .modalbody')
      return body.scrollWidth<=body.clientWidth && document.querySelector('dialog').getBoundingClientRect().width<=innerWidth
    }))
    await modalFits()
    await preview(owner,'clousd-plan-mobile')
    await submit(owner)
    await owner.waitForSelector('dialog [name=direct]')
    const fresh=(await call(owner,'/api/games/'+id))[1]
    assert.ok(fresh.reserved&&fresh.canLink&&!fresh.active&&!fresh.linked)
    assert.equal(fresh.cloudSetup,'new')
    assert.equal((await call(observer,'/api/games/'+id))[1].setupLabel,undefined)
    assert.match(await read(owner,'dialog'),/確認建立並開機/)
    assert.match(await read(owner,'dialog'),/2\.50／GB/)
    assert.ok(await owner.evaluate(()=>{
      const body=document.querySelector('dialog .modalbody')
      const check=body.querySelector('input[name=direct]')
      const costs=[...body.children].find(element=>element.textContent.includes('2.50／GB'))
      const box=costs.getBoundingClientRect()
      return box.bottom<check.getBoundingClientRect().top&&box.bottom<=body.getBoundingClientRect().bottom
    }))
    assert.equal(await owner.locator('dialog [type=password],dialog [name=codexRecovery]').count(),0)
    await modalFits()
    await preview(owner,'clousd-confirm-mobile')
    const launchRoute='**/api/games/'+id+'/launch'
    const progressRoute='**/api/games/'+id+'/progress'
    const created=[]
    const pretend={action:'link',phase:'play',job:'test-link',result:'running',started:new Date().toISOString(),events:[],active:true,playStep:'verify'}
    await owner.route(launchRoute,route=>{
      created.push(route.request().postDataJSON())
      return route.fulfill({status:200,json:pretend})
    })
    await owner.route(progressRoute,route=>created.length?
      route.fulfill({status:200,json:{last:pretend.job,active:pretend}}):route.continue())
    await submit(owner)
    assert.equal(created.length,0)
    await owner.check('input[name=direct]')
    await submit(owner);await close(owner)
    await owner.waitForSelector('.handoff .clousd-console')
    assert.equal(created.length,1)
    assert.ok(created[0].createCloud&&created[0].confirmed&&created[0].action==='link')
    assert.equal(created[0].codexRecovery,false)
    assert.ok((await read(owner,'.handoff')).includes(fresh.setupLabel))
    assert.match(await read(owner,'.handoff'),/Google Play/)
    assert.equal(await owner.getAttribute('.clousd-console','href'),'https://clousd.com/app/devices.php')
    assert.equal(await owner.locator('.handoff input').count(),0)
    const reopen='**/api/games/'+id+'/resume-play'
    const reopened=[]
    await owner.route(reopen,route=>{
      reopened.push(route.request().postDataJSON())
      pretend.playStep='install'
      return route.fulfill({status:200,json:{queued:true}})
    })
    assert.equal(await owner.locator('[data-act=home-ready]').count(),0)
    await preview(owner,'clousd-google-verify-mobile')
    await click(owner,'resume-play')
    await idle(owner)
    assert.deepEqual(reopened,[{job:pretend.job}])
    assert.equal(created.length,1)
    await owner.unroute(reopen)
    await owner.waitForSelector('.play-setup b:text("下載及安裝")')
    assert.equal(await owner.locator('.clousd-console').count(),0)
    assert.ok(await owner.evaluate(()=>document.documentElement.scrollWidth<=innerWidth))
    await preview(owner,'clousd-install-mobile')
    await owner.setViewportSize({width:1300,height:880})
    await preview(owner,'clousd-install')
    pretend.playStep='opened';pretend.phase='handoff'
    await owner.waitForSelector('[data-act=home-ready]')
    assert.match(await read(owner,'.play-setup'),/已啟動/)
    await owner.unroute(launchRoute)
    await owner.unroute(progressRoute)
    await owner.reload()
    await tab(owner,'tenants')
    await click(owner,'release')
    await submit(owner);await close(owner)
    assert.equal((await call(owner,'/api/games/'+id))[1].reserved,false)
    await click(owner,'new-game')
    await owner.fill('input[name=name]','PvE 03')
    await owner.fill('input[name=character]','Haru')
    await owner.selectOption('select[name=setup]','clousd')
    await submit(owner)
    await owner.waitForSelector('dialog .cloud-plan')
    assert.match(await read(owner,'dialog'),/PvE 03/)
    const newTenant=(await call(owner,'/api/games'))[1].games.find(t=>t.character==='Haru')
    assert.ok(!newTenant.reserved&&!newTenant.busy&&!newTenant.linked)
    await owner.selectOption('select[name=owner]',{label:'runner'})
    assert.ok(await owner.isVisible('#grant-operator'))
    await submit(owner)
    assert.equal((await call(operator,'/api/games/'+newTenant.id))[0],404)
    await owner.check('input[name=grantOperator]')
    await submit(owner);await close(owner)
    const assigned=(await call(operator,'/api/games/'+newTenant.id))[1]
    assert.ok(assigned.canLink&&assigned.canOperate&&assigned.reserved&&!assigned.active)
    assert.equal(assigned.managedPlay,true)
    assert.equal(assigned.setupLabel,undefined)
    assert.equal((await call(operator,'/api/games'))[1].billing,undefined)
    assert.equal((await call(operator,'/api/games/'+id))[0],404)
    assert.equal((await call(owner,'/api/games/'+newTenant.id))[1].canLink,false)
    await operator.reload()
    await operator.waitForSelector('.onboarding [data-act=link]')
    await click(operator,'link')
    assert.match(await read(operator,'dialog'),/確認建立並開機/)
    assert.doesNotMatch(await read(operator,'dialog'),/Clousd 控制台|手機名稱/)
    const userRoute='**/api/games/'+newTenant.id
    const userJob={...pretend,phase:'play',playStep:'verify'}
    await operator.route(userRoute+'/launch',route=>route.fulfill({status:200,json:userJob}))
    await operator.route(userRoute+'/progress',route=>route.fulfill({status:200,json:{last:userJob.job,active:userJob}}))
    await operator.check('input[name=direct]')
    await submit(operator);await close(operator)
    await operator.waitForSelector('.play-setup b:text("等待管理員")')
    const privateControls='.clousd-console,[data-act=home-ready],[data-act=resume-play],[data-act=open-store],[data-act=play-settings]'
    assert.equal(await operator.locator(privateControls).count(),0)
    assert.equal(await operator.locator('.play-setup input').count(),0)
    await preview(operator,'clousd-user-wait-mobile')
    userJob.phase='handoff';userJob.playStep='opened'
    await operator.waitForSelector('.play-setup b:text("已啟動")')
    assert.equal(await operator.locator(privateControls).count(),0)
    await operator.unroute(userRoute+'/launch')
    await operator.unroute(userRoute+'/progress')
    await owner.unroute(profiles)
    console.log('Shared Clousd reservation, consent, intercepted first boot and Play handoff passed')
    await owner.click('[data-act=view-game][data-id="'+original+'"]')
    await owner.waitForSelector('.hero')
    console.log('Per-tenant job progress and snapshot age warning passed')
    for(const width of [320,375,390,430,768,966,1024,1280,1512]){
      await owner.setViewportSize({width,height:844})
      for(const k of ['overview','farm','deck','history','tenants','users','audit']){
        await tab(owner,k)
        assert.ok(await owner.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),k+' overflow '+width)
      }
    }
    scenario('missing')
    await tab(owner,'overview')
    assert.match(await read(owner,'.playcard'),/重新選關/)
    assert.equal(await owner.locator('[data-act=run]').count(),0)
    await tab(owner,'farm')
    assert.match(await read(owner,'.plan'),/輪數已重設/)
    assert.equal(await owner.locator('.difficulty[aria-pressed=true]').count(),0)
    await owner.locator('.difficulty').first().click()
    assert.equal(await owner.locator('#runs').inputValue(),'1')
    assert.equal(await owner.getAttribute('[data-mode=off]','aria-pressed'),'true')
    assert.deepEqual(errors,[])
    console.log('Logout, password login, audit and 63 page-width checks passed')
  }finally{await browser.close()}
}
main().catch(e=>{console.error(e.name+' '+e.message.replace(/#.*/g,'[hidden]').slice(0,300),e.stack.split('\n').filter(r=>r.includes('check_web.cjs:')).slice(0,3).join(' '));process.exitCode=1})
