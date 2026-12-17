/* Exercise the real web UI and API with independent browser sessions. */
'use strict'
const {chromium}=require('playwright')
const assert=require('node:assert/strict')
const {randomBytes}=require('node:crypto')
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
  if(['users','audit'].includes(name)&&!await p.locator('.management').count())await tab(p,'tenants')
  await p.locator('.navitem[data-tab="'+name+'"]:visible').first().click()
  await p.waitForSelector('.page.'+name)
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
async function preview(p,name){
  await layout(p)
  if(!process.env.NEON_QA)return
  const dir=process.env.NEON_QA
  assert.ok(path.basename(dir).startsWith('drapo-neon.'))
  await p.screenshot({path:path.join(dir,name+'.png'),fullPage:true,animations:'disabled'})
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
async function invite(owner,p,id,name,access){
  await tab(owner,'users')
  await click(owner,'new-user')
  await owner.fill('#dialog-form [name=username]',name)
  await owner.selectOption('[name="grant-'+id+'"]',access)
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
  await click(owner,'account')
  await click(owner,'mcp')
  assert.equal(await owner.inputValue('#mcp-address'),base+'/mcp')
  await click(owner,'issue-token')
  await owner.waitForSelector('#mcp-token')
  const token=await owner.inputValue('#mcp-token')
  assert.ok(token.length>80)
  const rpc=()=>owner.request.post(base+'/mcp',{headers:{'Authorization':'Bearer '+token,'Accept':'application/json, text/event-stream'},
    data:{jsonrpc:'2.0',id:1,method:'tools/list',params:{}}})
  const tools=(await (await rpc()).json()).result.tools
  assert.deepEqual(tools.map(t=>t.name).sort(),['get_progress','list_characters','list_stages'])
  await click(owner,'revoke-token')
  await owner.waitForFunction(()=>document.querySelector('#mcp-result')?.textContent.includes('撤銷'))
  assert.equal((await rpc()).status(),401)
  await click(owner,'dismiss')
  console.log('Administrator MCP tools, token issuance and revocation passed.')
}
const infra=/VMOS|Clousd|雲手機|餘額|費用|扣費|收費|租用|日租|供應商|遠端裝置|Google Play|US\$|Worker/i
async function clean(p){
  assert.doesNotMatch(await read(p,'body'),infra)
  assert.equal(await p.locator('input[type=checkbox]').count(),0)
  assert.equal(await p.locator('a[target=_blank]').count(),0)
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
  assert.deepEqual(requests,[true])
  await page.reload()
  await page.waitForSelector('[data-act=account]')
  assert.equal(await page.locator('form[data-form=login]').count(),0)
  await page.close()
  console.log('Early sign-in preserved input, waited for CSRF, and reused the session on reload.')
}
async function cloud(owner,p,viewer,id,logs){
  const path='/api/games/'+id
  const privateValues=['test-transfer-only','offline-input-only']
  const op=await invite(owner,p,id,'runner','operate')
  await invite(owner,viewer,id,'reader','read')
  const [status,info]=await call(p,'/api/console')
  assert.equal(status,200)
  assert.deepEqual(info.games.map(g=>g.id),[id])
  assert.ok(!('billing' in info)&&!('provider' in info.detail)&&!('mcpEndpoint' in info))
  assert.equal((await call(p,'/api/mcp/token',{action:'issue'}))[0],403)
  assert.equal((await call(p,'/api/admin'))[0],403)
  assert.equal((await call(viewer,path+'/manual',{revision:1}))[0],403)
  assert.equal((await call(p,path+'/recoveries'))[0],403)
  const hidden=(await call(owner,'/api/games'))[1].games.find(g=>g.id!==id)
  assert.equal((await call(p,'/api/games/'+hidden.id))[0],404)
  await clean(p)
  await tab(owner,'tenants')
  await owner.click('[data-act=link-phone][data-id="'+id+'"]')
  await owner.click('[data-act=provider][data-provider=vmos]')
  await owner.waitForSelector('[name=device][value=new]')
  const select=owner.locator('select[name=owner]')
  const runner=await select.getByText('runner',{exact:true}).getAttribute('value')
  assert.equal(await select.getByText('reader',{exact:true}).count(),0)
  assert.ok(await select.locator('option[value="'+runner+'"]').evaluate(o=>o.disabled))
  await owner.check('[name=device][value=new]')
  await select.selectOption(runner)
  assert.ok(!await owner.isChecked('[name=fundVmos]'))
  await owner.check('[name=fundVmos]')
  await preview(owner,'admin-setup')
  await submit(owner)
  await closed(owner)
  await p.waitForSelector('[data-form=transfer]')
  assert.equal(await viewer.locator('[data-form=transfer]').count(),0)
  await clean(p)
  await preview(p,'player-bind')
  const sent=[]
  p.on('request',r=>{if(r.method()==='POST')sent.push([r.url(),r.postData()||''])})
  const fields=p.locator('[data-form=transfer] [data-private]')
  assert.equal(await fields.count(),2)
  for(const [i,v] of privateValues.entries())await fields.nth(i).fill(v)
  await submit(p)
  await p.waitForSelector('#live')
  await clean(p)
  await p.waitForSelector('[data-act=role-check]')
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
  const face=await p.locator('.live-poster .mascot').evaluate(async img=>{await img.decode();return img.currentSrc})
  assert.match(face,/\/assets\/hero-playing\.webp\?v=[0-9a-f]{16}$/)
  await preview(p,'player-run')
  const index=logs.length
  for(const page of ['history','deck','overview','farm'])await tab(p,page)
  await p.waitForTimeout(2300)
  assert.deepEqual(logs.slice(index).filter(x=>x.startsWith('/api/')),[])
  await click(p,'finish')
  await p.waitForSelector('.farm-grid')
  await tab(p,'history')
  await click(p,'log')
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
  await p.waitForSelector('.farm-grid')
  await tab(owner,'users')
  await owner.click('[data-act=edit-user][data-id="'+runner+'"]')
  await owner.selectOption('[name="grant-'+id+'"]','')
  await submit(owner)
  await closed(owner)
  await p.waitForSelector('.blank')
  assert.doesNotMatch(await read(p,'#app'),/Test hero/)
  assert.equal((await call(p,path))[0],404)
  await tab(owner,'audit')
  assert.match(await read(owner,'.auditlist'),/runner/)
  console.log('Single-click play, progress push, tab changes without refetch, stop, history, logout and live revocation passed.')
}
async function local(owner,id){
  await owner.click('[data-act=view-game][data-id="'+id+'"]')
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
    const first=fs.readFileSync(0,'utf8').trim()
    assert.ok(first.startsWith(base+'/#setup='))
    await owner.goto(first)
    await click(owner,'password')
    const adminPwd=await setPassword(owner)
    if(mode==='cloud')await slowStart(await screen(390,false,3),adminPwd,'/assets/hero.webp')
    else await slowStart(await screen(1360,false,2),adminPwd,'/assets/hero-hd.webp')
    await mcp(owner)
    await tab(owner,'tenants')
    await click(owner,'new-game')
    await owner.fill('#dialog-form [name=name]','Test account')
    await owner.fill('#dialog-form [name=character]','Test hero')
    await submit(owner)
    await closed(owner)
    await owner.locator('.tenantcard').filter({hasText:'Test hero'}).waitFor()
    const {id}=(await call(owner,'/api/games'))[1].games.find(g=>g.character==='Test hero')
    if(mode==='cloud')await cloud(owner,await screen(390,true),await screen(768),id,logs)
    else await local(owner,id)
    assert.deepEqual(errors,[])
  }finally{await browser.close()}
}
main().catch(e=>{console.error(e.stack);process.exitCode=1})
