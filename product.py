"""NearMind for everyone: accounts, plans (Free / Plus / Max), neighbor + family invites, the request flow over WhatsApp,
the daily check-in, push notifications and the installable app (/app).

Works over normal WhatsApp (the bridge, linked to a NearMind phone) or the WhatsApp Business Cloud API: server.py passes in
`send(num, text, fresh)` and this module never cares which one it is."""
import base64, datetime, hashlib, hmac, json, os, re, secrets, sqlite3, threading, time, urllib.parse, urllib.request
from pathlib import Path
from flask import Blueprint, Response, request, send_from_directory

HERE = Path(__file__).parent
DATA = HERE / "data"
DATA.mkdir(exist_ok=True)

PLANS = {
    "free": dict(name="Free", neighbors=5, requests=30, checkin=False, family=0),
    "plus": dict(name="Plus", neighbors=15, requests=80, checkin=True, family=1),
    "max": dict(name="Max", neighbors=None, requests=None, checkin=True, family=None),   # None = unlimited
}
PRICES = {  # id -> plan, cents, interval
    "plus_month": ("plus", 199, "month"), "plus_year": ("plus", 999, "year"),
    "max_month": ("max", 299, "month"), "max_year": ("max", 1499, "year"),
}
ITEMS = ["Medicine & first aid", "Tools", "Chargers & cables", "Car rides", "Kitchen basics (salt, sugar, eggs)", "Kids & baby things"]
ASK_TIMEOUT = float(os.getenv("NM_REPLY_TIMEOUT_MIN", "15")) * 60
TZ_DEFAULT = int(os.getenv("NM_TZ_OFFSET", "180"))          # minutes east of UTC (Saudi Arabia = 180)
EMERGENCY = os.getenv("NM_EMERGENCY", "997")

# ---------------------------------------------------------------- storage
_db = sqlite3.connect(os.getenv("NM_DB", str(DATA / "nearmind.db")), check_same_thread=False, isolation_level=None)
_db.row_factory = sqlite3.Row
_L = threading.RLock()
_db.executescript("""
create table if not exists users(num text primary key, name text default '', house text default '', plan text default 'free',
  plan_until real default 0, invite text unique, checkin_on int default 0, checkin_time text default '09:00',
  checkin_grace int default 120, tz int, last_in real default 0, created real, tutorial int default 0);
create table if not exists links(owner text, num text, role text, name text default '', house text default '', items text default '',
  quiet text default '', step int default 0, status text default 'onboarding', joined real, primary key(owner, num, role));
create table if not exists requests(id integer primary key, owner text, text text, item text, created real, month text, status text default 'open');
create table if not exists asks(req integer, num text, status text default 'waiting', note text default '', opt int default 0,
  sent real, nudged int default 0, primary key(req, num));
create table if not exists codes(code text primary key, num text, exp real);
create table if not exists tokens(token text primary key, num text, created real);
create table if not exists subs(endpoint text primary key, num text, sub text);
create table if not exists checkins(owner text, day text, sent real, replied real default 0, alerted real default 0, primary key(owner, day));
create table if not exists invoices(id text primary key, num text, pid text, status text default 'pending', created real);
create table if not exists inbox(id integer primary key, num text, who text, text text, at real);
""")


def _col(table, col, decl):
    try:
        _db.execute(f"alter table {table} add column {col} {decl}")
    except sqlite3.OperationalError:
        pass                                   # already there


for _t, _c, _d in (("users", "lang", "text default ''"), ("links", "asked", "int default 0"), ("links", "helped", "int default 0"),
                   ("links", "notes", "text default ''"), ("asks", "q", "int default 0"), ("requests", "chosen", "text default ''"),
                   ("requests", "borrow", "int default 0"), ("users", "renew_sent", "int default 0"), ("requests", "remind_at", "real default 0"), ("requests", "done_at", "real default 0")):
    _col(_t, _c, _d)


def q(sql, args=()):
    with _L:
        return [dict(r) for r in _db.execute(sql, args).fetchall()]


def q1(sql, args=()):
    r = q(sql, args)
    return r[0] if r else None


def run(sql, args=()):
    with _L:
        return _db.execute(sql, args).lastrowid


def digits(x):
    return "".join(c for c in str(x or "") if c.isdigit())


# ---------------------------------------------------------------- plans
def plan_of(u):
    p = u.get("plan") or "free"
    if p != "free" and (u.get("plan_until") or 0) < time.time():
        return "free"
    return p


def limits(u):
    return PLANS[plan_of(u)]


def local_now(u):
    tz = u.get("tz") if u.get("tz") is not None else TZ_DEFAULT
    return datetime.datetime.utcnow() + datetime.timedelta(minutes=tz)


def used_this_month(u):
    return q1("select count(*) n from requests where owner=? and month=?", (u["num"], local_now(u).strftime("%Y-%m")))["n"]


def active_links(owner, role):
    return q("select * from links where owner=? and role=? and status='active' order by joined", (owner, role))


def user(num, create=True):
    num = digits(num)
    u = q1("select * from users where num=?", (num,))
    if not u and create and num:
        run("insert or ignore into users(num, invite, created) values(?,?,?)", (num, secrets.token_hex(4), time.time()))
        u = q1("select * from users where num=?", (num,))
    return u


def first_name(u):
    return (u.get("name") or "").split(" ")[0] or "your neighbor"


# ---------------------------------------------------------------- wired up by the server (start() at the bottom)
class Ctx:
    send = None        # send(num, text, fresh) -> bool   (WhatsApp, either transport)
    chat = None        # chat(messages, json_mode=False, ..., effort=None) -> str   (the LLM)
    nm_number = ""     # NearMind's own WhatsApp number, for wa.me links


def wa_link(text):
    return f"https://wa.me/{Ctx.nm_number}?text=" + urllib.parse.quote(text)


def invite_links(u):
    return {"neighbor": wa_link(f"JOIN {u['invite']}"), "family": wa_link(f"FAMILY {u['invite']}")}


