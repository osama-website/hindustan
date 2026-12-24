#!/usr/bin/env python3
"""One-command Colab entrypoint: installs deps, checks target/preflight, downloads & syncs PDFs.

Examples:
  # Sync straight to Google Drive (works anywhere, no open SSH port needed):
  python3 colab_sync.py --mode drive

  # Sync directly to Obelix via rsync/SSH:
  python3 colab_sync.py --mode rsync

  # Sync directly to any SSH-reachable host (e.g., Mac mini via tunnel/Tailscale):
  python3 colab_sync.py --mode rsync --host YOUR_HOST --port 22 --user osama-macmini \
    --dest /Volumes/Lexar/data/hindustani/pdfs/
"""

import argparse
import json
import os
import socket
import subprocess
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent


def get_secret(name: str) -> str | None:
    val = os.environ.get(name)
    if val:
        return val
    try:
        from google.colab import userdata  # type: ignore
        return userdata.get(name)
    except Exception:
        return None


def install_deps(need_rsync: bool) -> None:
    if need_rsync and os.path.exists("/usr/bin/apt-get"):
        subprocess.check_call(["apt-get", "-qq", "update"])
        subprocess.check_call(["apt-get", "-qq", "install", "-y", "rsync", "openssh-client"])
    subprocess.check_call(
        [sys.executable, "-m", "pip", "install", "-q", "-r", str(BASE_DIR / "requirements.txt")]
    )


def preflight_check(booklist_path: Path) -> None:
    import requests
    sample = json.loads(booklist_path.read_text(encoding="utf-8"))[0]
    slug = sample["url"].rstrip("/").split("/")[-1]
    r = requests.get(
        f"https://www.rekhta.org/EbookData/GetEbookPageIds/?slug={slug}&lang=1&from=0&count=50",
        headers={
            "User-Agent": (
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
            ),
            "Referer": sample["url"],
            "Accept": "application/json, text/javascript, */*; q=0.01",
            "X-Requested-With": "XMLHttpRequest",
        },
        timeout=15,
    )
    print(f"Preflight {slug}: HTTP {r.status_code} ({len(r.content)} bytes)", flush=True)
    if r.status_code != 200:
        raise SystemExit(f"Rekhta returned HTTP {r.status_code}; stopping before batch run.")


def setup_ssh_alias(host: str, port: int, user: str) -> str:
    print(f"Testing TCP {host}:{port}...", flush=True)
    try:
        with socket.create_connection((host, port), timeout=8):
            print("TCP reachable!", flush=True)
    except OSError as exc:
        raise SystemExit(
            f"Cannot reach {host}:{port} ({exc}). "
            "UIowa blocks non-VPN SSH to obelix; re-run with '--mode drive' "
            "or pass a publicly reachable --host/--port."
        )

    ssh_dir = Path.home() / ".ssh"
    ssh_dir.mkdir(mode=0o700, exist_ok=True)
    key_path = ssh_dir / "id_lexar_target"
    priv_key = get_secret("SSH_PRIVATE_KEY")
    if priv_key:
        key_path.write_text(priv_key.strip() + "\n", encoding="utf-8")
    elif not key_path.exists():
        from google.colab import files  # type: ignore
        print("Upload your SSH private key file (e.g., id_ed25519):", flush=True)
        uploaded = files.upload()
        first = next(iter(uploaded))
        key_path.write_bytes(uploaded[first])
    os.chmod(key_path, 0o600)

    cfg_path = ssh_dir / "config"
    block = (
        "Host lexar_target\n"
        f"    HostName {host}\n"
        f"    Port {port}\n"
        f"    User {user}\n"
        f"    IdentityFile {key_path}\n"
        "    IdentitiesOnly yes\n"
        "    StrictHostKeyChecking accept-new\n"
        "    ServerAliveInterval 30\n"
    )
    existing = cfg_path.read_text(encoding="utf-8") if cfg_path.exists() else ""
    if "Host lexar_target\n" not in existing:
        cfg_path.write_text(existing + ("\n" if existing else "") + block, encoding="utf-8")
        os.chmod(cfg_path, 0o600)

    subprocess.check_call(
        ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "lexar_target", "echo SSH_OK"]
    )
    return "lexar_target"


def main() -> int:
    ap = argparse.ArgumentParser(description="One-command Colab runner for Hindustani PDF downloads.")
    ap.add_argument("--mode", choices=["drive", "rsync"], default="drive")
    ap.add_argument("--host", default="obelix.cs.uiowa.edu")
    ap.add_argument("--port", type=int, default=2222)
    ap.add_argument("--user", default="sarmad")
    ap.add_argument("--dest", default="/home/data/hussam/hindustani/")
    ap.add_argument("--drive-dir", default="/content/drive/MyDrive/hindustani_incoming")
    ap.add_argument("--out-dir", default="/content/local_pdfs" if Path("/content").exists() else str(BASE_DIR / "pdfs"))
    ap.add_argument("--work-dir", default="/content/local_work" if Path("/content").exists() else str(BASE_DIR / "work"))
    ap.add_argument("--book-workers", type=int, default=2)
    ap.add_argument("--page-workers", type=int, default=3)
    ap.add_argument("--delay", type=float, default=0.1)
    ap.add_argument("--max-consecutive-errors", type=int, default=10)
    ap.add_argument("--min-free-gb", type=float, default=5.0)
    ap.add_argument("--skip-preflight", action="store_true")
    args = ap.parse_args()

    booklist = BASE_DIR / "remaining_booklist.json"
    install_deps(need_rsync=(args.mode == "rsync"))

    cmd = [
        sys.executable, "-u", str(BASE_DIR / "run_worker.py"),
        "--booklist", str(booklist),
        "--out-dir", args.out_dir,
        "--work-dir", args.work_dir,
        "--delete-after-sync",
        "--book-workers", str(args.book_workers),
        "--page-workers", str(args.page_workers),
        "--delay", str(args.delay),
        "--max-consecutive-errors", str(args.max_consecutive_errors),
        "--min-free-gb", str(args.min_free_gb),
    ]

    if args.mode == "rsync":
        alias = setup_ssh_alias(args.host, args.port, args.user)
        dest = args.dest if args.dest.endswith("/") else (args.dest + "/")
        cmd += ["--rsync-dest", f"{alias}:{dest}"]
    else:
        if Path("/content").exists() and not Path("/content/drive/MyDrive").exists():
            from google.colab import drive  # type: ignore
            drive.mount("/content/drive")
        os.makedirs(f"{args.drive_dir}/pdfs", exist_ok=True)
        cmd += ["--sync-dir", args.drive_dir]

    if not args.skip_preflight:
        preflight_check(booklist)

    return subprocess.call(cmd)


if __name__ == "__main__":
    raise SystemExit(main())
