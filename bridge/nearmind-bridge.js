// NearMind WhatsApp bridge (normal WhatsApp). Links NearMind's own number as a linked device, passes every 1:1 message
// to the server, and sends the server's replies back.
//  - It never starts a chat: it only replies to people who have written to NearMind's number first.
//  - Groups, status updates and the number's own chats are ignored.
// Run: WA_PHONE=<NearMind's number, digits> node nearmind-bridge.js   (pairing code on first run: GET /status)
import makeWASocket, { useMultiFileAuthState, DisconnectReason, fetchLatestBaileysVersion, Browsers } from '@whiskeysockets/baileys'
import pino from 'pino'
import http from 'node:http'
import fs from 'node:fs'

const PHONE = (process.env.WA_PHONE || '').replace(/\D/g, '')
if (!PHONE) { console.error('Set WA_PHONE (NearMind\'s WhatsApp number, digits only) in .env'); process.exit(1) }
const APP = process.env.APP_URL || 'http://127.0.0.1:5215'
const PORT = Number(process.env.BRIDGE_PORT || 5216)
const JID_FILE = './jids.json'   // number -> the chat id they wrote from, so replies survive a restart

const norm = j => (j || '').split('@')[0].split(':')[0]
const digits = s => String(s || '').replace(/\D/g, '')
const jidOf = new Map((() => { try { return Object.entries(JSON.parse(fs.readFileSync(JID_FILE, 'utf8'))) } catch { return [] } })())
const remember = (n, j) => { if (jidOf.get(n) === j) return; jidOf.set(n, j); try { fs.writeFileSync(JID_FILE, JSON.stringify(Object.fromEntries(jidOf))) } catch {} }

// Guards: skip messages from before this start (WhatsApp can replay old ones), never handle one message twice,
// and stop a runaway loop (at most 60 messages in 10 seconds).
const STARTED = Math.floor(Date.now() / 1000)
const seen = new Set()
let recent = []
function fresh(m) {
  const ts = Number(m.messageTimestamp?.low ?? m.messageTimestamp ?? 0)
  if (ts && ts < STARTED - 5) return false
  const id = m.key?.id
  if (id) { if (seen.has(id)) return false; seen.add(id); if (seen.size > 5000) seen.clear() }
  const now = Date.now()
  recent = recent.filter(t => now - t < 10000)
  if (recent.length >= 60) return false
  recent.push(now)
  return true
}

let sock, state = 'starting', code = null
const queue = []
let pumping = false

async function pump() {
  if (pumping) return
  pumping = true
  while (queue.length && state === 'open') {
    const { jid, text } = queue.shift()
    try {
      try { await sock.sendPresenceUpdate('composing', jid) } catch {}
      await new Promise(r => setTimeout(r, Math.min(4500, 1200 + text.length * 22)))   // "typing…" at a human pace
      try { await sock.sendPresenceUpdate('paused', jid) } catch {}
      await sock.sendMessage(jid, { text })
    } catch (e) { console.error('send failed', e?.message) }
    await new Promise(r => setTimeout(r, 800))
  }
  pumping = false
}

async function start() {
  const { state: auth, saveCreds } = await useMultiFileAuthState('./auth')
  const { version } = await fetchLatestBaileysVersion()
  sock = makeWASocket({ version, auth, logger: pino({ level: 'silent' }), browser: Browsers.windows('Chrome'),
                        markOnlineOnConnect: false, syncFullHistory: false })
  sock.ev.on('creds.update', saveCreds)

  if (!sock.authState.creds.registered) {
    state = 'pairing'
    setTimeout(async () => {
      try { code = await sock.requestPairingCode(PHONE); console.log('PAIRING CODE', code) }
      catch (e) { console.error('pairing failed', e?.message); state = 'error' }
    }, 3000)
    setTimeout(() => { if (!sock.authState.creds.registered && state === 'pairing') { code = null; try { sock.ws.close() } catch {} } }, 100000)
  }

  sock.ev.on('connection.update', ({ connection, lastDisconnect }) => {
    if (connection === 'open') { state = 'open'; code = null; console.log('WhatsApp connected'); pump() }
    else if (connection === 'close') {
      if (lastDisconnect?.error?.output?.statusCode === DisconnectReason.loggedOut) { state = 'logged_out'; console.log('logged out'); return }
      state = 'reconnecting'
      setTimeout(start, 2000)
    }
  })

  sock.ev.on('messages.upsert', async ({ messages, type }) => {
    if (type !== 'notify') return
    for (const m of messages) {
      const remote = m.key.remoteJid || ''
      if (m.key.fromMe || remote.endsWith('@g.us') || remote === 'status@broadcast') continue
      const text = m.message?.conversation || m.message?.extendedTextMessage?.text
      if (!text || !fresh(m)) continue
      // the phone number behind the chat (newer chats use a hidden id; the real number is in remoteJidAlt)
      const alt = norm(m.key.remoteJidAlt)
      const num = remote.endsWith('@lid') && alt ? alt : norm(remote)
      if (num.length < 8) continue
      remember(num, remote)
      try {
        await fetch(`${APP}/api/wa/incoming`, { method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify({ text, from: num }) })
      } catch (e) { console.error('server unreachable', e?.message) }
    }
  })
}

http.createServer((req, res) => {
  const json = (o, c = 200) => { res.writeHead(c, { 'content-type': 'application/json' }); res.end(JSON.stringify(o)) }
  if (req.method === 'GET' && req.url === '/status') return json({ state, code })
  if (req.method === 'POST' && req.url === '/send') {
    let b = ''
    req.on('data', d => (b += d))
    req.on('end', () => {
      let d
      try { d = JSON.parse(b || '{}') } catch { return json({ ok: false }, 400) }
      const jid = jidOf.get(digits(d.to))
      if (!d.text || !jid) return json({ ok: false, error: 'this person has not written to NearMind yet' }, 403)
      queue.push({ jid, text: String(d.text).slice(0, 3500) })
      pump()
      json({ ok: true })
    })
    return
  }
  json({ error: 'not found' }, 404)
}).listen(PORT, '127.0.0.1', () => console.log('bridge on', PORT))

start()