# ---------------------------------------------------------------- push notifications (Web Push, VAPID)
VAPID_FILE = DATA / "vapid.pem"


def vapid_public():
    try:
        from py_vapid import Vapid01
        from cryptography.hazmat.primitives import serialization
        if not VAPID_FILE.exists():
            v = Vapid01()
            v.generate_keys()
            v.save_key(str(VAPID_FILE))
        v = Vapid01.from_file(str(VAPID_FILE))
        raw = v.public_key.public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()
    except Exception as e:
        print("push keys unavailable:", repr(e)[:160], flush=True)
        return ""


def push_to(num, title, body):
    subs = q("select * from subs where num=?", (num,))
    if not subs:
        return

    def go():
        try:
            from pywebpush import webpush, WebPushException
        except Exception:
            return
        for s in subs:
            try:
                webpush(subscription_info=json.loads(s["sub"]), data=json.dumps({"title": title, "body": body[:300]}),
                        vapid_private_key=str(VAPID_FILE), vapid_claims={"sub": os.getenv("NM_VAPID_SUB", "mailto:noreply@example.com")},
                        ttl=86400)
            except WebPushException as e:
                if getattr(e, "response", None) is not None and e.response.status_code in (404, 410):
                    run("delete from subs where endpoint=?", (s["endpoint"],))      # the phone unsubscribed
            except Exception as e:
                print("push failed:", repr(e)[:160], flush=True)
    threading.Thread(target=go, daemon=True).start()


AR = re.compile(r"[\u0600-\u06FF]")
_TR = {}


def translate(text, lang):
    """NearMind's fixed messages are written in English; Arabic speakers get them in Arabic (and the other way round)."""
    if lang not in ("ar", "en") or bool(AR.search(text)) == (lang == "ar") or not Ctx.chat:
        return text
    key = (lang, text)
    if key not in _TR:
        try:
            out = Ctx.chat([{"role": "system", "content": ("Translate this WhatsApp message into natural, warm " + ("Arabic (Saudi-friendly)" if lang == "ar" else "English") +
                            ". Keep emojis, *bold*, _italics_, links, numbers, names and these command words exactly as they are: "
                            "JOIN FAMILY MORE CANCEL STOP LOGIN HELP INVITE STATUS THANKS. Return only the translation.")},
                            {"role": "user", "content": text}], effort="minimal").strip()
            if len(_TR) > 2000:
                _TR.clear()
            _TR[key] = out or text
        except Exception as e:
            print("translate failed:", repr(e)[:120], flush=True)
            return text
    return _TR[key]


def deliver(num, text, title="NearMind", push=True):
    """Every message NearMind sends: WhatsApp + the app's inbox + a push notification (so it rings even when the
    WhatsApp chat is muted, or when NearMind writes in your own 'message yourself' chat, which never notifies)."""
    u = user(num)
    text = translate(text, u.get("lang") or "")
    run("insert into inbox(num, who, text, at) values(?,?,?,?)", (u["num"], "nm", text, time.time()))
    fresh = time.time() - (u.get("last_in") or 0) < 23 * 3600
    ok = False
    try:
        ok = bool(Ctx.send and Ctx.send(u["num"], text, fresh))
    except Exception as e:
        print("send failed:", repr(e)[:160], flush=True)
    if push:
        push_to(u["num"], title, text)
    return ok


# ---------------------------------------------------------------- LLM helpers (with plain fallbacks)
def ask_llm(system, user_text):
    try:
        raw = Ctx.chat([{"role": "system", "content": system}, {"role": "user", "content": user_text}], json_mode=True)   # NM_EFFORT (high)
        return json.loads(raw[raw.find("{"): raw.rfind("}") + 1])
    except Exception as e:
        print("llm failed:", repr(e)[:160], flush=True)
        return None


PICK = """You are NearMind, a WhatsApp helper that privately asks neighbors for small favors on behalf of {owner}.
Pick 1-3 neighbors most likely to help. Use ONLY what each neighbor listed (items, notes). Never assume someone owns something
they did not list; for general help (carrying, checking on someone, a ride) anyone kind and nearby may be asked.
Skip neighbors inside their quiet hours unless it is urgent (illness, injury, safety). Local time now: {now}.
Prefer neighbors who reliably helped before, but spread requests fairly so the same person isn't asked every time.
If the request is too vague to know what is needed (e.g. "I need help"), set picks = [] and put ONE short question in "clarify".
Return JSON: {{"item": "what is needed, 2-5 words", "urgency": "low|normal|high", "picks": [neighbor ids],
"ask": "the private message to each neighbor, 1-2 short polite sentences, uses {{name}} for their name, says it's for {owner}, ends with a yes/no question",
"owner_reply": "1-2 short sentences to {owner}: who you asked and why", "clarify": "",
"borrow": true if it is something lent that must be given back (ladder, drill, charger), false if used up or a service}}
Write "ask" and "owner_reply" in the same language as the request.
If nobody fits, picks = [] and owner_reply explains kindly. If it sounds like an emergency (can't breathe, chest pain, fire, bad fall),
owner_reply must FIRST tell them to call {emergency} now, and still pick neighbors who can come."""

ANSWER = """A neighbor was privately asked for a favor and replied. Return JSON {"answer": "yes|no|unclear",
"note": "their answer for the requester in under 12 words, e.g. 'can bring Panadol in 10 min'"}"""


def fallback_answer(text):
    t = text.lower()
    if re.search(r"\b(no|sorry|can't|cannot|don't|dont|not)\b", t):
        return {"answer": "no", "note": text[:80]}
    if re.search(r"\b(yes|yeah|yep|sure|ok|okay|coming|have|on my way|of course)\b", t):
        return {"answer": "yes", "note": text[:80]}
    return {"answer": "unclear", "note": text[:80]}


# ---------------------------------------------------------------- conversations
HELP = ("*NearMind*\n"
        "Just write what you need, e.g. \"I'm sick, can someone bring Panadol?\"\n\n"
        "*INVITE*  link to add neighbors\n*STATUS*  your plan and neighbors\n*MORE*  ask other neighbors\n"
        "*CANCEL*  drop the open request\n*THANKS*  thank whoever helped you last\n*LOGIN*  code for the NearMind app\n*STOP*  stop getting neighbor requests")
