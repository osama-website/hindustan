#!/usr/bin/env python3
"""Batch-of-N downloader: downloads a set of 5 undone books, syncs them, releases /tmp, repeats.

Sync destinations (--mode):
  rsync        Sync each finished batch of N PDFs straight to Obelix (or any SSH host).
               Checks SSH reachability first; requires VPN or public SSH access.
  coordinator  Claim a batch of N from coordinator.py (/claim), upload each finished PDF
               (/upload/<slug>), and release local copies immediately.
  drive        Copy each finished batch of N PDFs into a mounted Google Drive folder
               (default: /content/drive/MyDrive/hindustani_incoming/pdfs).

Usage examples:
  # Direct to Obelix (from any machine with SSH/VPN access to obelix):
  python3 batch_sync_worker.py --mode rsync --batch-size 5

  # Via coordinator (works from Google Colab without VPN or Drive mount):
  python3 batch_sync_worker.py --mode coordinator --coordinator https://YOUR-COORDINATOR --batch-size 5

  # Via mounted Google Drive folder (works from Google Colab without VPN or open port):
  python3 batch_sync_worker.py --mode drive --batch-size 5
"""

import argparse
import json
import os
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

import requests

BASE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE_DIR))
sys.path.insert(0, str(BASE_DIR / "rekhta-dl"))
import batch_download  # noqa: E402
import rekhta_app  # noqa: E402


def slug_of(entry: dict) -> str:
    return rekhta_app.safe_filename(entry["url"].rstrip("/").split("/")[-1])


def load_done_slugs(state_file: Path, log_file: Path, drive_pdfs: Path | None) -> tuple[set[str], set[str]]:
    done_ok: set[str] = set()
    failed: set[str] = set()
    if state_file.exists():
        try:
            st = json.loads(state_file.read_text(encoding="utf-8"))
            done_ok.update(st.get("synced_slugs", []))
            failed.update(st.get("failed_slugs", []))
        except Exception:
            pass
    if log_file.exists():
        with open(log_file, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                    s = rec.get("slug")
                    if rec.get("status") == "ok":
                        done_ok.add(s)
                    elif rec.get("status") in ("failed_error", "failed_incomplete"):
                        failed.add(s)
                except Exception:
                    pass
    if drive_pdfs and drive_pdfs.exists():
        for e in os.scandir(drive_pdfs):
            if e.is_file() and e.name.endswith(".pdf") and e.stat().st_size > 0:
                done_ok.add(e.name[:-4])
    return done_ok, failed


def save_state(state_file: Path, done_ok: set[str], failed: set[str], batch_num: int) -> None:
    tmp = state_file.with_suffix(".json.tmp")
    payload = {
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "completed_batches": batch_num,
        "synced_count": len(done_ok),
        "failed_count": len(failed),
        "synced_slugs": sorted(done_ok),
        "failed_slugs": sorted(failed),
    }
    tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, state_file)


def fetch_remote_done_slugs(ssh_alias: str, remote_dir: str) -> set[str]:
    cmd = [
        "ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", ssh_alias,
        f"find {remote_dir} -maxdepth 1 -type f -name '*.pdf' -size +0c -printf '%f\\n'",
    ]
    out = subprocess.check_output(cmd, text=True, timeout=60)
    return {line.strip()[:-4] for line in out.splitlines() if line.strip().endswith(".pdf")}


