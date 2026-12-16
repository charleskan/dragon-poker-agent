'use strict'
const {chromium}=require('playwright')
const assert=require('node:assert/strict')
const fs=require('node:fs')

async function test(){
  const url=fs.readFileSync(0,'utf8')
  assert.match(url,/^http:\/\/127\.0\.0\.1:18738\/#setup=/)
  const browser=await chromium.launch({headless:true,args:['--no-proxy-server']})
  const page=await browser.newPage()
  page.setDefaultTimeout(9000)
  const base=new URL(url).origin
  const resume=process.argv.includes('--after-transfer')
  async function post(body) {
    return page.evaluate(async body=>{
      const {csrf}=await (await fetch('/api/session')).json()
      const res=await fetch('/api/trial/start',{method:'POST',headers:{'Content-Type':'application/json','X-CSRFToken':csrf},body})
      return res.status
    },body)
  }
  try {
    assert.equal((await page.request.get(base+'/api/trial')).status(),401)
    page.on('pageerror',e=>console.error(e.name,e.message.slice(0,90)))
    await page.goto(url)
    await page.waitForSelector(resume?'#resume':'#transfer')
    assert.equal(page.url(),base+'/')
    const offer=await (await page.request.get(base+'/api/trial')).json()
    assert.equal(offer.live,false)
    assert.equal(offer.afterTransfer,resume)
    if (resume) {
      assert.equal(offer.publicKey,undefined)
      assert.equal(await page.locator('input[type=password]').count(),0)
      const expected={token:offer.token,confirmed:true,action:'resume923'}
      for(const bad of [{confirmed:false},{action:'transfer'},{cipher:'x'},{token:'wrong'}]){
        assert.equal(await post(JSON.stringify({...expected,...bad})),400)
      }
      await page.check('#resume input[type=checkbox]')
      const submitted=page.waitForRequest(req=>req.url()===base+'/api/trial/start')
      await page.click('#resume button[type=submit]')
      const payload=(await submitted).postData()
      assert.deepEqual(JSON.parse(payload),expected)
      await page.getByText('離線演練通過',{exact:false}).waitFor()
      assert.equal(await post(payload),409)
      await page.reload()
      await page.getByText('離線演練通過',{exact:false}).waitFor()
      assert.equal(await page.locator('#resume,#transfer').count(),0)
      console.log('PASS credential-free continuation, invalid requests, replay and reload')
      return
    }
    const test=require('node:crypto').randomBytes(12).toString('hex')
    const fields=page.locator('#transfer input[type=password]')
    await fields.first().fill('sample')
    await fields.last().fill(test)
    await page.check('#transfer input[type=checkbox]')
    const submitted=page.waitForRequest(req=>req.url()===base+'/api/trial/start')
    await page.click('#transfer button[type=submit]')
    const payload=(await submitted).postData()
    assert.ok(!payload.includes(test))
    await page.getByText('離線演練通過',{exact:false}).waitFor()
    assert.equal(await post(payload),409)
    console.log('PASS session, local login, OAEP, one-shot delivery and replay protection')
  } finally {await browser.close()}
}
test().catch(err=>{console.error(err.name,err.message.split('\n')[0].split('#')[0]);process.exitCode=1})