SMALL_TALK = {"thanks", "thank you", "ok", "okay", "thx", "ty", "👍", "🙏", "cool", "great", "nice"}
_ULOCK = {}


def ulock(num):
    with _L:
        return _ULOCK.setdefault(num, threading.Lock())


def handle(num, text, from_app=False):
    """Every message to NearMind (WhatsApp or the app's chat box). Runs in a thread so the webhook returns at once."""
    num, text = digits(num), (text or "").strip()[:600]
    if not num or not text:
        return
    threading.Thread(target=_handle, args=(num, text, from_app), daemon=True).start()


def _handle(num, text, from_app):
    with ulock(num):
        try:
            _route(num, text, from_app)
        except Exception as e:
            print("handle failed:", repr(e)[:300], flush=True)
            deliver(num, "⚠️ Something went wrong on my side. Please try again.")


AR_WORDS = {"المزيد": "more", "إلغاء": "cancel", "الغاء": "cancel", "توقف": "stop", "إيقاف": "stop", "ايقاف": "stop",
            "مساعدة": "help", "دعوة": "invite", "حالة": "status", "الحالة": "status", "دخول": "login", "شكرا": "thanks", "شكراً": "thanks"}
AR_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")


def _route(num, text, from_app):
    new = not user(num, create=False)
    u = user(num)
    text = text.translate(AR_DIGITS)
    text = AR_WORDS.get(text.strip(" .!؟?"), text)
    lang = "ar" if AR.search(text) else ("en" if re.search(r"[a-zA-Z]{3}", text) and not re.match(r"^(join|family|login)\b", text, re.I) else "")
    if lang and lang != u.get("lang"):
        run("update users set lang=? where num=?", (lang, num))
        u["lang"] = lang
    if not from_app:
        run("update users set last_in=? where num=?", (time.time(), num))
    run("insert into inbox(num, who, text, at) values(?,?,?,?)", (num, "me", text, time.time()))
    low = text.lower().strip(" .!")
    word = low.split()[0] if low else ""

    if low in ("stop", "unsubscribe", "quit"):
        rows = q("select * from links where num=? and status!='left'", (num,))
        run("update links set status='left' where num=?", (num,))
        run("update asks set status='no' where num=? and status='waiting'", (num,))
        for r in rows:
            deliver(r["owner"], f"ℹ️ {r['name'] or 'A neighbor'} left your NearMind circle.")
        deliver(num, "Done. You won't get neighbor requests anymore. Send JOIN with a new invite code to come back.", push=False)
        return
    m = re.match(r"^(join|family)\s+([0-9a-f]{8})\b", low)
    if m:
        return join(u, m.group(1), m.group(2))
    if word == "login":
        run("delete from codes where num=? or exp<?", (num, time.time()))
        code = next(c for c in (f"{secrets.randbelow(10**6):06d}" for _ in range(50)) if not q1("select 1 from codes where code=?", (c,)))
        run("insert into codes values(?,?,?)", (code, num, time.time() + 600))
        deliver(num, f"🔐 Your NearMind app code: *{code}*\nIt works for 10 minutes. Never share it.", push=False)
        return
    step = q1("select * from links where num=? and status='onboarding' order by joined desc", (num,))
    if step:
        return onboarding(step, text)
    if checkin_reply(u):
        if low in SMALL_TALK or len(low) <= 12:
            return
    ask = q1("select a.*, r.owner, r.item from asks a join requests r on r.id=a.req where a.num=? and a.status='waiting' "
             "and r.status='open' order by a.sent desc", (num,))
    if ask and not from_app:
        return answer(ask, text)
    if new and not from_app:
        deliver(num, "👋 Hi! I'm NearMind. I privately ask your neighbors for small favors, so you never have to knock on doors.\n\n"
                     f"Add neighbors with this link: {invite_links(u)['neighbor']}\n\nThen just tell me what you need. Send HELP for more.")
        if len(low) < 15 or word in ("hi", "hello", "hey", "start", "salam", "مرحبا"):
            return
    if word in ("help", "/help", "?"):
        return deliver(num, HELP)
    if word in ("invite", "/invite"):
        l = invite_links(u)
        return deliver(num, f"Send this to a neighbor:\n{l['neighbor']}\n\nFor family far away (they get check-in alerts):\n{l['family']}")
    if word in ("status", "/status"):
        return deliver(num, status_text(u))
    open_req = q1("select * from requests where owner=? and status='open' order by id desc", (num,))
    if not open_req and (word == "thanks" or low in ("thank you", "thanks!", "شكرا", "شكراً")):
        last = q1("select * from requests where owner=? and chosen!='' and done_at>? order by id desc", (num, time.time() - 3 * 86400))
        if last:
            helper = q1("select name from links where owner=? and num=? and role='neighbor'", (num, last["chosen"])) or {}
            deliver(last["chosen"], f"💚 {first_name(u)} says thank you for helping with {last['item']}!", title="A thank-you 💚")
            return deliver(num, f"Passed your thanks on to {helper.get('name') or 'them'} 💚")
    if open_req:
        if word in ("cancel", "/new", "/cancel"):
            close(open_req, None)
            return deliver(num, "Okay, dropped. What else do you need?")
        if word == "more":
            return ask_more(u, open_req)
        qa = q1("select * from asks where req=? and q=1 order by sent desc", (open_req["id"],))
        if qa and not re.fullmatch(r"#?\d", low):
            run("update asks set q=0 where req=? and num=?", (qa["req"], qa["num"]))
            deliver(qa["num"], f"💬 {first_name(u)}: {text}", title=f"{first_name(u)} replied")
            return deliver(num, "Passed on ✅")
        if choose(u, open_req, low):
            return
        if low in SMALL_TALK:
            return deliver(num, "👍 I'll tell you as soon as someone answers.")
        close(open_req, None)                 # a new request replaces the open one; its neighbors are thanked and released
    new_request(u, text)


