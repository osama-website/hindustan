#!/usr/bin/env python3
"""Single-command worker to download missing Hindustani books and sync back to Lexar.

Supports three sync modes:
  1. Coordinator mode (like obelix:8766):
       python3 run_worker.py --coordinator http://HOST:8768 --worker colab-1
     Claims the next missing book via POST /claim, uploads completed PDF via POST /upload/<slug>.
  2. Google Drive sync mode (best for Colab without exposing a server port):
       python3 run_worker.py --sync-dir /content/drive/MyDrive/hindustani_incoming --delete-after-sync
     Reads remaining_booklist.json and atomically copies each completed PDF to Drive.
  3. Direct rsync mode (for laptops/servers with SSH access to Lexar/Obelix):
       python3 run_worker.py --rsync-dest user@host:/Volumes/Lexar/data/hindustani/pdfs/ --delete-after-sync
"""

import argparse
import os
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

import requests

BASE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE_DIR / "rekhta-dl"))
import rekhta_app  # noqa: E402
import batch_download  # noqa: E402


def rsync_pdf(pdf_path: Path, rsync_dest: str, delete_after_sync: bool) -> None:
    dest = rsync_dest if rsync_dest.endswith("/") else (rsync_dest + "/")
    cmd = ["rsync", "-a", "--ignore-existing", "--partial", str(pdf_path), dest]
    subprocess.check_call(cmd)
    if delete_after_sync:
        pdf_path.unlink(missing_ok=True)


