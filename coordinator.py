#!/usr/bin/env python3
"""Lightweight coordinator server + status dashboard for distributed Hindustani downloads.

Zero external dependencies (Python stdlib only). Patterned after obelix:8766:
  GET  /              Dark-mode live status dashboard
  GET  /status        JSON snapshot of progress, workers, recent completions, and failures
  POST /claim         Lease the next missing book (JSON body: {"worker": "colab-1"})
  POST /upload/<slug> Receive a completed PDF (raw body, atomic write + size check)
  POST /report        Record a failure/skip (JSON body: {"slug": ..., "status": ..., "worker": ..., "error": ...})

Security:
  Set COORDINATOR_TOKEN (or pass --token) to require Authorization: Bearer <token>
  on mutating endpoints (/claim, /upload/<slug>, /report).
"""

import argparse
import hmac
import json
import os
import re
import sys
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

SLUG_RE = re.compile(r"^[A-Za-z0-9._-]+$")

DASHBOARD_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Hindustani Downloader Coordinator</title>
  <style>
    :root { --bg:#0f1419; --panel:#1a2332; --text:#e7ecf3; --muted:#8b9cb3; --accent:#3d8bfd; --ok:#2fb986; --warn:#e9a23b; --bad:#e5534b; }
    * { box-sizing:border-box; }
    body { font-family:ui-sans-serif,system-ui,sans-serif; background:var(--bg); color:var(--text); margin:0; padding:1.25rem; line-height:1.45; }
    h1 { font-size:1.35rem; margin:0 0 0.35rem; font-weight:600; }
    .meta { color:var(--muted); font-size:0.85rem; margin-bottom:1.1rem; }
    .grid { display:grid; grid-template-columns:repeat(auto-fill,minmax(220px,1fr)); gap:0.9rem; margin-bottom:1rem; }
    .card { background:var(--panel); border-radius:10px; padding:0.95rem 1.05rem; border:1px solid #243044; }
    .card h2 { margin:0 0 0.45rem; font-size:0.82rem; color:var(--muted); text-transform:uppercase; letter-spacing:.04em; }
    .big { font-size:1.65rem; font-weight:700; }
    .ok { color:var(--ok); } .warn { color:var(--warn); } .bad { color:var(--bad); }
    table { width:100%; border-collapse:collapse; font-size:0.85rem; }
    th, td { text-align:left; padding:0.4rem 0.5rem; border-bottom:1px solid #243044; }
    th { color:var(--muted); font-weight:600; }
    .mono { font-family:ui-monospace,SFMono-Regular,monospace; font-size:0.8rem; }
    .bar { height:10px; background:#243044; border-radius:5px; overflow:hidden; margin-top:0.5rem; }
    .bar > div { height:100%; background:var(--ok); }
  </style>
</head>
<body>
  <h1>Hindustani Book Downloader</h1>
  <div class="meta" id="clock">Loading /status…</div>
  <div class="grid" id="cards"></div>
  <div class="grid" style="grid-template-columns:1fr 1fr;">
    <div class="card"><h2>Active Leases</h2><table id="leases"><thead><tr><th>Slug</th><th>Worker</th><th>Age (s)</th></tr></thead><tbody></tbody></table></div>
    <div class="card"><h2>Recent Uploads</h2><table id="recent"><thead><tr><th>Slug</th><th>Worker</th><th>MB</th></tr></thead><tbody></tbody></table></div>
  </div>
  <div class="card" style="margin-top:0.9rem;"><h2>Recent Failures</h2><table id="fails"><thead><tr><th>Slug</th><th>Status</th><th>Worker</th><th>Error</th></tr></thead><tbody></tbody></table></div>
  <script>
    const esc = s => String(s ?? "").replace(/[&<>"]/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
    async function refresh() {
      try {
        const r = await fetch("/status");
        const d = await r.json();
        document.getElementById("clock").textContent = `Updated ${d.updated_at} | pdfs_dir=${d.pdfs_dir}`;
        const pct = d.total_booklist ? ((d.done_count / d.total_booklist) * 100).toFixed(1) : "0.0";
        document.getElementById("cards").innerHTML = `
          <div class="card"><h2>Total Queue</h2><div class="big">${d.total_booklist}</div><div class="bar"><div style="width:${pct}%"></div></div><div class="meta" style="margin:0.35rem 0 0;">${pct}% complete</div></div>
          <div class="card"><h2>Completed</h2><div class="big ok">${d.done_count}</div></div>
          <div class="card"><h2>Remaining</h2><div class="big warn">${d.remaining_count}</div></div>
          <div class="card"><h2>In-Flight Leases</h2><div class="big">${d.active_leases.length}</div></div>
          <div class="card"><h2>Failed</h2><div class="big bad">${d.failed_count}</div></div>
        `;
        document.querySelector("#leases tbody").innerHTML = d.active_leases.map(x => `<tr><td class="mono">${esc(x.slug)}</td><td>${esc(x.worker)}</td><td>${x.age_s}</td></tr>`).join("") || '<tr><td colspan="3" class="meta">None</td></tr>';
        document.querySelector("#recent tbody").innerHTML = d.recent_ok.map(x => `<tr><td class="mono">${esc(x.slug)}</td><td>${esc(x.worker)}</td><td>${(x.bytes/1048576).toFixed(2)}</td></tr>`).join("") || '<tr><td colspan="3" class="meta">None</td></tr>';
        document.querySelector("#fails tbody").innerHTML = d.recent_failed.map(x => `<tr><td class="mono">${esc(x.slug)}</td><td>${esc(x.status)}</td><td>${esc(x.worker)}</td><td class="mono">${esc((x.error||"").slice(0,120))}</td></tr>`).join("") || '<tr><td colspan="4" class="meta">None</td></tr>';
      } catch (e) {
        document.getElementById("clock").textContent = "Error loading /status: " + e;
      }
    }
    refresh();
    setInterval(refresh, 10000);
  </script>
</body>
</html>
"""


def slug_from_url(url: str) -> str:
    return urlparse(url).path.rstrip("/").split("/")[-1].replace(".pdf", "")


def safe_slug(slug: str) -> bool:
    return bool(slug) and ".." not in slug and bool(SLUG_RE.match(slug))


class CoordinatorState:
    def __init__(self, booklist_path: Path, pdfs_dir: Path, log_path: Path, lease_seconds: int):
        self.lock = threading.Lock()
        self.pdfs_dir = pdfs_dir
        self.pdfs_dir.mkdir(parents=True, exist_ok=True)
        self.log_path = log_path
        self.lease_seconds = lease_seconds

        raw = json.loads(booklist_path.read_text(encoding="utf-8"))
        self.entries: dict[str, dict] = {}
        self.order: list[str] = []
        for entry in raw:
            slug = slug_from_url(entry["url"])
            if not safe_slug(slug) or slug in self.entries:
                continue
            self.entries[slug] = entry
            self.order.append(slug)

        self.done: set[str] = set()
        self.failed: dict[str, dict] = {}
        self.leases: dict[str, dict] = {}
        self.recent_ok: deque[dict] = deque(maxlen=25)
        self.recent_failed: deque[dict] = deque(maxlen=25)
        self._load_existing()

    def _load_existing(self) -> None:
        for e in os.scandir(self.pdfs_dir):
            if e.is_file() and e.name.endswith(".pdf") and e.stat().st_size > 0:
                s = e.name[:-4]
                if s in self.entries:
                    self.done.add(s)
        if self.log_path.exists():
            with open(self.log_path, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except Exception:
                        continue
                    s = rec.get("slug")
                    st = rec.get("status")
                    if s not in self.entries:
                        continue
                    if st == "ok":
                        self.done.add(s)
                        self.failed.pop(s, None)
                        self.recent_ok.appendleft(rec)
                    elif st in ("failed_error", "failed_incomplete"):
                        if s not in self.done:
                            self.failed[s] = rec
                            self.recent_failed.appendleft(rec)

    def _append_log(self, rec: dict) -> None:
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.log_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")

    def _expire_leases(self, now: float) -> None:
        expired = [s for s, info in self.leases.items() if now - info["ts"] >= self.lease_seconds]
        for s in expired:
            del self.leases[s]

    def claim(self, worker: str) -> dict | None:
        now = time.time()
        with self.lock:
            self._expire_leases(now)
            for slug in self.order:
                if slug in self.done or slug in self.failed or slug in self.leases:
                    continue
                dest = self.pdfs_dir / f"{slug}.pdf"
                if dest.exists() and dest.stat().st_size > 0:
                    self.done.add(slug)
                    continue
                self.leases[slug] = {"worker": worker, "ts": now}
                return {"slug": slug, "entry": self.entries[slug]}
            return None

    def mark_uploaded(self, slug: str, worker: str, nbytes: int) -> None:
        rec = {
            "slug": slug,
            "status": "ok",
            "worker": worker,
            "bytes": nbytes,
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
        with self.lock:
            self.leases.pop(slug, None)
            self.failed.pop(slug, None)
            self.done.add(slug)
            self.recent_ok.appendleft(rec)
            self._append_log(rec)

    def report(self, slug: str, status: str, worker: str, error: str = "") -> None:
        rec = {
            "slug": slug,
            "status": status,
            "worker": worker,
            "error": error[:500],
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
        with self.lock:
            self.leases.pop(slug, None)
            if status in ("failed_error", "failed_incomplete") and slug not in self.done:
                self.failed[slug] = rec
                self.recent_failed.appendleft(rec)
            self._append_log(rec)

    def snapshot(self) -> dict:
        now = time.time()
        with self.lock:
            self._expire_leases(now)
            active = [
                {"slug": s, "worker": info["worker"], "age_s": round(now - info["ts"], 1)}
                for s, info in sorted(self.leases.items(), key=lambda kv: kv[1]["ts"])
            ]
            remaining = len(self.order) - len(self.done) - len(self.failed)
            return {
                "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "pdfs_dir": str(self.pdfs_dir),
                "total_booklist": len(self.order),
                "done_count": len(self.done),
                "failed_count": len(self.failed),
                "remaining_count": max(0, remaining),
                "active_leases": active,
                "recent_ok": list(self.recent_ok),
                "recent_failed": list(self.recent_failed),
            }


def make_handler(state: CoordinatorState, auth_token: str, max_upload_mb: int):
    max_bytes = max_upload_mb * 1024 * 1024

    class Handler(BaseHTTPRequestHandler):
        def _send_json(self, code: int, obj: dict) -> None:
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _authorized(self) -> bool:
            if not auth_token:
                return True
            hdr = self.headers.get("Authorization", "")
            expected = f"Bearer {auth_token}"
            return hmac.compare_digest(hdr, expected)

        def _read_json(self) -> dict:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(min(length, 1024 * 1024)) if length > 0 else b"{}"
            return json.loads(raw.decode("utf-8") or "{}")

        def log_message(self, fmt: str, *args) -> None:
            sys.stderr.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {fmt % args}\n")

        def do_GET(self) -> None:
            path = urlparse(self.path).path
            if path in ("/", "/index.html"):
                body = DASHBOARD_HTML.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif path == "/status":
                self._send_json(200, state.snapshot())
            elif path == "/health":
                self._send_json(200, {"ok": True})
            else:
                self._send_json(404, {"error": "not_found"})

        def do_POST(self) -> None:
            if not self._authorized():
                self._send_json(401, {"error": "unauthorized"})
                return
            path = urlparse(self.path).path
            if path == "/claim":
                try:
                    data = self._read_json()
                except Exception:
                    self._send_json(400, {"error": "invalid_json"})
                    return
                worker = str(data.get("worker") or self.client_address[0])[:64]
                item = state.claim(worker)
                if item is None:
                    self._send_json(200, {"done": True})
                else:
                    self._send_json(200, {"done": False, **item})
            elif path.startswith("/upload/"):
                slug = path[len("/upload/"):].removesuffix(".pdf")
                if not safe_slug(slug) or slug not in state.entries:
                    self._send_json(400, {"error": "unknown_or_invalid_slug"})
                    return
                length = int(self.headers.get("Content-Length", "0"))
                if length <= 0 or length > max_bytes:
                    self._send_json(400, {"error": f"invalid_content_length:{length}"})
                    return
                worker = str(self.headers.get("X-Worker") or self.client_address[0])[:64]
                dest = state.pdfs_dir / f"{slug}.pdf"
                tmp = state.pdfs_dir / f".{slug}.{os.getpid()}.part"
                rem = length
                received = 0
                try:
                    with open(tmp, "wb") as out:
                        while rem > 0:
                            chunk = self.rfile.read(min(rem, 1024 * 1024))
                            if not chunk:
                                break
                            out.write(chunk)
                            rem -= len(chunk)
                            received += len(chunk)
                    if received != length or received < 4:
                        tmp.unlink(missing_ok=True)
                        self._send_json(400, {"error": f"incomplete_upload:{received}/{length}"})
                        return
                    with open(tmp, "rb") as check:
                        magic = check.read(5)
                    if magic != b"%PDF-":
                        tmp.unlink(missing_ok=True)
                        self._send_json(400, {"error": "not_a_pdf"})
                        return
                    os.replace(tmp, dest)
                    state.mark_uploaded(slug, worker, received)
                    self._send_json(200, {"ok": True, "slug": slug, "bytes": received})
                except Exception as exc:
                    tmp.unlink(missing_ok=True)
                    self._send_json(500, {"error": str(exc)})
            elif path == "/report":
                try:
                    data = self._read_json()
                except Exception:
                    self._send_json(400, {"error": "invalid_json"})
                    return
                slug = str(data.get("slug") or "")
                status = str(data.get("status") or "failed_error")
                worker = str(data.get("worker") or self.client_address[0])[:64]
                error = str(data.get("error") or "")
                if not safe_slug(slug) or slug not in state.entries:
                    self._send_json(400, {"error": "unknown_or_invalid_slug"})
                    return
                state.report(slug, status, worker, error)
                self._send_json(200, {"ok": True})
            else:
                self._send_json(404, {"error": "not_found"})

    return Handler


def main() -> int:
    base = Path(__file__).resolve().parent
    ap = argparse.ArgumentParser(description="Hindustani downloader coordinator server (obelix:8766 pattern).")
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=8768)
    ap.add_argument("--booklist", default=str(base / "remaining_booklist.json"))
    ap.add_argument("--pdfs-dir", default=str(base / "pdfs"))
    ap.add_argument("--log-file", default=str(base / "coordinator_log.jsonl"))
    ap.add_argument("--lease-minutes", type=int, default=30)
    ap.add_argument("--max-upload-mb", type=int, default=500)
    ap.add_argument("--token", default=os.environ.get("COORDINATOR_TOKEN", ""))
    args = ap.parse_args()

    state = CoordinatorState(Path(args.booklist), Path(args.pdfs_dir), Path(args.log_file), args.lease_minutes * 60)
    snap = state.snapshot()
    print(
        f"Coordinator listening on http://{args.host}:{args.port} | "
        f"total={snap['total_booklist']} done={snap['done_count']} "
        f"failed={snap['failed_count']} remaining={snap['remaining_count']} | "
        f"auth={'enabled' if args.token else 'OFF'}",
        flush=True,
    )
    server = ThreadingHTTPServer((args.host, args.port), make_handler(state, args.token, args.max_upload_mb))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down coordinator...", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