def status_text(u):
    lim, p = limits(u), plan_of(u)
    nb, fam = active_links(u["num"], "neighbor"), active_links(u["num"], "family")
    cap = lambda v: "unlimited" if v is None else str(v)
    lines = [f"*Plan:* {PLANS[p]['name']}", f"*Requests this month:* {used_this_month(u)} / {cap(lim['requests'])}",
             f"*Neighbors:* {len(nb)} / {cap(lim['neighbors'])}"]
    lines += [f"• {n['name'] or n['num']}" + (f" ({n['house']})" if n["house"] else "") + (f": {n['items']}" if n["items"] else "") for n in nb]
    if fam:
        lines.append("*Family:* " + ", ".join(f["name"] or f["num"] for f in fam))
    lines.append(f"*Daily check-in:* {'on at ' + u['checkin_time'] if u['checkin_on'] and lim['checkin'] else 'off'}")
    return "\n".join(lines)


# --- joining a circle
def join(u, role, code):
    owner = q1("select * from users where invite=?", (code,))
    role = "family" if role == "family" else "neighbor"
    if not owner:
        return deliver(u["num"], "Hmm, that invite code doesn't exist. Ask your neighbor to send the link again.", push=False)
    if owner["num"] == u["num"]:
        return deliver(u["num"], "That's your own invite link 🙂 Send it to a neighbor so they can join.", push=False)
    have = q1("select * from links where owner=? and num=? and role=?", (owner["num"], u["num"], role))
    if have and have["status"] == "active":
        return deliver(u["num"], f"You're already in {first_name(owner)}'s NearMind circle ✅", push=False)
    lim = limits(owner)[role + "s" if role == "neighbor" else "family"]
    if lim is not None and len(active_links(owner["num"], role)) >= lim:
        deliver(u["num"], f"{first_name(owner)}'s NearMind circle is full right now. I've let them know.", push=False)
        word = "neighbors" if role == "neighbor" else "family members"
        return deliver(owner["num"], f"Someone tried to join as one of your {word}, but your {PLANS[plan_of(owner)]['name']} plan "
                                     f"is full ({lim}). Upgrade in the NearMind app to add more.")
    run("insert or replace into links(owner, num, role, step, status, joined) values(?,?,?,1,'onboarding',?)",
        (owner["num"], u["num"], role, time.time()))
    deliver(u["num"], f"👋 Welcome! You're joining *{first_name(owner)}*'s NearMind circle"
                      + (" as family. You'll get an alert if they miss their daily check-in.\n\n" if role == "family"
                         else ". I'll only message you when they need a small favor, and you can always say no.\n\n")
                      + "First: what's your name" + ("?" if role == "family" else " and your house or apartment number?"), push=False)


def onboarding(link, text):
    owner = user(link["owner"])
    key = (link["owner"], link["num"], link["role"])
    if link["step"] == 1:
        name, house = text, ""
        m = re.match(r"^(.*?)[,\-–]\s*(.+)$", text) or re.match(r"^(.*?)\s+((?:house|apt|apartment|flat|villa|#|no\.?|building)\s*.+)$", text, re.I)
        if m:
            name, house = m.group(1).strip(), m.group(2).strip()
        run("update links set name=?, house=? where owner=? and num=? and role=?", (name[:40], house[:60], *key))
        if not (user(link["num"]).get("name")):
            run("update users set name=? where num=?", (name[:40], link["num"]))
        if link["role"] == "family":
            run("update links set step=0, status='active' where owner=? and num=? and role=?", key)
            deliver(link["num"], "✅ Done! Thank you for looking out for them. Send STOP any time to leave.", push=False)
            return deliver(owner["num"], f"✅ {name[:40]} joined as your family contact. They'll be alerted if you miss a daily check-in.")
        run("update links set step=2 where owner=? and num=? and role=?", key)
        opts = "\n".join(f"{i}. {t}" for i, t in enumerate(ITEMS, 1))
        return deliver(link["num"], f"Thanks! What can you usually help with? Reply with numbers, e.g. *1 4*, and add anything else in words.\n\n{opts}", push=False)
    if link["step"] == 2:
        picked = [ITEMS[int(d) - 1] for d in re.findall(r"\b([1-6])\b", text)]
        extra = re.sub(r"[\d,\s.]+", " ", text).strip()
        items = ", ".join(dict.fromkeys(picked + ([extra] if len(extra) > 2 else []))) or text[:120]
        run("update links set items=?, step=3 where owner=? and num=? and role=?", (items[:300], *key))
        return deliver(link["num"], "Last one: any quiet hours when I shouldn't message you? e.g. *22-8*, or *any* if any time is fine.", push=False)
    quiet = "" if text.lower().strip() in ("any", "no", "none", "anytime", "any time") else text[:40]
    run("update links set quiet=?, step=0, status='active' where owner=? and num=? and role=?", (quiet, *key))
    l = q1("select * from links where owner=? and num=? and role=?", key)
    deliver(l["num"], f"✅ All set, {l['name'] or 'neighbor'}! I'll only message you when {first_name(owner)} needs a hand. "
                      "Send STOP any time to leave.", push=False)
    deliver(owner["num"], f"✅ {l['name'] or 'A neighbor'} joined your circle" + (f" ({l['house']})" if l["house"] else "")
                          + (f". Can help with: {l['items']}" if l["items"] else "."))


