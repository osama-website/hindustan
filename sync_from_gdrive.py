#!/usr/bin/env python3
"""Pull downloaded Rekhta PDFs from a Google Drive folder onto Lexar atomically.

Reuses the existing Google Drive OAuth token used by ocr_drive_books.py
(/Users/osama-macmini/Desktop/Other/KhawateenDigest/drive_token.json).

Examples:
  # One-shot pull (keeps files on Drive):
  ~/.venvs/driveocr/bin/python sync_from_gdrive.py --once

  # Continuous sync every 60s, removing Drive copies after byte-size verification:
  ~/.venvs/driveocr/bin/python sync_from_gdrive.py --interval 60 --delete-after-verify
"""

import argparse
import io
import os
import signal
import sys
import time
from pathlib import Path

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseDownload

SCOPES = ["https://www.googleapis.com/auth/drive"]
_stop = False


def load_creds(token_path: str) -> Credentials:
    creds = Credentials.from_authorized_user_file(token_path, SCOPES)
    if creds.expired and creds.refresh_token:
        creds.refresh(Request())
        Path(token_path).write_text(creds.to_json(), encoding="utf-8")
    return creds


def find_folder(service, path_parts: list[str]) -> str | None:
    parent = "root"
    for part in path_parts:
        escaped = part.replace("'", "\\'")
        q = (
            f"name = '{escaped}' and '{parent}' in parents "
            "and mimeType = 'application/vnd.google-apps.folder' and trashed = false"
        )
        res = service.files().list(q=q, fields="files(id, name)", pageSize=20).execute()
        files = res.get("files", [])
        if not files:
            return None
        parent = files[0]["id"]
    return parent


def list_pdfs(service, folder_id: str) -> list[dict]:
    files = []
    page_token = None
    while True:
        res = service.files().list(
            q=f"'{folder_id}' in parents and trashed = false and name contains '.pdf'",
            fields="nextPageToken, files(id, name, size)",
            pageSize=500,
            pageToken=page_token,
        ).execute()
        for f in res.get("files", []):
            if f["name"].lower().endswith(".pdf"):
                files.append(f)
        page_token = res.get("nextPageToken")
        if not page_token:
            break
    return sorted(files, key=lambda x: x["name"])


def download_file(service, file_id: str, dest_path: Path, expected_size: int | None) -> int:
    tmp_path = dest_path.with_suffix(".pdf.part")
    with open(tmp_path, "wb") as fh:
        req = service.files().get_media(fileId=file_id)
        downloader = MediaIoBaseDownload(fh, req, chunksize=8 * 1024 * 1024)
        done = False
        while not done:
            _, done = downloader.next_chunk()
    actual_size = tmp_path.stat().st_size
    if actual_size == 0:
        tmp_path.unlink(missing_ok=True)
        raise RuntimeError("Downloaded 0 bytes")
    if expected_size is not None and actual_size != expected_size:
        tmp_path.unlink(missing_ok=True)
        raise RuntimeError(f"Size mismatch: got {actual_size}, expected {expected_size}")
    os.replace(tmp_path, dest_path)
    return actual_size


def main() -> int:
    ap = argparse.ArgumentParser(description="Sync PDFs from Google Drive incoming folder to Lexar.")
    ap.add_argument(
        "--drive-folder",
        default="hindustani_incoming/pdfs",
        help="Path under My Drive where Colab writes completed PDFs",
    )
    ap.add_argument(
        "--dest-dir",
        default="/Volumes/Lexar/data/hindustani/pdfs",
        help="Local destination folder on Lexar",
    )
    ap.add_argument(
        "--token",
        default="/Users/osama-macmini/Desktop/Other/KhawateenDigest/drive_token.json",
    )
    ap.add_argument("--interval", type=int, default=60, help="Seconds between polls")
    ap.add_argument("--once", action="store_true", help="Run a single sync pass and exit")
    ap.add_argument(
        "--delete-after-verify",
        action="store_true",
        help="Move Drive copy to trash after verifying exact byte size on Lexar",
    )
    args = ap.parse_args()

    def on_sig(*_):
        global _stop
        print("\nStopping after current file...", flush=True)
        _stop = True

    signal.signal(signal.SIGINT, on_sig)
    signal.signal(signal.SIGTERM, on_sig)

    dest_dir = Path(args.dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    parts = [p for p in args.drive_folder.strip("/").split("/") if p]

    creds = load_creds(args.token)
    service = build("drive", "v3", credentials=creds, cache_discovery=False)

    while not _stop:
        if creds.expired and creds.refresh_token:
            creds.refresh(Request())
            Path(args.token).write_text(creds.to_json(), encoding="utf-8")

        folder_id = find_folder(service, parts)
        if folder_id is None:
            print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] Drive folder 'My Drive/{args.drive_folder}' not found yet", flush=True)
        else:
            remote_files = list_pdfs(service, folder_id)
            synced = 0
            skipped = 0
            for rf in remote_files:
                if _stop:
                    break
                name = rf["name"]
                fid = rf["id"]
                expected = int(rf["size"]) if "size" in rf and rf["size"] is not None else None
                dest = dest_dir / name
                if dest.exists() and dest.stat().st_size > 0:
                    if expected is None or dest.stat().st_size == expected:
                        skipped += 1
                        if args.delete_after_verify:
                            service.files().update(fileId=fid, body={"trashed": True}).execute()
                        continue
                try:
                    sz = download_file(service, fid, dest, expected)
                    synced += 1
                    print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] synced {name} ({sz / 1024**2:.2f} MB)", flush=True)
                    if args.delete_after_verify:
                        service.files().update(fileId=fid, body={"trashed": True}).execute()
                except Exception as exc:
                    print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] FAIL {name}: {exc}", flush=True)
            print(
                f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] pass done: remote={len(remote_files)} synced={synced} skipped={skipped}",
                flush=True,
            )

        if args.once or _stop:
            break
        for _ in range(args.interval):
            if _stop:
                break
            time.sleep(1)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
