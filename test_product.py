"""NearMind for everyone: the whole flow with a fake WhatsApp and a fake model. No real message is sent."""
import json, os, sys, tempfile, time
os.environ["NM_DB"] = os.path.join(tempfile.mkdtemp(), "t.db")
os.environ["NM_DEV_PLANS"] = "1"
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import product as P

OUT = []                                    # (to, text)
P.Ctx.send = lambda n, t, fresh: OUT.append((n, t)) or True
P.Ctx.nm_number = "966500000000"


def fake_llm(msgs, json_mode=False, effort=None, model=None):
    s = msgs[0]["content"]
    if s.startswith("Translate"):
        return "عربي: " + msgs[1]["content"]
    if "Pick 1-3" in s and "I need help" in msgs[1]["content"].split("Request from")[-1]:
        return json.dumps({"picks": [], "clarify": "What do you need help with?"})
    if "Pick 1-3" in s and "ladder" in msgs[1]["content"].split("Request from")[-1]:
        return json.dumps({"item": "ladder", "picks": [0], "ask": "Hi {name}, can Sami borrow a ladder?", "owner_reply": "Asked Khalid.", "borrow": True})
    if "Pick 1-3" in s:
        return json.dumps({"item": "panadol", "urgency": "high", "picks": [0, 1], "ask": "Hi {name}, Sami is sick. Can you bring Panadol?",
                           "owner_reply": "I asked Khalid and Noura privately."})
    reply = msgs[1]["content"].split("Reply:")[-1].lower()
    return json.dumps({"answer": "unclear" if "?" in reply else ("no" if "sorry" in reply else "yes"), "note": reply.strip()[:40]})


P.Ctx.chat = fake_llm
A, KHALID, NOURA, DAD = "966511111111", "966522222222", "966533333333", "966544444444"
said = lambda n: [t for to, t in OUT if to == n]


def msg(n, t):
    P._route(n, t, False)                    # synchronous for the test


msg(A, "hi")
assert "Add neighbors" in said(A)[-1]
inv = P.user(A)["invite"]
# neighbor joins in 3 steps
msg(KHALID, f"JOIN {inv}")
msg(KHALID, "Khalid, house 12")
msg(KHALID, "1 4 and a ladder")
msg(KHALID, "any")
nb = P.active_links(A, "neighbor")[0]
assert nb["name"] == "Khalid" and nb["house"] == "house 12" and "Medicine" in nb["items"] and "Car rides" in nb["items"] and "ladder" in nb["items"], nb
assert "joined your circle" in said(A)[-1]
msg(NOURA, f"join {inv}"); msg(NOURA, "Noura - apt 14"); msg(NOURA, "5"); msg(NOURA, "22-8")
assert len(P.active_links(A, "neighbor")) == 2
# family needs Plus
msg(DAD, f"FAMILY {inv}")
assert "full" in said(DAD)[-1] and not P.active_links(A, "family")
# a request
msg(A, "I have a fever, can someone bring Panadol?")
assert "Khalid and Noura" in said(A)[-1]
assert "Sami is sick" in said(KHALID)[-1] and "Hi Noura" in said(NOURA)[-1]
msg(NOURA, "sorry I don't want to catch it")
assert "can't help" in said(A)[-1]
msg(KHALID, "yes coming in 10 min")
assert "Reply *1*" in said(A)[-1]
msg(A, "7")                                    # not one of the offers: asked again, not a new request
assert "to choose" in said(A)[-1] and P.q1("select count(*) n from requests")["n"] == 1
msg(A, "1")
assert "says yes please" in said(KHALID)[-1] and "is helping" in said(A)[-1]
assert P.q1("select status from requests")["status"] == "done"
assert "helped 1 of 1" not in "" and P.active_links(A, "neighbor")[0]["helped"] == 1
# THANKS goes to whoever helped
msg(A, "thanks")
assert "says thank you" in said(KHALID)[-1]
# vague request -> one clarifying question, nobody asked, not counted
before = len(said(KHALID))
msg(A, "I need help")
assert said(A)[-1] == "What do you need help with?" and len(said(KHALID)) == before
# a neighbor's question is relayed both ways; a borrowed item gets a return reminder
msg(A, "can I borrow a ladder?")
msg(KHALID, "which room is it for?")
assert "Reply here and I'll pass it on" in said(A)[-1]
msg(A, "the kitchen")
assert said(KHALID)[-1].endswith("the kitchen") and said(A)[-1] == "Passed on ✅"
msg(KHALID, "ok coming")
msg(A, "1")
P.run("update requests set remind_at=1 where remind_at>0")
P.reminders()
assert "given ladder back" in said(A)[-1]
# Arabic speakers get NearMind in Arabic; Arabic command words work
msg(NOURA, "مرحبا")
assert said(NOURA)[-1].startswith("عربي")
# monthly limit (free = 30)
for i in range(29 - P.used_this_month(P.user(A)) + 1):
    P.run("insert into requests(owner, text, item, created, month, status) values(?,?,?,?,?,'done')", (A, "x", "x", 0, P.local_now(P.user(A)).strftime("%Y-%m")))