# --- requests
def new_request(u, text):
    lim = limits(u)
    if lim["requests"] is not None and used_this_month(u) >= lim["requests"]:
        return deliver(u["num"], f"You've used all {lim['requests']} requests this month on the {PLANS[plan_of(u)]['name']} plan. "
                                 "Upgrade in the NearMind app for more, or wait for next month.")
    nbs = active_links(u["num"], "neighbor")
    if not nbs:
        return deliver(u["num"], "You don't have any neighbors in your circle yet. Send them this link to join:\n"
                                 + invite_links(u)["neighbor"])
    roster = "\n".join(f"id {i}: {n['name'] or 'Neighbor'}; home {n['house'] or '?'}; can help with: {n['items'] or 'not listed'}; "
                       f"quiet hours: {n['quiet'] or 'none'}; helped {n['helped']} of {n['asked']} times asked"
                       + (f"; past help: {n['notes']}" if n["notes"] else "") for i, n in enumerate(nbs))
    plan = ask_llm(PICK.format(owner=first_name(u), now=local_now(u).strftime("%a %H:%M"), emergency=EMERGENCY),
                   f"Neighbors:\n{roster}\n\nRequest from {first_name(u)}: {text}")
    if not plan:
        words = set(re.findall(r"[a-z]{4,}", text.lower()))
        ranked = sorted(range(len(nbs)), key=lambda i: -len(words & set(re.findall(r"[a-z]{4,}", nbs[i]["items"].lower()))))
        plan = {"item": text[:40], "picks": ranked[:2], "ask": "Hi {name}, " + first_name(u) + " is asking: \"" + text[:200] + "\". Can you help?",
                "owner_reply": "I've asked " + " and ".join(nbs[i]["name"] or "a neighbor" for i in ranked[:2]) + " privately."}
    picks = [int(i) for i in plan.get("picks") or [] if str(i).isdigit() and int(i) < len(nbs)][:3]
    if not picks and plan.get("clarify"):
        return deliver(u["num"], str(plan["clarify"])[:300])         # not counted: nobody was asked yet
    if not picks:
        return deliver(u["num"], plan.get("owner_reply") or "None of your neighbors seems right for this one. Try asking differently?")
    rid = run("insert into requests(owner, text, item, created, month, borrow) values(?,?,?,?,?,?)",
              (u["num"], text, str(plan.get("item") or text)[:60], time.time(), local_now(u).strftime("%Y-%m"), 1 if plan.get("borrow") else 0))
    deliver(u["num"], plan.get("owner_reply") or "Asking now…")
    send_asks(u, rid, [nbs[i] for i in dict.fromkeys(picks)], plan.get("ask") or "Hi {name}, can you help " + first_name(u) + "? " + text)


def send_asks(u, rid, nbs, ask):
    for n in nbs:
        msg = ask.replace("{name}", (n["name"] or "there").split(" ")[0]) + "\n\n_Reply here. You can always say no 🙂_"
        run("insert or replace into asks(req, num, sent) values(?,?,?)", (rid, n["num"], time.time()))
        run("update links set asked=asked+1 where owner=? and num=? and role='neighbor'", (u["num"], n["num"]))
        deliver(n["num"], msg, title=f"{first_name(u)} needs a hand")


def answer(ask, text):
    owner = user(ask["owner"])
    nb = q1("select * from links where owner=? and num=? and role='neighbor'", (ask["owner"], ask["num"])) or {}
    name = nb.get("name") or "Your neighbor"
    a = ask_llm(ANSWER, f"Asked for: {ask['item']}\nReply: {text}") or fallback_answer(text)
    verdict = a.get("answer") if a.get("answer") in ("yes", "no", "unclear") else "unclear"
    note = str(a.get("note") or text)[:120]
    if verdict == "unclear":                  # a question or a maybe: pass it on, and send the owner's answer straight back
        run("update asks set q=1 where req=? and num=?", (ask["req"], ask["num"]))
        return deliver(owner["num"], f"💬 *{name}*: \"{text[:300]}\"\n_Reply here and I'll pass it on to {name}._", title=f"{name} replied")
    opt = 0
    if verdict == "yes":
        opt = (q1("select max(opt) m from asks where req=?", (ask["req"],))["m"] or 0) + 1
    run("update asks set status=?, note=?, opt=? where req=? and num=?", (verdict, note, opt, ask["req"], ask["num"]))
    if verdict == "yes":
        deliver(ask["num"], f"Thank you! I'll tell {first_name(owner)} and confirm with you.", push=False)
        return deliver(owner["num"], f"✅ *{name}*: {note}\nReply *{opt}* to accept {name}.", title=f"{name} can help")
    deliver(ask["num"], "No problem at all, thanks for answering 🙏", push=False)
    left = q("select * from asks where req=? and status in ('waiting','yes')", (ask["req"],))
    if not left:
        return deliver(owner["num"], f"{name} can't help this time, and nobody else said yes yet. Reply *MORE* to ask other neighbors.")
    deliver(owner["num"], f"{name} can't help this time.")


def choose(u, req, low):
    offers = q("select a.*, l.name, l.house from asks a left join links l on l.owner=? and l.num=a.num and l.role='neighbor' "
               "where a.req=? and a.status='yes' order by a.opt", (u["num"], req["id"]))
    if not offers:
        return False
    pick = None
    m = re.fullmatch(r"#?(\d)", low)
    if m:
        pick = next((o for o in offers if o["opt"] == int(m.group(1))), None)
        if not pick:                          # a number that isn't one of the offers: say so, don't treat it as a new request
            deliver(u["num"], "Reply with " + " or ".join(f"*{o['opt']}*" for o in offers) + " to choose.")
            return True
    elif len(offers) == 1 and re.fullmatch(r"(yes|ok|okay|sure|accept|yes please|please|go ahead|perfect)", low):
        pick = offers[0]
    else:
        pick = next((o for o in offers if o["name"] and o["name"].split(" ")[0].lower() in low.split()), None)
    if not pick:
        return False
    home = f" {first_name(u)}'s home: {u['house']}." if u.get("house") else ""
    deliver(pick["num"], f"🙌 {first_name(u)} says yes please, thank you!{home}", title="You're helping " + first_name(u))
    close(req, pick["num"])
    nb = q1("select notes from links where owner=? and num=? and role='neighbor'", (u["num"], pick["num"])) or {}
    notes = ([x for x in (nb.get("notes") or "").split("; ") if x] + [req["item"]])[-4:]
    run("update links set helped=helped+1, notes=? where owner=? and num=? and role='neighbor'", ("; ".join(notes), u["num"], pick["num"]))
    run("update requests set chosen=?, remind_at=? where id=?", (pick["num"], time.time() + 86400 if req.get("borrow") else 0, req["id"]))
    deliver(u["num"], f"Done ✅ {pick['name'] or 'Your neighbor'} is helping. Send *THANKS* later and I'll pass it on 🙏")
    return True


