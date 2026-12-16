'use strict'
// The single-order trial has its own session bootstrap and no production controllers.
const panel = document.getElementById('trial')
const message = document.getElementById('message')
let csrf, stream

async function api(path, body) {
  const options = {credentials: 'same-origin', cache: 'no-store', redirect: 'error'}
  if (body) {
    options.method = 'POST'
    options.headers = {'Content-Type': 'application/json', 'X-CSRFToken': csrf}
    options.body = JSON.stringify(body)
  }
  const response = await fetch(path, options)
  if (!response.ok) throw new Error('Request failed')
  const data = await response.json()
  if (data.csrf) csrf = data.csrf
  return data
}

function show(text) {
  message.textContent = text
  message.hidden = !text
}

function progress(result) {
  panel.replaceChildren()
  show(result.message)
  if (result.done) return
  stream = new EventSource('/api/trial/events')
  stream.onmessage = event => {
    const state = JSON.parse(event.data)
    show(state.message)
    if (state.done) stream.close()
  }
  stream.onerror = () => {
    if (stream.readyState === EventSource.CLOSED) {
      show('暫時無法更新。請重新載入查看進度，切勿重複提交。')
    }
  }
}

async function encrypt(fields, key, token) {
  const encoder = new TextEncoder()
  const bytes = encoder.encode(JSON.stringify(fields.map(field => field.value)))
  fields.forEach(field => { field.value = '' })
  try {
    if (bytes.length > 318) throw new Error('Input too long')
    const cipher = await crypto.subtle.encrypt(
      {name: 'RSA-OAEP', label: encoder.encode(token)}, key, bytes
    )
    return btoa(String.fromCharCode(...new Uint8Array(cipher)))
  } finally {
    bytes.fill(0)
  }
}

async function trial(offer) {
  const {live, resume, afterTransfer, token} = offer
  document.getElementById('mode').textContent = !live ? '離線演練' :
    resume ? '香港 V08 · 沿用原機' : '香港 V08 · 真實日租'
  if (!token) return progress(offer)

  let key
  if (!afterTransfer) {
    const spki = Uint8Array.from(atob(offer.publicKey), c => c.charCodeAt(0))
    key = await crypto.subtle.importKey('spki', spki, {name: 'RSA-OAEP', hash: 'SHA-256'}, false, ['encrypt'])
    if (key.algorithm.modulusLength !== 3072) throw new Error('Invalid trial key')
  }

  const input = 'type="password" required maxlength="96" autocomplete="one-time-code" autocapitalize="off" spellcheck="false"'
  const setup = afterTransfer ? `
    <h1>繼續已引繼的角色</h1>
    <p>${live ? '沿用同一部香港 V08，不會重新租機、還原備份或送出引繼。' : '離線演練，不會連接雲手機。'}</p>` : `
    <h1>Dragon Poker 引繼</h1>
    <p>${!live ? '離線演練，請只填測試資料。' : resume ? '沿用已還原的香港 V08，不再收費。' : '新租香港 V08 一天，US$1，不續租。'}</p>
    <label class="input"><span>引繼碼 · パスキー</span><input ${input} placeholder="舊機發出的引繼碼"></label>
    <label class="input"><span>引繼密碼 · パスワード</span><input ${input} placeholder="發出引繼碼時設定的密碼"></label>
    <small>只填遊戲引繼資料，切勿填 Google 或 Console 密碼。資料會在瀏覽器加密。</small>`
  const submit = afterTransfer ? (live ? '接回原機並繼續' : '演練原機續跑') :
    !live ? '演練加密提交' : resume ? '加密提交並繼續引繼' : '加密提交並租機 · US$1'
  const consent = afterTransfer ? '我確認已完成引繼，同意繼續下載及試刷。' :
    '我確認換機，明白舊機可能無法再登入，並會在日租到期前處理角色轉出。'
  panel.innerHTML = `<form id="${afterTransfer ? 'resume' : 'transfer'}" autocomplete="off">
    ${setup}
    ${live ? '<small>只確認一次 923 MB 下載。核對角色後試刷初始草原一次，最多 9 STP，不用龍石。日租不續期，請於到期前安排角色轉出。</small>' : ''}
    <label class="tick"><input type="checkbox" required>${live ? consent : '我只使用測試資料進行離線演練。'}</label>
    <div id="problem" class="errorbox" role="alert" hidden></div>
    <button class="btn pop" type="submit">${submit}</button>
  </form>`
  show('')
  const form = panel.querySelector('form')
  const button = form.querySelector('button')
  const problem = form.querySelector('#problem')
  const fields = [...form.querySelectorAll('input[type=password]')]
  form.addEventListener('submit', async event => {
    event.preventDefault()
    if (button.disabled || !form.reportValidity()) return
    button.disabled = true
    problem.hidden = true
    const data = {token, confirmed: true}
    if (afterTransfer) data.action = 'resume923'
    else {
      try {
        if (fields.length !== 2 || fields.some(f => !/^[!-~]{1,96}$/.test(f.value) || f.value.includes('%s'))) {
          throw new Error('Invalid input')
        }
        data.cipher = await encrypt(fields, key, token)
      } catch {
        problem.textContent = '請核對長度和半形英數或符號，不支援空格、全形字或 %s。'
        problem.hidden = false
        button.disabled = false
        return
      }
    }
    try {
      progress(await api('/api/trial/start', data))
    } catch {
      // The operation may have started. Never submit again without rechecking the offer.
      panel.replaceChildren()
      show('未收到確認。請重新載入查看工作狀態，不要重複提交。')
    }
  })
}

async function start() {
  const token = new URLSearchParams(location.hash.slice(1)).get('setup')
  if (location.hash) history.replaceState(null, '', '/')
  let session = await api('/api/session')
  if (!session.user && token) session = await api('/api/activate', {token})
  if (session.user?.role !== 'admin') throw new Error('Local login required')
  await trial(await api('/api/trial'))
}

window.addEventListener('pagehide', () => {
  stream?.close()
  panel.querySelectorAll('input[type=password]').forEach(field => { field.value = '' })
})
window.addEventListener('pageshow', e => { if (e.persisted) location.reload() })
start().catch(() => show('無法開啟本機測試。請從本機啟動器重新進入。'))