def run_coordinator_mode(args) -> int:
    coord = args.coordinator.rstrip("/")
    headers = {"X-Worker": args.worker}
    if args.token:
        headers["Authorization"] = f"Bearer {args.token}"

    out_dir = Path(args.out_dir)
    work_dir = Path(args.work_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    work_dir.mkdir(parents=True, exist_ok=True)

    ok = 0
    failed = 0
    consec_err = 0
    min_free = int(args.min_free_gb * 1024**3)

    while args.limit == 0 or (ok + failed) < args.limit:
        r = requests.post(f"{coord}/claim", json={"worker": args.worker}, headers=headers, timeout=30)
        r.raise_for_status()
        payload = r.json()
        if payload.get("done"):
            print("Coordinator reports queue complete.", flush=True)
            break

        slug = payload["slug"]
        entry = payload["entry"]
        print(f"[claim] {slug}", flush=True)

        res = batch_download.download_one(
            entry, str(out_dir), args.page_workers, args.delay, min_free, str(work_dir)
        )
        st = res["status"]
        pdf_path = out_dir / f"{slug}.pdf"

        if st == "ok" and pdf_path.exists():
            try:
                with open(pdf_path, "rb") as fh:
                    up = requests.post(
                        f"{coord}/upload/{slug}",
                        data=fh,
                        headers={**headers, "Content-Type": "application/pdf"},
                        timeout=300,
                    )
                up.raise_for_status()
                ok += 1
                consec_err = 0
                mb = pdf_path.stat().st_size / 1024**2
                print(f"[ok={ok} failed={failed}] uploaded {slug} ({mb:.2f} MB in {res['elapsed_s']}s)", flush=True)
                if args.delete_after_sync:
                    pdf_path.unlink(missing_ok=True)
            except Exception as exc:
                failed += 1
                consec_err += 1
                print(f"[UPLOAD FAIL] {slug}: {exc}", flush=True)
                requests.post(
                    f"{coord}/report",
                    json={"slug": slug, "status": "failed_upload", "worker": args.worker, "error": str(exc)},
                    headers=headers,
                    timeout=30,
                )
        elif st == "paused_disk_limit":
            print("[PAUSE] Local disk free space below floor.", flush=True)
            requests.post(
                f"{coord}/report",
                json={"slug": slug, "status": "released_disk_limit", "worker": args.worker},
                headers=headers,
                timeout=30,
            )
            break
        else:
            failed += 1
            consec_err += 1
            err = res.get("error") or " | ".join(res.get("tail") or [])
            print(f"[ok={ok} failed={failed}] FAILED {slug}: {err}", flush=True)
            requests.post(
                f"{coord}/report",
                json={"slug": slug, "status": st, "worker": args.worker, "error": err},
                headers=headers,
                timeout=30,
            )
            if args.max_consecutive_errors > 0 and consec_err >= args.max_consecutive_errors:
                print(f"[PAUSE] Reached {consec_err} consecutive failures; stopping cleanly.", flush=True)
                break

    print(f"Worker finished: ok={ok} failed={failed}", flush=True)
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="Download missing Hindustani books and sync back to Lexar.")
    ap.add_argument("--coordinator", default="", help="Coordinator URL (e.g. http://host:8768)")
    ap.add_argument("--token", default=os.environ.get("COORDINATOR_TOKEN", ""))
    ap.add_argument("--worker", default=socket.gethostname())
    ap.add_argument("--booklist", default=str(BASE_DIR / "remaining_booklist.json"))
    ap.add_argument("--out-dir", default="/content/local_pdfs" if Path("/content").exists() else str(BASE_DIR / "pdfs"))
    ap.add_argument("--work-dir", default="/content/local_work" if Path("/content").exists() else str(BASE_DIR / "work"))
    ap.add_argument("--sync-dir", default="", help="Local/Drive folder to sync completed PDFs into")
    ap.add_argument("--rsync-dest", default="", help="SSH rsync destination (e.g. user@host:/Volumes/Lexar/data/hindustani/pdfs/)")
    ap.add_argument("--delete-after-sync", action="store_true")
    ap.add_argument("--book-workers", type=int, default=2)
    ap.add_argument("--page-workers", type=int, default=3)
    ap.add_argument("--delay", type=float, default=0.1)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--max-consecutive-errors", type=int, default=10)
    ap.add_argument("--min-free-gb", type=float, default=2.0)
    args = ap.parse_args()

    if args.coordinator:
        return run_coordinator_mode(args)

    if args.rsync_dest:
        import json
        out_dir = Path(args.out_dir)
        work_dir = Path(args.work_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        work_dir.mkdir(parents=True, exist_ok=True)
        books = json.loads(Path(args.booklist).read_text(encoding="utf-8"))
        if args.limit > 0:
            books = books[: args.limit]
        ok = failed = consec_err = 0
        min_free = int(args.min_free_gb * 1024**3)
        for idx, entry in enumerate(books, 1):
            res = batch_download.download_one(entry, str(out_dir), args.page_workers, args.delay, min_free, str(work_dir))
            st = res["status"]
            if st == "ok":
                pdf_path = out_dir / f"{res['slug']}.pdf"
                rsync_pdf(pdf_path, args.rsync_dest, args.delete_after_sync)
                ok += 1
                consec_err = 0
                print(f"[ok={ok} failed={failed} idx={idx}/{len(books)}] rsynced {res['slug']}", flush=True)
            elif st == "skipped_exists":
                continue
            elif st == "paused_disk_limit":
                print("[PAUSE] Local disk free space below floor.", flush=True)
                break
            else:
                failed += 1
                consec_err += 1
                print(f"[ok={ok} failed={failed} idx={idx}/{len(books)}] FAILED {res['slug']}: {res.get('error') or res.get('tail')}", flush=True)
                if args.max_consecutive_errors > 0 and consec_err >= args.max_consecutive_errors:
                    print(f"[PAUSE] Reached {consec_err} consecutive failures; stopping cleanly.", flush=True)
                    break
        print(f"Summary: ok={ok} failed={failed}", flush=True)
        return 0

    # Default: delegate to batch_download.py (with optional Google Drive --sync-dir)
    cmd = [
        sys.executable, "-u", str(BASE_DIR / "batch_download.py"),
        "--booklist", args.booklist,
        "--out-dir", args.out_dir,
        "--work-dir", args.work_dir,
        "--book-workers", str(args.book_workers),
        "--page-workers", str(args.page_workers),
        "--delay", str(args.delay),
        "--limit", str(args.limit),
        "--max-consecutive-errors", str(args.max_consecutive_errors),
        "--min-free-gb", str(args.min_free_gb),
    ]
    if args.sync_dir:
        cmd += ["--sync-dir", args.sync_dir]
    if args.delete_after_sync:
        cmd += ["--delete-after-sync"]
    return subprocess.call(cmd)


if __name__ == "__main__":
    raise SystemExit(main())