def close(req, chosen):
    run("update requests set status='done', done_at=? where id=?", (time.time(), req["id"]))
    for a in q("select * from asks where req=? and status in ('waiting','yes') and num!=?", (req["id"], chosen or "")):
        run("update asks set status='released' where req=? and num=?", (req["id"], a["num"]))
        deliver(a["num"], "Thanks! It's sorted now, no need anymore 🙏", push=False)


def ask_more(u, req):
    asked = {a["num"] for a in q("select num from asks where req=?", (req["id"],))}
    rest = [n for n in active_links(u["num"], "neighbor") if n["num"] not in asked]
    if not rest:
        return deliver(u["num"], "I've already asked everyone in your circle. Invite more neighbors with INVITE.")
    deliver(u["num"], "Asking " + " and ".join(n["name"] or "a neighbor" for n in rest[:3]) + " now.")
    send_asks(u, req["id"], rest[:3], "Hi {name}, " + first_name(u) + " is asking: \"" + req["text"][:200] + "\". Can you help?")


# --- daily check-in
def checkin_reply(u):
    day = local_now(u).strftime("%Y-%m-%d")
    c = q1("select * from checkins where owner=? and day=? and replied=0", (u["num"], day))
    if not c:
        return False
    run("update checkins set replied=? where owner=? and day=?", (time.time(), u["num"], day))
    if c["alerted"]:
        for r in alert_list(u):
            deliver(r["num"], f"✅ Good news: {first_name(u)} just replied to their check-in. They're OK.", title="All OK")
    deliver(u["num"], "Thanks! Have a good day ☀️", push=False)
    return True


def alert_list(u):
    return active_links(u["num"], "family") or active_links(u["num"], "neighbor")[:3]


def tick():
    """Every 30 s: send check-ins that are due, alert if nobody answered, and tell owners about slow neighbors."""
    now = time.time()
    for u in q("select * from users where checkin_on=1"):
        if not limits(u)["checkin"]:
            continue
        ln = local_now(u)
        day = ln.strftime("%Y-%m-%d")
        h, m = map(int, (u["checkin_time"] or "09:00").split(":"))
        due = ln.replace(hour=h, minute=m, second=0, microsecond=0)
        c = q1("select * from checkins where owner=? and day=?", (u["num"], day))
        if not c and due <= ln < due + datetime.timedelta(minutes=60):
            run("insert into checkins(owner, day, sent) values(?,?,?)", (u["num"], day, now))
            deliver(u["num"], f"☀️ Good morning {first_name(u)}! Daily check-in: reply anything so I know you're OK.", title="Daily check-in")
        elif c and not c["replied"] and not c["alerted"] and now - c["sent"] > (u["checkin_grace"] or 120) * 60:
            run("update checkins set alerted=? where owner=? and day=?", (now, u["num"], day))
            who = alert_list(u)
            home = f" Home: {u['house']}." if u.get("house") else ""
            for r in who:
                deliver(r["num"], f"⚠️ {first_name(u)} hasn't answered their NearMind check-in for {u['checkin_grace']} minutes. "
                                  f"Could you check on them?{home}", title=f"Check on {first_name(u)}")
            if who:
                deliver(u["num"], "I didn't hear back, so I asked " + ", ".join(r["name"] or "a contact" for r in who)
                                  + " to check on you. Reply anything to tell them you're OK.")
    for a in q("select a.*, r.owner from asks a join requests r on r.id=a.req where a.status='waiting' and a.nudged=0 "
               "and r.status='open' and a.sent<?", (now - ASK_TIMEOUT,)):
        run("update asks set nudged=1 where req=? and num=?", (a["req"], a["num"]))
        nb = q1("select name from links where owner=? and num=? and role='neighbor'", (a["owner"], a["num"])) or {}
        deliver(a["owner"], f"⏳ {nb.get('name') or 'Your neighbor'} hasn't replied yet. Reply *MORE* to ask someone else, or *CANCEL*.")


def reminders():
    for r in q("select * from requests where remind_at>0 and remind_at<?", (time.time(),)):
        run("update requests set remind_at=0 where id=?", (r["id"],))
        nb = q1("select name from links where owner=? and num=? and role='neighbor'", (r["owner"], r["chosen"])) or {}
        deliver(r["owner"], f"📦 Friendly reminder: have you given {r['item']} back to {nb.get('name') or 'your neighbor'}? "
                            "Send *THANKS* and I'll pass on a thank-you too.", title="Reminder")


def _loop():
    while True:
        try:
            tick()
            reminders()
            renewals()
        except Exception as e:
            print("tick failed:", repr(e)[:200], flush=True)
        time.sleep(30)


# ---------------------------------------------------------------- payments (Moyasar; optional)
# Moyasar is a Saudi payment company (regulated by the Saudi Central Bank): mada, Apple Pay, STC Pay, Visa/Mastercard.
# Each payment buys one month or one year; NearMind sends a renewal link before it ends, so no card is ever stored.
# Set MOYASAR_SECRET (sk_...) and, optionally, NM_BASE_URL (for renewal links) and MOYASAR_WEBHOOK_TOKEN.
SAR = 3.75                                       # prices are set in US dollars and charged in riyals


def sar(pid):
    return round(PRICES[pid][1] * SAR)           # halalas


def payments_on():
    return bool(os.getenv("MOYASAR_SECRET"))


def moyasar(path, form=None):
    auth = base64.b64encode((os.getenv("MOYASAR_SECRET", "") + ":").encode()).decode()
    req = urllib.request.Request("https://api.moyasar.com/v1/" + path, headers={"Authorization": "Basic " + auth},
                                 data=urllib.parse.urlencode(form).encode() if form else None)
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read())


