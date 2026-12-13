"""NearMind server: the WhatsApp agent and the NearMind app.

WhatsApp works two ways (NM_TRANSPORT in .env):
  bridge  normal WhatsApp: bridge/nearmind-bridge.js links to NearMind's number as a linked device
  cloud   WhatsApp Business Cloud API: Meta calls the webhook /api/wa/cloud
Everything else (accounts, plans, neighbors, requests, check-ins, push, payments, /app) is in product.py.
"""
import hashlib
import hmac
import json
import os
import queue
import re
import threading
import time
import urllib.request
from pathlib import Path

from dotenv import load_dotenv
from flask import Flask, Response, redirect, request
from openai import OpenAI

HERE = Path(__file__).parent
load_dotenv(HERE / ".env")

MODEL = os.getenv("NM_MODEL", "gpt-6-luna")
EFFORT = os.getenv("NM_EFFORT", "high")
TRANSPORT = os.getenv("NM_TRANSPORT", "bridge")
BRIDGE = os.getenv("BRIDGE_URL", "http://127.0.0.1:5216")
GRAPH = os.getenv("META_GRAPH_URL", "https://graph.facebook.com/v22.0")

app = Flask(__name__)
_client = None


# ---------- the model ----------
def chat(messages, json_mode=False, model=None, effort=None):
    global _client
    if _client is None:
        if not os.getenv("OPENAI_API_KEY"):
            raise RuntimeError("Set OPENAI_API_KEY in .env")
        _client = OpenAI(timeout=60)
    kw = dict(model=model or MODEL, messages=messages, reasoning_effort=effort or EFFORT)
    if json_mode:
        kw["response_format"] = {"type": "json_object"}
    try:
        r = _client.chat.completions.create(**kw)
    except Exception as e:
        if "reasoning_effort" not in str(e):
            raise
        kw.pop("reasoning_effort")                 # a model without reasoning settings
        r = _client.chat.completions.create(**kw)
    return (r.choices[0].message.content or "").strip()


# ---------- sending on WhatsApp ----------
def bridge(path, data=None, timeout=5):
    req = urllib.request.Request(BRIDGE + path, data=json.dumps(data).encode() if data is not None else None,
                                 headers={"content-type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def cloud_ready():
    return bool(os.getenv("META_TOKEN") and os.getenv("META_PHONE_ID"))


def graph_post(body):
    req = urllib.request.Request(f"{GRAPH}/{os.getenv('META_PHONE_ID')}/messages", data=json.dumps(body).encode(),
                                 headers={"Authorization": "Bearer " + os.getenv("META_TOKEN", ""), "content-type": "application/json"})
    urllib.request.urlopen(req, timeout=15).read()


CQ = queue.Queue()


def _cloud_worker():
    """One message at a time, at a human pace, in the order they were sent."""
    while True:
        body = CQ.get()
        try:
            time.sleep(min(4.5, 1.2 + len(json.dumps(body)) * 0.015))
            graph_post(body)
        except Exception as e:
            detail = e.read().decode("utf-8", "replace") if hasattr(e, "read") else str(e)
            print("cloud send failed:", detail[:300], flush=True)
        time.sleep(1.0)


threading.Thread(target=_cloud_worker, daemon=True).start()


def send(num, text, fresh=True):
    """product.py calls this for every WhatsApp message. fresh = the person wrote to NearMind in the last 24 hours."""
    if TRANSPORT == "cloud":
        if not cloud_ready():
            return False
        tpl = os.getenv("META_TEMPLATE")
        if fresh or not tpl:                       # inside WhatsApp's 24-hour window: plain text
            CQ.put({"messaging_product": "whatsapp", "to": num, "type": "text", "text": {"body": text[:4000]}})
        else:                                      # outside it, Meta only allows an approved template
            CQ.put({"messaging_product": "whatsapp", "to": num, "type": "template", "template": {
                "name": tpl, "language": {"code": os.getenv("META_TEMPLATE_LANG", "en")},
                "components": [{"type": "body", "parameters": [{"type": "text", "text": re.sub(r"\s*\n+\s*", " · ", text)[:1000]}]}]}})
        return True
    try:                                           # normal WhatsApp: the bridge only sends to people who wrote first
        return bool(bridge("/send", {"text": text, "to": num}).get("ok"))
    except Exception as e:
        print("bridge send failed:", str(e)[:160], flush=True)
        return False


import product                                     # noqa: E402  (needs send and chat above)

app.register_blueprint(product.start(send, chat, os.getenv("NM_WA_NUMBER") or os.getenv("WA_PHONE", "")))


# ---------- receiving ----------
def local_only():
    return request.remote_addr in ("127.0.0.1", "::1") and not request.headers.get("X-Forwarded-For")


@app.post("/api/wa/incoming")
def bridge_incoming():
    """Messages from the bridge (same machine only)."""
    if not local_only():
        return Response("forbidden", status=403)
    d = request.get_json(force=True, silent=True) or {}
    product.handle(d.get("from"), str(d.get("text", "")))
    return {"ok": True}


@app.get("/api/wa/cloud")
def cloud_verify():
    """Meta's webhook handshake."""
    if request.args.get("hub.mode") == "subscribe" and os.getenv("META_VERIFY") and \
            hmac.compare_digest(request.args.get("hub.verify_token", ""), os.getenv("META_VERIFY")):
        return Response(request.args.get("hub.challenge", ""), mimetype="text/plain")
    return Response("forbidden", status=403)


@app.post("/api/wa/cloud")
def cloud_incoming():
    secret = os.getenv("META_APP_SECRET", "")
    if not secret:
        return Response("webhook not configured", status=503)
    want = "sha256=" + hmac.new(secret.encode(), request.get_data(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(request.headers.get("X-Hub-Signature-256", ""), want):
        return Response("bad signature", status=403)
    d = request.get_json(force=True, silent=True) or {}
    for entry in d.get("entry", []):
        for ch in entry.get("changes", []):
            for m in (ch.get("value") or {}).get("messages", []) or []:
                text = ((m.get("text") or {}).get("body") or (m.get("button") or {}).get("text") or "").strip()
                if m.get("from") and text:
                    product.handle(m["from"], text)
    return {"ok": True}


# ---------- status ----------
@app.get("/api/health")
def health():
    return {"ok": True, "model": MODEL, "effort": EFFORT, "transport": TRANSPORT,
            "llm": bool(os.getenv("OPENAI_API_KEY")), "cloud": cloud_ready(), "payments": product.payments_on()}


@app.get("/api/wa/status")
def wa_status():
    """The bridge's state and, while linking, its pairing code (same machine only)."""
    if not local_only():
        return Response("forbidden", status=403)
    try:
        return bridge("/status", timeout=2)
    except Exception:
        return {"state": "bridge_off"}


@app.get("/")
def home():
    return redirect("/get")


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=int(os.getenv("PORT", "5215")), threaded=True)
