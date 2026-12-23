# Portable Hindustani / Rekhta Downloader

Self-contained bundle to run the remaining book queue (`remaining_booklist.json`) on **Google Colab** or any Linux/macOS/Windows machine, syncing each completed PDF back to Lexar via Google Drive.

> **Important status note (2026-12-23):** `https://www.rekhta.org/EbookData/GetEbookPageIds/` has been returning **`HTTP 403`** on both Argon and the Mac mini since **14:46 CST (3:46 PM EST)** today. `batch_download.py` includes `--max-consecutive-errors` (default `10`) so it stops cleanly instead of burning through the queue if Colab receives `403` too.

## Files

- `batch_download.py` — multi-process downloader with `--sync-dir`, `--delete-after-sync`, and `--max-consecutive-errors`
- `rekhta-dl/rekhta_app.py`, `rekhta-dl/compress_pdf.py` — core downloader and lossless grayscale PDF compressor
- `remaining_booklist.json` — remaining books not present on Lexar or Obelix
- `requirements.txt` — Python dependencies (`requests`, `Pillow`, `pymupdf`)
- `colab_downloader.ipynb` — ready-to-run Google Colab notebook
- `sync_from_gdrive.py` — Mac mini script to pull completed PDFs from Google Drive straight into `/Volumes/Lexar/data/hindustani/pdfs/`

## Option 1: Run on Google Colab (syncs every completed book to Google Drive)

1. Open `colab_downloader.ipynb` in Google Colab directly from GitHub (`https://github.com/osama-website/hindustan/blob/main/colab_downloader.ipynb`) — or upload it manually.
   - If the repo is **private**, add a GitHub Personal Access Token (`repo` read scope) as a Colab Secret named `GITHUB_TOKEN`.
2. Run the cells in order:
   - Mounts Google Drive
   - Clones `osama-website/hindustan` to `/content/hindustan` and installs `requirements.txt`
   - Runs a single preflight check on one book URL (stops if `HTTP 403`)
   - Starts `batch_download.py` using fast local `/content/local_pdfs` + `/content/local_work` scratch and `--sync-dir /content/drive/MyDrive/hindustani_incoming --delete-after-sync` (each completed PDF and JSONL log entry is written atomically into Drive immediately)
3. On your **Mac mini**, run the Drive → Lexar pull script (reuses the existing OAuth token in `KhawateenDigest/drive_token.json`):

```bash
~/.venvs/driveocr/bin/python /Volumes/Lexar/data/hindustani/portable_downloader/sync_from_gdrive.py \
  --interval 60 --delete-after-verify
```

(`--delete-after-verify` moves each Drive copy to Trash only after checking exact byte size on Lexar, so your Google Drive doesn't fill up.)

## Option 2: Run on any other computer

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python3 batch_download.py \
  --booklist remaining_booklist.json \
  --out-dir ./pdfs \
  --work-dir ./work \
  --book-workers 2 --page-workers 3 --delay 0.1
```

Afterwards, copy `./pdfs/*.pdf` into `/Volumes/Lexar/data/hindustani/pdfs/` (for example with `rsync -av --ignore-existing ./pdfs/ macmini:/Volumes/Lexar/data/hindustani/pdfs/`).