def set_plan(num, plan, interval):
    """Adds a month or a year. Renewing the same plan early adds on top of what's left; a new plan starts now."""
    u = user(num)
    days = 366 if interval == "year" else 31
    start = u["plan_until"] if plan_of(u) == plan and (u["plan_until"] or 0) > time.time() else time.time()
    run("update users set plan=?, plan_until=?, renew_sent=0 where num=?", (plan, start + days * 86400, u["num"]))


def confirm_invoice(inv_id):
    """Ask Moyasar itself whether an invoice was paid (never trust the browser or the webhook body), then apply it once."""
    mine = q1("select * from invoices where id=?", (str(inv_id),))
    if not mine:
        return None
    if mine["status"] == "paid":
        return mine
    inv = moyasar("invoices/" + urllib.parse.quote(str(inv_id)))
    if inv.get("status") == "paid" and int(inv.get("amount", 0)) == sar(mine["pid"]):
        with _L:
            if q1("select status from invoices where id=?", (mine["id"],))["status"] != "paid":
                run("update invoices set status='paid' where id=?", (mine["id"],))
                plan, _, interval = PRICES[mine["pid"]]
                set_plan(mine["num"], plan, interval)
                deliver(mine["num"], f"🎉 Thank you! NearMind {PLANS[plan]['name']} is active.", push=False)
        return q1("select * from invoices where id=?", (mine["id"],))
    return mine


def renewals():
    base = os.getenv("NM_BASE_URL", "").rstrip("/")
    for u in q("select * from users where plan!='free' and renew_sent=0 and plan_until>? and plan_until<?",
               (time.time(), time.time() + 3 * 86400)):
        run("update users set renew_sent=1 where num=?", (u["num"],))
        end = datetime.datetime.utcfromtimestamp(u["plan_until"]).strftime("%d %b")
        deliver(u["num"], f"⭐ Your NearMind {PLANS[u['plan']]['name']} plan ends on {end}. Renew any time"
                          + (f": {base}/app/?renew=1" if base else " in the NearMind app (Plan tab)."), title="Renew NearMind")


# ---------------------------------------------------------------- the app's API
bp = Blueprint("product", __name__)
_QR = {}


def qr_svg(text):
    if text not in _QR:
        if len(_QR) > 5000:
            _QR.clear()
        import qrcode, qrcode.image.svg
        _QR[text] = qrcode.make(text, image_factory=qrcode.image.svg.SvgPathImage, box_size=8, border=2).to_string(encoding="unicode")
    return _QR[text]


TRIES = {}          # address -> recent sign-in attempts
ALL_TRIES = []      # every attempt, all addresses


def me():
    tok = (request.headers.get("Authorization") or "").removeprefix("Bearer ").strip()
    t = q1("select * from tokens where token=?", (tok,)) if tok else None
    return user(t["num"]) if t else None


def err(msg, code=400):
    return Response(json.dumps({"error": msg}), status=code, mimetype="application/json")


@bp.get("/get")
@bp.get("/download")
def get_page():
    return send_from_directory(HERE / "static" / "app", "get.html", max_age=0)


@bp.get("/app/")
@bp.get("/app")
def app_page():
    return send_from_directory(HERE / "static" / "app", "index.html", max_age=0)


@bp.get("/app/<path:name>")
def app_files(name):
    r = send_from_directory(HERE / "static" / "app", name, max_age=0)
    if name == "sw.js":
        r.headers["Service-Worker-Allowed"] = "/app/"
    return r


@bp.get("/api/app/config")
def config():
    return {"number": Ctx.nm_number, "login_link": wa_link("LOGIN"), "whatsapp_link": wa_link("Hi NearMind"),
            "app_qr": qr_svg(request.host_url.rstrip("/") + "/get"), "plans": PLANS, "prices": PRICES,
            "payments": payments_on(), "sar": {p: sar(p) / 100 for p in PRICES}, "vapid": vapid_public(), "items": ITEMS}


@bp.post("/api/app/verify")
def verify():
    # Limits guessing: 10 tries per address and 300 in total per 10 minutes. remote_addr is the real connection (behind a
    # proxy, configure the proxy to set it); headers like X-Forwarded-For are ignored because anyone can fake them.
    now, ip = time.time(), request.remote_addr or "?"
    if len(TRIES) > 5000:
        TRIES.clear()
    h = TRIES.setdefault(ip, [])
    h[:] = [t for t in h if now - t < 600]
    ALL_TRIES[:] = [t for t in ALL_TRIES if now - t < 600]
    if len(h) >= 10 or len(ALL_TRIES) >= 300:
        return err("Too many tries. Wait 10 minutes.", 429)
    h.append(now)
    ALL_TRIES.append(now)
    code = digits((request.get_json(force=True, silent=True) or {}).get("code"))
    c = q1("select * from codes where code=? and exp>?", (code, time.time()))
    if not c:
        return err("That code is wrong or expired. Send LOGIN on WhatsApp for a new one.")
    run("delete from codes where code=?", (code,))
    tok = secrets.token_urlsafe(32)
    run("insert into tokens values(?,?,?)", (tok, c["num"], time.time()))
    return {"token": tok}


@bp.get("/api/app/me")
def me_get():
    u = me()
    if not u:
        return err("signed out", 401)
    links = invite_links(u)
    qr = {k: qr_svg(v) for k, v in links.items()}
    since = int(request.args.get("since", 0) or 0)
    return {"num": u["num"], "name": u["name"], "house": u["house"], "plan": plan_of(u), "plan_until": u["plan_until"],
            "limits": limits(u), "used": used_this_month(u), "invite": links, "qr": qr, "tutorial": u["tutorial"],
            "checkin": {"on": bool(u["checkin_on"]), "time": u["checkin_time"], "grace": u["checkin_grace"]},
            "neighbors": [{k: n[k] for k in ("num", "name", "house", "items", "quiet")} for n in active_links(u["num"], "neighbor")],
            "family": [{k: n[k] for k in ("num", "name")} for n in active_links(u["num"], "family")],
            "pending": len(q("select 1 from links where owner=? and status='onboarding'", (u["num"],))),
            "inbox": q("select id, who, text, at from inbox where num=? and id>? order by id desc limit 80", (u["num"], since))[::-1]}


