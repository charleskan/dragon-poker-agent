// Local VMOS trial only. Reuse the Console's account, session, CSRF and UI helpers.
async function trial() {
  if (!store.u) return
  document.title = 'Drapo · VMOSCloud 本機測試'
  const offer = await api('/api/trial')
  root.innerHTML = `<main class="auth"><div class="loginbox">
    <div class="loginart">${art('moon')}${logo()}<div class="loginintro">
    <small>VMOSCloud · 香港 V08 · ${!offer.live?'離線演練':offer.resume?'沿用已租用的手機':'真實日租'}</small>
    <h1>冒險控制台</h1></div></div>
    <section id="trial"><h2>遊戲引繼</h2></section>
  </div></main>`
  const panel = $('#trial')
  async function progress(result) {
    panel.className="loginform"
    panel.innerHTML = '<h2>VMOSCloud 測試</h2><p role="status">'+e(result.message)+'</p>'
      + '<small>香港 V08 · 720 × 1600 · 不續租</small>'
    if (!result.done) setTimeout(async()=>{
      try {await progress(await api('/api/trial'))}
      catch {panel.innerHTML='<p>暫時無法更新。請重新載入查看進度，切勿重複提交。</p>'}
    },2000)
  }
  if (!offer.token) return progress(offer)
  if (offer.afterTransfer) {
    panel.innerHTML = `<form id="resume" class="loginform">
      <h2>繼續已引繼的角色</h2>
      <p>${offer.live?'沿用同一部香港 V08，不會重新租機、還原備份或送出引繼。':'離線演練，不會連接雲手機。'}</p>
      <p>只確認一次已核對的 923 MB 下載。接續時會辨識免費登入獎勵及公告。核對角色後試刷初始草原一次，最多 9 STP，不用龍石。</p>
      <small>日租不會續期，請在到期前安排角色轉出。</small>
      <label class="tick"><input type="checkbox" required>我確認已完成引繼，同意繼續下載及試刷。</label>
      <div id="problem" class="errorbox" role="alert" hidden></div>
      ${btnSubmit(offer.live?'接回原機並繼續':'演練原機續跑','play')}
      </form>`
    const form = $('#resume')
    form.addEventListener('submit',async event=>{
      event.preventDefault()
      event.stopPropagation()
      const submit = form.querySelector('button')
      if (submit.disabled || !form.reportValidity()) return
      submit.disabled=true
      try {
        await progress(await api('/api/trial/start',{
          token:offer.token,confirmed:true,action:'resume923'
        }))
      } catch {
        const problem = $('#problem')
        problem.textContent='未收到確認。請重新載入查看工作狀態，不要重複提交。'
        problem.hidden=false
      }
    })
    return
  }
  if (!offer.publicKey) throw new Error('未能核對引繼加密設定。')
  const key = await crypto.subtle.importKey('spki', Uint8Array.from(atob(offer.publicKey),c=>c.charCodeAt(0)),
    {name:'RSA-OAEP',hash:'SHA-256'},false,['encrypt'])
  if(key.algorithm.modulusLength!==3072) throw new Error('無法核對加密設定。')
  const attr = 'type="password" required maxlength="96" autocomplete="one-time-code" autocapitalize="off" spellcheck="false"'
  panel.innerHTML = `<form id="transfer" autocomplete="off" class="loginform">
    <h2>Dragon Poker 引繼</h2>
    <p>${offer.resume?'沿用已還原的香港 V08，不再收費。':offer.live?'新租香港 V08 一天，US$1，不續租。':'離線演練，請只填測試資料。'}使用 720 × 1600，試刷初始草原一次，最多 9 STP，不用龍石。</p>
    ${label('引繼 Key · パスキー','<input '+attr+' placeholder="舊機發出的引繼碼">')}
    ${label('引繼 Password · パスワード','<input '+attr+' placeholder="發出引繼碼時設定的密碼">')}
    <small>只填遊戲引繼資料，切勿填 Google 或 Console 密碼。瀏覽器加密後送至本機，透過雲手機剪貼簿貼上，隨即清空。完成後只會確認已核對的 923 MB 下載。</small>
    <label class="tick"><input type="checkbox" required>我確認換機，明白舊機可能無法再登入，並會在日租到期前處理角色轉出。</label>
    <div id="problem" class="errorbox" role="alert" hidden></div>
    ${btnSubmit(offer.resume?'加密提交並繼續引繼':offer.live?'加密提交並租機 · US$1':'演練加密提交','key')}
    </form>`
  const form = $('#transfer')
  form.addEventListener('submit',async event=>{
    event.preventDefault()
    event.stopPropagation()
    const submit = form.querySelector('button')
    if (submit.disabled || !form.reportValidity()) return
    const fields = [...form.querySelectorAll('input[type=password]')]
    const problem = $('#problem')
    const enc = new TextEncoder()
    submit.disabled=true
    let buf
    try {
      if(fields.some(f=>!/^[!-~]{1,96}$/.test(f.value)||f.value.includes('%s')))
        throw new Error('請核對半形英數及符號，不支援空格、全形字或 %s。')
      buf=enc.encode(JSON.stringify(fields.map(f=>f.value)))
      if(buf.length>318) throw new Error('引繼資料太長。')
      fields.forEach(f=>f.value='')
      const label=enc.encode(offer.token)
      const cipher=await crypto.subtle.encrypt({name:'RSA-OAEP',label},key,buf)
      const result=await api('/api/trial/start',{token:offer.token,confirmed:true,
        cipher:btoa(String.fromCharCode(...new Uint8Array(cipher)))})
      await progress(result)
    } catch(err) {
      problem.textContent=err.message
      problem.hidden=false
      submit.disabled=false
    } finally {if(buf)buf.fill(0)}
  })
}
enter = trial
start()
