"""Parent Gate UI: a loopback-only review page. Local demo, not parent identity authentication."""
import hmac
import html
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import re
import secrets
import signal
import threading
from urllib.parse import parse_qs, urlsplit

from kidscast import cli

COOKIE = "kidscast_gate"
OPERATOR = "local-parent-gate-UI-demo-not-authenticated"
MAX_BODY = 16384
RANGE = re.compile(r"bytes=(\d*)-(\d*)\Z")


class Response:
    def __init__(self, status, body=b"", content_type="text/plain; charset=utf-8", headers=None):
        self.status, self.body = status, body if isinstance(body, bytes) else body.encode()
        self.headers = {"Content-Type": content_type, "Cache-Control": "no-store",
                        "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer",
                        "X-Frame-Options": "DENY", **(headers or {})}


def as_json(status, value):
    return Response(status, json.dumps(value), "application/json")


class GateApp:
    """Pure request handling, so tests need no sockets. One app serves one episode."""

    def __init__(self, root, episode_id, port, token=None, csrf=None):
        self.root, self.episode_id, self.port = root, episode_id, port
        self.path = cli.episode_path(root, episode_id)
        cli.check_regular(self.path / "script.json")
        self.token = token or secrets.token_hex(16)      # 128 bits, shown only in the launching terminal
        self.csrf = csrf or secrets.token_hex(16)        # separate secret, embedded in the page for POSTs
        self.lock = threading.Lock()

    # -- checks ---------------------------------------------------------------------------------
    def hosts(self):
        return {"127.0.0.1", "localhost", f"127.0.0.1:{self.port}", f"localhost:{self.port}"}

    def token_ok(self, query, headers):
        offered = query.get("t", [""])[0]
        if not offered:
            cookie = SimpleCookie()
            try:
                cookie.load(headers.get("Cookie", ""))
            except Exception:
                return False
            offered = cookie[COOKIE].value if COOKIE in cookie else ""
        return hmac.compare_digest(offered.encode(), self.token.encode())

    def log(self, entry):
        log = self.path / "review-log.jsonl"
        if log.is_symlink():
            raise ValueError("Unsafe review log.")
        fd = os.open(log, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        with os.fdopen(fd, "a") as handle:
            handle.write(json.dumps({"at": cli.stamp(), **entry}, ensure_ascii=False) + "\n")
            handle.flush()
            os.fsync(handle.fileno())

    def refuse(self, status, action, why, digest=None):
        self.log({"action": action, "outcome": "refused", "why": why, "digest_presented": digest})
        return as_json(status, {"status": "refused", "why": why})

    # -- routing --------------------------------------------------------------------------------
    def handle(self, method, target, headers, body=b""):
        if headers.get("Host", "") not in self.hosts():
            return Response(403, "Forbidden: unexpected Host header.")
        url = urlsplit(target)
        query = parse_qs(url.query)
        if not self.token_ok(query, headers):
            return Response(403, "Forbidden: open the URL printed in the reviewer's terminal.")
        if method == "GET" and url.path == "/":
            extra = {"Set-Cookie": f"{COOKIE}={self.token}; HttpOnly; SameSite=Strict; Path=/"}
            nonce = secrets.token_hex(12)
            page = Response(200, self.page(nonce), "text/html; charset=utf-8", extra)
            page.headers["Content-Security-Policy"] = (
                f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; media-src 'self'; "
                "connect-src 'self'; img-src 'self'; form-action 'none'; frame-ancestors 'none'; base-uri 'none'")
            return page
        if method == "GET" and url.path == "/video":
            return self.video(headers)
        if method == "GET" and url.path == "/status":
            return as_json(200, self.status())
        if method == "POST" and url.path in ("/decision", "/export"):
            action = url.path[1:]
            if not hmac.compare_digest(headers.get("X-CSRF-Token", "").encode(), self.csrf.encode()):
                return self.refuse(403, action, "missing or wrong CSRF token")
            if headers.get("Origin", "") not in {f"http://{h}" for h in self.hosts() if ":" in h}:
                return self.refuse(403, action, "cross-origin or missing Origin")
            if not headers.get("Content-Type", "").startswith("application/json") or len(body) > MAX_BODY:
                return self.refuse(400, action, "JSON body up to 16 KB required")
            with self.lock:
                return self.decision(body) if action == "decision" else self.export()
        return Response(404, "Not found.")

    # -- handlers -------------------------------------------------------------------------------
    def status(self):
        decision = {}
        try:
            cli.check_regular(self.path / "approval.json")
            decision = json.loads((self.path / "approval.json").read_text())
        except (ValueError, OSError, json.JSONDecodeError):
            pass
        try:
            cli.approved(self.root, self.episode_id)
            export_allowed = True
        except (ValueError, OSError, json.JSONDecodeError):
            export_allowed = False
        return {"decision": decision.get("decision", "none"), "export_allowed": export_allowed,
                "video_present": (self.path / "episode.mp4").is_file()}

    def video(self, headers):
        file = self.path / "episode.mp4"
        try:
            cli.check_regular(file)
        except ValueError:
            return Response(404, "No episode video yet. Run frames and edit first.")
        data = file.read_bytes()
        size = len(data)
        match = RANGE.match(headers.get("Range", ""))
        if not match or match.groups() == ("", ""):
            return Response(200, data, "video/mp4", {"Accept-Ranges": "bytes"})
        first, last = match.groups()
        if first:
            start, end = int(first), min(int(last) if last else size - 1, size - 1)
        else:
            start, end = max(size - int(last), 0), size - 1
        if start > end or start >= size:
            return Response(416, b"", "video/mp4", {"Content-Range": f"bytes */{size}"})
        return Response(206, data[start:end + 1], "video/mp4",
                        {"Accept-Ranges": "bytes", "Content-Range": f"bytes {start}-{end}/{size}"})

    def decision(self, body):
        try:
            request = json.loads(body)
            assert isinstance(request, dict)
        except (ValueError, AssertionError):
            return self.refuse(400, "decision", "malformed JSON")
        decision, reason = request.get("decision"), request.get("reason")
        digest, checks = request.get("content_digest"), request.get("checks", [])
        if decision not in ("approved", "rejected"):
            return self.refuse(400, "decision", "decision must be approved or rejected", digest)
        if not isinstance(reason, str) or not reason.strip() or len(reason) > 1000 \
                or not all(ch.isprintable() or ch in "\n\t" for ch in reason):
            return self.refuse(400, "decision", "a review reason (1-1000 characters) is required", digest)
        try:
            current = cli.content_hash(self.path)
        except ValueError as exc:
            return self.refuse(409, "decision", str(exc), digest)
        if not isinstance(digest, str) or not hmac.compare_digest(digest.encode(), current.encode()):
            return self.refuse(409, "decision", "content changed since the page loaded; reload and review again", digest)
        if decision == "approved":
            if not (self.path / "episode.mp4").is_file():
                return self.refuse(409, "decision", "approval needs the assembled episode video", digest)
            required = self.validation().get("human_checks_required", [])
            if not isinstance(checks, list) or sorted(set(map(str, checks))) != sorted(required):
                return self.refuse(400, "decision", "every human check must be confirmed before approval", digest)
        try:
            recorded = cli.record_decision(self.root, self.episode_id, decision, reason, operator=OPERATOR)
        except (ValueError, OSError) as exc:
            return self.refuse(409, "decision", str(exc), digest)
        self.log({"action": "decision", "outcome": "accepted", "decision": decision, "reason": reason.strip(),
                  "checks_confirmed": checks if decision == "approved" else [], "digest_presented": digest,
                  "content_sha256": recorded, "operator": OPERATOR})
        return as_json(200, {"status": "recorded", "decision": decision})

    def export(self):
        try:
            target = cli.export_episode(self.root, self.episode_id)
        except (ValueError, OSError, json.JSONDecodeError) as exc:
            self.log({"action": "export", "outcome": "refused", "why": str(exc)})
            return as_json(409, {"status": "blocked", "why": str(exc)})
        self.log({"action": "export", "outcome": "accepted", "target": str(target)})
        return as_json(200, {"status": "exported", "path": str(target)})

    # -- page -----------------------------------------------------------------------------------
    def validation(self):
        try:
            cli.check_regular(self.path / "validation.json")
            return json.loads((self.path / "validation.json").read_text())
        except (ValueError, OSError, json.JSONDecodeError):
            return {}

    def recent_log(self, limit=8):
        log = self.path / "review-log.jsonl"
        if not log.is_file() or log.is_symlink():
            return []
        return [json.loads(line) for line in log.read_text().splitlines()[-limit:] if line.strip()]

    def page(self, nonce):
        e = html.escape
        script = json.loads((self.path / "script.json").read_text())
        validation = self.validation()
        try:
            digest = cli.content_hash(self.path)
        except ValueError as exc:
            digest = ""
            missing = str(exc)
        else:
            missing = ""
        timing = {}
        if (self.path / "timing.json").is_file():
            timing = json.loads((self.path / "timing.json").read_text())
        has_video = (self.path / "episode.mp4").is_file() and not (self.path / "episode.mp4").is_symlink()
        rows = "".join(f"<tr><td>{n + 1}</td><td>{e(l['speaker'])}</td><td>{e(l['section'])}</td>"
                       f"<td>{e(l['text'])}</td></tr>" for n, l in enumerate(script["lines"]))
        sources = "".join(f"<li>{e(s.get('title', ''))}<br><code>{e(s.get('url', ''))}</code></li>"
                          for s in script.get("sources", []))
        checks = "".join(f'<label><input type="checkbox" class="check" value="{e(c)}"> {e(c)}</label>'
                         for c in validation.get("human_checks_required", []))
        log = "".join(f"<li><code>{e(x.get('at', ''))}</code> {e(x.get('action', ''))}: {e(x.get('outcome', ''))}"
                      f" {e(x.get('decision', '') or '')} {e(x.get('why', '') or x.get('reason', '') or '')}</li>"
                      for x in reversed(self.recent_log())) or "<li>No review activity yet.</li>"
        video = ('<video id="episode" controls preload="metadata" width="640" src="/video"></video>'
                 '<p class="hint">Captions are burned into the picture; the file also carries a caption track.</p>'
                 if has_video else '<p class="banner">Video not available yet: run <code>frames</code> and '
                 '<code>edit</code> for this episode, then reload. Approval needs the video.</p>')
        duration = f"{timing.get('duration_seconds', 0):.1f} s" if timing else "not rendered"
        return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>KidsCast parent review</title>
<style nonce="{nonce}">
body{{font-family:-apple-system,Helvetica,Arial,sans-serif;max-width:980px;margin:24px auto;padding:0 16px;
background:#1b1636;color:#f4f0ff}} h1{{color:#ffc45c}} h2{{color:#c8aaff;margin-top:28px}}
.banner{{background:#3a2c66;border-left:6px solid #ffc45c;padding:10px 14px}} .hint{{color:#bdb3dc;font-size:14px}}
table{{border-collapse:collapse;width:100%}} td{{border-top:1px solid #3a3260;padding:6px;vertical-align:top}}
label{{display:block;margin:4px 0}} textarea{{width:100%;height:70px}} code{{color:#dfff78}}
button{{font-size:16px;padding:8px 18px;margin:6px 8px 0 0;border-radius:8px;border:0;cursor:pointer}}
button:disabled{{opacity:.4;cursor:not-allowed}} #approve{{background:#9be27a}} #reject{{background:#ff9b9b}}
#export{{background:#c8aaff}} #result{{font-weight:bold;margin-top:10px}}
</style></head><body>
<h1>KidsCast parent review</h1>
<p class="banner">Private review for the adult who launched this page from a terminal. Local demo only:
it does not verify parent identity. Nothing reaches the child folder until an approval for this exact content
is recorded and export is run.</p>
<p><b>{e(script.get('title', ''))}</b> — “{e(script.get('question', ''))}” · {e(script.get('kind', ''))} ·
{duration}<br><span class="hint">{e(script.get('provenance', ''))}</span></p>
{video}
<h2>Script</h2><table>{rows}</table>
<h2>Sources</h2><ul>{sources}</ul>
<h2>Structural validation</h2>
<p>{e(str(validation.get('structural_validation', 'missing')))} · {e(str(validation.get('words', '?')))} words.
Structural validation is not a science or safety check.</p>
<h2>Your checks</h2><div id="checks">{checks}</div>
<h2>Decision</h2>
<p class="hint">Content digest shown to you: <code id="digest">{e(digest)}</code> {e(missing)}</p>
<textarea id="reason" maxlength="1000" placeholder="Review note (required)"></textarea><br>
<button id="approve" disabled>Approve</button><button id="reject">Reject</button>
<p class="hint">Approve unlocks after the video plays to the end and every check is ticked (a reminder, not a
security control).</p>
<h2>Export</h2>
<p id="state" class="hint">Checking status…</p><button id="export" disabled>Export approved episode</button>
<div id="result"></div>
<h2>Recent review log</h2><ul>{log}</ul>
<script nonce="{nonce}">
const CSRF = {json.dumps(self.csrf)};
let watched = false;
const $ = (id) => document.getElementById(id);
const checks = () => Array.from(document.querySelectorAll('.check'));
function refreshButtons() {{
  const ticked = checks().length > 0 && checks().every((c) => c.checked);
  $('approve').disabled = !(watched && ticked && $('reason').value.trim() && {json.dumps(has_video)});
}}
async function refreshStatus() {{
  const s = await (await fetch('/status', {{credentials: 'same-origin'}})).json();
  $('state').textContent = 'Current decision: ' + s.decision + '. Export ' +
    (s.export_allowed ? 'allowed for this exact content.' : 'blocked until a current approval exists.');
  $('export').disabled = !s.export_allowed;
}}
async function post(path, body) {{
  const r = await fetch(path, {{method: 'POST', credentials: 'same-origin',
    headers: {{'Content-Type': 'application/json', 'X-CSRF-Token': CSRF}}, body: JSON.stringify(body)}});
  const data = await r.json();
  $('result').textContent = (r.ok ? 'Done: ' : 'Not done: ') + (data.decision || data.path || data.why || data.status);
  await refreshStatus();
}}
function decide(decision) {{
  const reason = $('reason').value.trim();
  if (!reason) {{ $('result').textContent = 'Please write a review note first.'; return; }}
  post('/decision', {{decision, reason, content_digest: $('digest').textContent,
    checks: decision === 'approved' ? checks().filter((c) => c.checked).map((c) => c.value) : []}});
}}
const video = $('episode');
if (video) video.addEventListener('ended', () => {{ watched = true; refreshButtons(); }});
checks().forEach((c) => c.addEventListener('change', refreshButtons));
$('reason').addEventListener('input', refreshButtons);
$('approve').addEventListener('click', () => decide('approved'));
$('reject').addEventListener('click', () => decide('rejected'));
$('export').addEventListener('click', () => post('/export', {{}}));
refreshStatus();
</script></body></html>"""


def make_handler(app):
    class Handler(BaseHTTPRequestHandler):
        server_version = "KidsCastGate"
        sys_version = ""

        def respond(self, method):
            length = int(self.headers.get("Content-Length") or 0)
            if length > MAX_BODY:
                response = Response(413, "Body too large.")
            else:
                body = self.rfile.read(length) if length else b""
                try:
                    response = app.handle(method, self.path, self.headers, body)
                except Exception as exc:  # never leak a traceback to the browser
                    response = Response(500, "Gate error: " + type(exc).__name__)
            self.send_response(response.status)
            for key, value in response.headers.items():
                self.send_header(key, value)
            self.send_header("Content-Length", str(len(response.body)))
            self.end_headers()
            if method != "HEAD":
                self.wfile.write(response.body)

        def do_GET(self):
            self.respond("GET")

        def do_POST(self):
            self.respond("POST")

        def log_message(self, fmt, *args):
            # The request line carries ?t=<token>; log only method and path.
            print(f"gate: {self.command} {urlsplit(self.path).path} -> {args[1] if len(args) > 1 else ''}")

    return Handler


def serve(root, episode_id, port=8765):
    server = ThreadingHTTPServer(("127.0.0.1", port), None)
    app = GateApp(root, episode_id, server.server_address[1])
    server.RequestHandlerClass = make_handler(app)
    signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(KeyboardInterrupt))
    print("Parent Gate for", episode_id, "(loopback only; local demo, not identity authentication)")
    print("Open in your own browser; do not share this link:")
    print(f"  http://127.0.0.1:{app.port}/?t={app.token}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        print("Gate stopped. Review log:", app.path / "review-log.jsonl")
    return 0