@bp.post("/api/app/me")
def me_set():
    u = me()
    if not u:
        return err("signed out", 401)
    d = request.get_json(force=True, silent=True) or {}
    if "name" in d:
        run("update users set name=? where num=?", (str(d["name"])[:40].strip(), u["num"]))
    if "house" in d:
        run("update users set house=? where num=?", (str(d["house"])[:80].strip(), u["num"]))
    if "tutorial" in d:
        run("update users set tutorial=1 where num=?", (u["num"],))
    if "tz" in d and isinstance(d["tz"], int) and -840 <= d["tz"] <= 840:
        run("update users set tz=? where num=?", (d["tz"], u["num"]))
    c = d.get("checkin") or {}
    if "on" in c:
        if c["on"] and not limits(u)["checkin"]:
            return err("The daily check-in is part of Plus and Max.", 402)
        run("update users set checkin_on=? where num=?", (1 if c["on"] else 0, u["num"]))
    if re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", str(c.get("time", ""))):
        run("update users set checkin_time=? where num=?", (c["time"], u["num"]))
    if str(c.get("grace", "")).isdigit() and 15 <= int(c["grace"]) <= 720:
        run("update users set checkin_grace=? where num=?", (int(c["grace"]), u["num"]))
    return {"ok": True}


@bp.post("/api/app/remove")
def remove():
    u = me()
    if not u:
        return err("signed out", 401)
    d = request.get_json(force=True, silent=True) or {}
    role = "family" if d.get("role") == "family" else "neighbor"
    run("update links set status='left' where owner=? and num=? and role=?", (u["num"], digits(d.get("num")), role))
    return {"ok": True}


@bp.post("/api/app/ask")
def app_ask():
    u = me()
    if not u:
        return err("signed out", 401)
    text = str((request.get_json(force=True, silent=True) or {}).get("text", "")).strip()[:600]
    if not text:
        return err("empty message")
    handle(u["num"], text, from_app=True)
    return {"ok": True}


@bp.post("/api/app/push")
def push_sub():
    u = me()
    if not u:
        return err("signed out", 401)
    sub = (request.get_json(force=True, silent=True) or {}).get("subscription") or {}
    if not str(sub.get("endpoint", "")).startswith("https://"):
        return err("bad subscription")
    run("insert or replace into subs values(?,?,?)", (sub["endpoint"], u["num"], json.dumps(sub)))
    return {"ok": True}


@bp.post("/api/app/logout")
def logout():
    tok = (request.headers.get("Authorization") or "").removeprefix("Bearer ").strip()
    run("delete from tokens where token=?", (tok,))
    return {"ok": True}


@bp.post("/api/app/delete")
def delete_account():
    u = me()
    if not u:
        return err("signed out", 401)
    n = u["num"]
    for t in ("tokens", "subs", "inbox", "codes"):
        run(f"delete from {t} where num=?", (n,))
    run("delete from links where owner=? or num=?", (n, n))
    run("delete from checkins where owner=?", (n,))
    run("delete from asks where num=? or req in (select id from requests where owner=?)", (n, n))
    run("delete from requests where owner=?", (n,))
    run("delete from users where num=?", (n,))
    return {"ok": True}


@bp.post("/api/app/checkout")
def checkout():
    u = me()
    if not u:
        return err("signed out", 401)
    pid = (request.get_json(force=True, silent=True) or {}).get("price")
    if pid not in PRICES:
        return err("unknown plan")
    plan, cents, interval = PRICES[pid]
    if not payments_on():
        if os.getenv("NM_DEV_PLANS") == "1":            # local testing only: switch plans without paying
            set_plan(u["num"], plan, interval)
            return {"ok": True}
        return err("Payments aren't switched on yet.", 503)
    base = request.host_url.rstrip("/")
    inv = moyasar("invoices", {"amount": sar(pid), "currency": "SAR",
                               "description": f"NearMind {PLANS[plan]['name']}, 1 {interval}",
                               "success_url": base + "/app/?paid=1", "back_url": base + "/app/",
                               "callback_url": base + "/api/app/moyasar", "metadata[num]": u["num"], "metadata[price]": pid})
    run("insert into invoices(id, num, pid, created) values(?,?,?,?)", (str(inv["id"]), u["num"], pid, time.time()))
    return {"url": inv["url"], "id": inv["id"]}


@bp.post("/api/app/confirm")
def confirm():
    """The app calls this after Moyasar sends the person back, so the plan switches on at once."""
    u = me()
    if not u:
        return err("signed out", 401)
    done = []
    for inv in q("select id from invoices where num=? and status!='paid' and created>?", (u["num"], time.time() - 86400)):
        try:
            r = confirm_invoice(inv["id"])
            if r and r["status"] == "paid":
                done.append(r["pid"])
        except Exception as e:
            print("confirm failed:", repr(e)[:160], flush=True)
    return {"paid": done, "plan": plan_of(user(u["num"]))}


@bp.post("/api/app/moyasar")
def moyasar_hook():
    d = request.get_json(force=True, silent=True) or {}
    want = os.getenv("MOYASAR_WEBHOOK_TOKEN", "")
    if want and not hmac.compare_digest(str(d.get("secret_token", "")), want):
        return err("bad token", 403)
    data = d.get("data") or d
    inv = data.get("invoice_id") or data.get("id")
    if inv:
        try:
            confirm_invoice(inv)                        # re-checked with Moyasar's API: a forged call changes nothing
        except Exception as e:
            print("moyasar hook failed:", repr(e)[:160], flush=True)
    return {"ok": True}


def start(send, chat, nm_number):
    Ctx.send, Ctx.chat, Ctx.nm_number = send, chat, digits(nm_number)
    threading.Thread(target=_loop, daemon=True).start()
    return bp
