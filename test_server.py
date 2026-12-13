"""The server's WhatsApp wiring against a FAKE Meta and a FAKE bridge. No real message is sent, no model is called."""
import hashlib, hmac, json, os, sys, tempfile, threading, time
from http.server import BaseHTTPRequestHandler, HTTPServer

SENT = []


class Fake(BaseHTTPRequestHandler):
    def do_POST(self):
        SENT.append((self.path, json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
        self.send_response(200); self.send_header("content-type", "application/json"); self.end_headers()
        self.wfile.write(b'{"ok": true}')

    def log_message(self, *a):
        pass


srv = HTTPServer(("127.0.0.1", 0), Fake)
threading.Thread(target=srv.serve_forever, daemon=True).start()
os.environ.update(META_GRAPH_URL=f"http://127.0.0.1:{srv.server_port}/v22.0", BRIDGE_URL=f"http://127.0.0.1:{srv.server_port}",
                  META_TOKEN="t", META_PHONE_ID="123", META_APP_SECRET="shh", META_VERIFY="v", META_TEMPLATE="nearmind_alert",
                  NM_DB=os.path.join(tempfile.mkdtemp(), "t.db"), NM_TRANSPORT="cloud", OPENAI_API_KEY="")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import server as S
import product as P

c = S.app.test_client()
wait = lambda f: next((True for _ in range(60) if f() or time.sleep(0.2)), False)

# Meta handshake and signatures
assert c.get("/api/wa/cloud?hub.mode=subscribe&hub.verify_token=v&hub.challenge=42").data == b"42"
assert c.get("/api/wa/cloud?hub.mode=subscribe&hub.verify_token=x&hub.challenge=42").status_code == 403
raw = json.dumps({"entry": [{"changes": [{"value": {"messages": [{"from": "966511111111", "text": {"body": "hi"}}]}}]}]}).encode()
assert c.post("/api/wa/cloud", data=raw, headers={"X-Hub-Signature-256": "sha256=bad"}).status_code == 403
sig = "sha256=" + hmac.new(b"shh", raw, hashlib.sha256).hexdigest()
assert c.post("/api/wa/cloud", data=raw, headers={"X-Hub-Signature-256": sig, "content-type": "application/json"}).status_code == 200
# a new person gets the welcome as plain text (they just wrote, so it's inside the 24-hour window)
assert wait(lambda: any(b.get("to") == "966511111111" and b.get("type") == "text" and "NearMind" in b["text"]["body"] for _, b in SENT))
# outside the 24-hour window the approved template is used, with no line breaks in the parameter
SENT.clear()
P.run("update users set last_in=0 where num=?", ("966511111111",))
P.deliver("966511111111", "line one\nline two", push=False)
assert wait(lambda: SENT)
body = SENT[0][1]
assert body["type"] == "template" and body["template"]["name"] == "nearmind_alert"
assert body["template"]["components"][0]["parameters"][0]["text"] == "line one · line two"

# normal WhatsApp through the bridge
S.TRANSPORT = "bridge"
SENT.clear()
assert S.send("966522222222", "hello") and SENT[0] == ("/send", {"text": "hello", "to": "966522222222"})
assert c.post("/api/wa/incoming", json={"from": "966533333333", "text": "hi"}, headers={"X-Forwarded-For": "1.2.3.4"}).status_code == 403
assert c.post("/api/wa/incoming", json={"from": "966533333333", "text": "hi"}).status_code == 200
assert wait(lambda: P.user("966533333333", create=False))

assert c.get("/").headers["Location"].endswith("/get")
assert c.get("/api/health").get_json()["transport"] == "bridge"
print("server: all checks passed")