def ensure_ssh_alias(host: str, port: int, user: str) -> str:
    print(f"Testing TCP {host}:{port}...", flush=True)
    try:
        with socket.create_connection((host, port), timeout=8):
            print("TCP reachable!", flush=True)
    except OSError as exc:
        raise SystemExit(
            f"Cannot reach {host}:{port} ({exc}). "
            "Obelix blocks non-VPN SSH (e.g. from Google Colab). "
            "Use '--mode coordinator' or '--mode drive' instead."
        )

    ssh_dir = Path.home() / ".ssh"
    cfg = ssh_dir / "config"
    # Reuse existing ~/.ssh/config alias if it already matches host
    if cfg.exists() and f"HostName {host}" in cfg.read_text(encoding="utf-8"):
        try:
            subprocess.check_call(
                ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", "obelix", "echo SSH_OK"],
                stdout=subprocess.DEVNULL,
            )
            return "obelix"
        except Exception:
            pass

    ssh_dir.mkdir(mode=0o700, exist_ok=True)
    key_path = ssh_dir / "id_hindustan_target"
    priv_key = os.environ.get("SSH_PRIVATE_KEY")
    if not priv_key:
        try:
            from google.colab import userdata  # type: ignore
            priv_key = userdata.get("SSH_PRIVATE_KEY")
        except Exception:
            priv_key = None
    if priv_key:
        key_path.write_text(priv_key.strip() + "\n", encoding="utf-8")
        os.chmod(key_path, 0o600)
    elif not key_path.exists():
        # Fall back to default id_ed25519 if present
        default_key = ssh_dir / "id_ed25519"
        if default_key.exists():
            key_path = default_key
        else:
            from google.colab import files  # type: ignore
            print("Upload your SSH private key file (e.g. id_ed25519):", flush=True)
            uploaded = files.upload()
            first = next(iter(uploaded))
            key_path.write_bytes(uploaded[first])
            os.chmod(key_path, 0o600)

    alias = "hindustan_target"
    block = (
        f"Host {alias}\n"
        f"    HostName {host}\n"
        f"    Port {port}\n"
        f"    User {user}\n"
        f"    IdentityFile {key_path}\n"
        "    IdentitiesOnly yes\n"
        "    StrictHostKeyChecking accept-new\n"
        "    ServerAliveInterval 30\n"
    )
    existing = cfg.read_text(encoding="utf-8") if cfg.exists() else ""
    if f"Host {alias}\n" not in existing:
        cfg.write_text(existing + ("\n" if existing else "") + block, encoding="utf-8")
        os.chmod(cfg, 0o600)
    subprocess.check_call(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", alias, "echo SSH_OK"])
    return alias


def sync_batch_rsync(pdf_paths: list[Path], ssh_alias: str, remote_dir: str) -> None:
    if not pdf_paths:
        return
    dest = remote_dir if remote_dir.endswith("/") else (remote_dir + "/")
    cmd = ["rsync", "-av", "--ignore-existing", "--partial"] + [str(p) for p in pdf_paths] + [f"{ssh_alias}:{dest}"]
    subprocess.check_call(cmd)


def sync_batch_drive(pdf_paths: list[Path], drive_pdfs: Path) -> None:
    drive_pdfs.mkdir(parents=True, exist_ok=True)
    for src in pdf_paths:
        dst = drive_pdfs / src.name
        tmp = drive_pdfs / f".{src.name}.part"
        src_sz = src.stat().st_size
        shutil.copyfile(str(src), str(tmp))
        if tmp.stat().st_size != src_sz or src_sz == 0:
            tmp.unlink(missing_ok=True)
            raise RuntimeError(f"Drive copy size mismatch for {src.name}")
        os.replace(tmp, dst)


def sync_batch_coordinator(pdf_paths: list[Path], coord_url: str, headers: dict) -> None:
    for src in pdf_paths:
        slug = src.name[:-4]
        with open(src, "rb") as fh:
            r = requests.post(
                f"{coord_url}/upload/{slug}",
                data=fh,
                headers={**headers, "Content-Type": "application/pdf"},
                timeout=300,
            )
        r.raise_for_status()


def release_batch(pdf_paths: list[Path]) -> None:
    for p in pdf_paths:
        p.unlink(missing_ok=True)


def run_coordinator_batches(args) -> int:
    coord = args.coordinator.rstrip("/")
    headers = {"X-Worker": args.worker}
    if args.token:
        headers["Authorization"] = f"Bearer {args.token}"

    out_dir = Path(args.out_dir)
    work_dir = Path(args.work_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    work_dir.mkdir(parents=True, exist_ok=True)
    min_free = int(args.min_free_gb * 1024**3)

    batch_num = 0
    total_ok = 0
    total_failed = 0
    consec_err = 0

    while True:
        # Claim a batch of up to --batch-size books
        batch: list[tuple[str, dict]] = []
        for _ in range(args.batch_size):
            r = requests.post(f"{coord}/claim", json={"worker": args.worker}, headers=headers, timeout=30)
            r.raise_for_status()
            payload = r.json()
            if payload.get("done"):
                break
            batch.append((payload["slug"], payload["entry"]))

        if not batch:
            print("No more undone books in coordinator queue.", flush=True)
            break

        batch_num += 1
        print(f"\n=== Batch {batch_num}: claimed {len(batch)} book(s) ===", flush=True)
        downloaded: list[Path] = []
        for slug, entry in batch:
            res = batch_download.download_one(entry, str(out_dir), args.page_workers, args.delay, min_free, str(work_dir))
            st = res["status"]
            pdf = out_dir / f"{slug}.pdf"
            if st == "ok" and pdf.exists() and pdf.stat().st_size > 0:
                downloaded.append(pdf)
                consec_err = 0
                print(f"  [downloaded] {slug} ({pdf.stat().st_size / 1024**2:.2f} MB in {res['elapsed_s']}s)", flush=True)
            elif st == "paused_disk_limit":
                print("  [PAUSE] Disk free space below floor; releasing remaining leases.", flush=True)
                requests.post(f"{coord}/report", json={"slug": slug, "status": "released_disk_limit", "worker": args.worker}, headers=headers, timeout=30)
                if downloaded:
                    sync_batch_coordinator(downloaded, coord, headers)
                    release_batch(downloaded)
                    total_ok += len(downloaded)
                return 0
            else:
                total_failed += 1
                consec_err += 1
                err = res.get("error") or " | ".join(res.get("tail") or [])
                print(f"  [failed] {slug}: {err}", flush=True)
                requests.post(f"{coord}/report", json={"slug": slug, "status": st, "worker": args.worker, "error": err}, headers=headers, timeout=30)
                if args.max_consecutive_errors > 0 and consec_err >= args.max_consecutive_errors:
                    print(f"[PAUSE] {consec_err} consecutive failures; syncing {len(downloaded)} completed book(s) and stopping.", flush=True)
                    if downloaded:
                        sync_batch_coordinator(downloaded, coord, headers)
                        release_batch(downloaded)
                        total_ok += len(downloaded)
                    return 0

        if downloaded:
            print(f"=== Syncing batch {batch_num} ({len(downloaded)} PDFs) -> coordinator ===", flush=True)
            sync_batch_coordinator(downloaded, coord, headers)
            release_batch(downloaded)
            total_ok += len(downloaded)
            print(f"=== Released batch {batch_num} from {out_dir} (total synced={total_ok}, failed={total_failed}) ===", flush=True)

        if args.max_batches > 0 and batch_num >= args.max_batches:
            break

    print(f"Done: batches={batch_num} synced={total_ok} failed={total_failed}", flush=True)
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="Download undone Hindustani books in sets of N, sync, release /tmp, repeat.")
    ap.add_argument("--mode", choices=["rsync", "coordinator", "drive"], default="rsync")
    ap.add_argument("--batch-size", type=int, default=5, help="Books per batch before syncing & releasing /tmp")
    ap.add_argument("--max-batches", type=int, default=0, help="Stop after this many batches (0 = unlimited)")
    ap.add_argument("--booklist", default=str(BASE_DIR / "remaining_booklist.json"))
    ap.add_argument("--out-dir", default="/tmp/hindustani_pdfs")
    ap.add_argument("--work-dir", default="/tmp/hindustani_work")
    ap.add_argument("--state-file", default="")
    ap.add_argument("--log-file", default="")
    # rsync target (defaults to obelix)
    ap.add_argument("--host", default="obelix.cs.uiowa.edu")
    ap.add_argument("--port", type=int, default=2222)
    ap.add_argument("--user", default="sarmad")
    ap.add_argument("--remote-dir", default="/home/data/hussam/hindustani/")
    # coordinator target
    ap.add_argument("--coordinator", default="")
    ap.add_argument("--token", default=os.environ.get("COORDINATOR_TOKEN", ""))
    ap.add_argument("--worker", default=socket.gethostname())
    # Google Drive target
    ap.add_argument("--drive-dir", default="/content/drive/MyDrive/hindustani_incoming")
    # tuning
    ap.add_argument("--page-workers", type=int, default=3)
    ap.add_argument("--delay", type=float, default=0.1)
    ap.add_argument("--max-consecutive-errors", type=int, default=10)
    ap.add_argument("--min-free-gb", type=float, default=3.0)
    args = ap.parse_args()

    if args.mode == "coordinator":
        if not args.coordinator:
            raise SystemExit("--mode coordinator requires --coordinator URL")
        return run_coordinator_batches(args)

    out_dir = Path(args.out_dir)
    work_dir = Path(args.work_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    work_dir.mkdir(parents=True, exist_ok=True)
    state_file = Path(args.state_file) if args.state_file else (work_dir / "batch_sync_state.json")
    log_file = Path(args.log_file) if args.log_file else (work_dir / "batch_sync_log.jsonl")
    min_free = int(args.min_free_gb * 1024**3)

    ssh_alias = None
    drive_pdfs = None
    if args.mode == "rsync":
        ssh_alias = ensure_ssh_alias(args.host, args.port, args.user)
    else:
        drive_pdfs = Path(args.drive_dir) / "pdfs"
        drive_pdfs.mkdir(parents=True, exist_ok=True)

    done_ok, failed = load_done_slugs(state_file, log_file, drive_pdfs)
    if ssh_alias:
        print("Fetching existing PDF list from remote...", flush=True)
        remote_done = fetch_remote_done_slugs(ssh_alias, args.remote_dir)
        done_ok.update(remote_done)
        print(f"Found {len(remote_done)} PDFs already on {args.host}", flush=True)

    books = json.loads(Path(args.booklist).read_text(encoding="utf-8"))
    pending = [e for e in books if slug_of(e) not in done_ok and slug_of(e) not in failed]
    print(f"Booklist={len(books)} | already_done={len(done_ok)} | failed={len(failed)} | pending={len(pending)}", flush=True)

    batch_num = 0
    total_ok = 0
    total_failed = 0
    consec_err = 0

    with open(log_file, "a", encoding="utf-8") as lf:
        for start in range(0, len(pending), args.batch_size):
            chunk = pending[start : start + args.batch_size]
            batch_num += 1
            print(f"\n=== Batch {batch_num}: {len(chunk)} book(s) (offset {start}/{len(pending)}) ===", flush=True)
            downloaded: list[Path] = []
            downloaded_slugs: list[str] = []

            for entry in chunk:
                slug = slug_of(entry)
                res = batch_download.download_one(entry, str(out_dir), args.page_workers, args.delay, min_free, str(work_dir))
                lf.write(json.dumps(res, ensure_ascii=False) + "\n")
                lf.flush()
                st = res["status"]
                pdf = out_dir / f"{slug}.pdf"
                if st == "ok" and pdf.exists() and pdf.stat().st_size > 0:
                    downloaded.append(pdf)
                    downloaded_slugs.append(slug)
                    consec_err = 0
                    print(f"  [downloaded] {slug} ({pdf.stat().st_size / 1024**2:.2f} MB in {res['elapsed_s']}s)", flush=True)
                elif st == "paused_disk_limit":
                    print("  [PAUSE] Disk free space below floor.", flush=True)
                    break
                else:
                    total_failed += 1
                    consec_err += 1
                    failed.add(slug)
                    print(f"  [failed] {slug}: {res.get('error') or res.get('tail')}", flush=True)
                    if args.max_consecutive_errors > 0 and consec_err >= args.max_consecutive_errors:
                        print(f"[PAUSE] {consec_err} consecutive failures; stopping cleanly.", flush=True)
                        break

            if downloaded:
                if args.mode == "rsync":
                    assert ssh_alias is not None
                    print(f"=== Syncing batch {batch_num} ({len(downloaded)} PDFs) -> {ssh_alias}:{args.remote_dir} ===", flush=True)
                    sync_batch_rsync(downloaded, ssh_alias, args.remote_dir)
                else:
                    assert drive_pdfs is not None
                    print(f"=== Syncing batch {batch_num} ({len(downloaded)} PDFs) -> {drive_pdfs} ===", flush=True)
                    sync_batch_drive(downloaded, drive_pdfs)
                release_batch(downloaded)
                done_ok.update(downloaded_slugs)
                total_ok += len(downloaded)
                print(f"=== Released batch {batch_num} from {out_dir} (total synced={total_ok}, failed={total_failed}) ===", flush=True)

            save_state(state_file, done_ok, failed, batch_num)

            if args.max_consecutive_errors > 0 and consec_err >= args.max_consecutive_errors:
                break
            if args.max_batches > 0 and batch_num >= args.max_batches:
                break

    print(f"Done: batches={batch_num} synced={total_ok} failed={total_failed}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