msg(A, "anyone have a ladder?")
assert "used all 30" in said(A)[-1]
# upgrade -> family + check-in
P.set_plan(A, "plus", "month")
msg(DAD, f"FAMILY {inv}"); msg(DAD, "Faisal")
assert P.active_links(A, "family")[0]["name"] == "Faisal"
u = P.user(A)
now = P.local_now(u)
P.run("update users set checkin_on=1, checkin_time=?, checkin_grace=15 where num=?", (now.strftime("%H:%M"), A))
P.tick()
assert "Daily check-in" in said(A)[-1]
P.run("update checkins set sent=sent-3600")
P.tick()
assert "check on them" in said(DAD)[-1] and "asked Faisal" in said(A)[-1]
msg(A, "I'm ok!")
assert "replied to their check-in" in said(DAD)[-1]
# stop
msg(NOURA, "STOP")
assert len(P.active_links(A, "neighbor")) == 1
# login code -> token
msg(A, "LOGIN")
code = said(A)[-1].split("*")[1]
from flask import Flask
app = Flask(__name__); app.register_blueprint(P.bp)
c = app.test_client()
tok = c.post("/api/app/verify", json={"code": code}).get_json()["token"]
h = {"Authorization": "Bearer " + tok}
me = c.get("/api/app/me", headers=h).get_json()
assert me["plan"] == "plus" and len(me["neighbors"]) == 1 and me["qr"]["neighbor"].startswith("<") and me["inbox"]
assert c.post("/api/app/verify", json={"code": code}).status_code == 400            # codes are single-use
assert c.get("/api/app/me").status_code == 401
assert c.post("/api/app/checkout", json={"price": "max_year"}, headers=h).get_json()["ok"]
assert c.get("/api/app/me", headers=h).get_json()["limits"]["neighbors"] is None
assert c.get("/app/").status_code == 200 and c.get("/app/sw.js").status_code == 200
# Moyasar: checkout creates an invoice; the plan switches on only when Moyasar's own API says it's paid
os.environ["MOYASAR_SECRET"] = "sk_test"
STATE = {"status": "initiated"}
P.moyasar = lambda path, form=None: ({"id": "inv1", "url": "https://checkout.moyasar.com/inv1"} if form
                                     else {"id": "inv1", "status": STATE["status"], "amount": 3746})
P.run("update users set plan='free', plan_until=0 where num=?", (A,))
r = c.post("/api/app/checkout", json={"price": "plus_year"}, headers=h).get_json()
assert r["url"].endswith("inv1") and P.q1("select * from invoices")["pid"] == "plus_year"
assert c.post("/api/app/moyasar", json={"data": {"invoice_id": "inv1"}}).status_code == 200 and P.plan_of(P.user(A)) == "free"
STATE["status"] = "paid"
assert c.post("/api/app/confirm", headers=h).get_json()["plan"] == "plus"
until = P.user(A)["plan_until"]
c.post("/api/app/moyasar", json={"data": {"invoice_id": "inv1"}})          # a repeat never adds a second year
assert P.user(A)["plan_until"] == until and until > time.time() + 360 * 86400
P.run("update users set plan_until=? where num=?", (time.time() + 86400, A))
P.renewals()
assert "plan ends on" in said(A)[-1]
del os.environ["MOYASAR_SECRET"]
assert c.post("/api/app/delete", headers=h).get_json()["ok"] and not P.user(A, create=False)
print("product: all checks passed")
