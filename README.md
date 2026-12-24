# Portable Hindustani / Rekhta Downloader

Self-contained repo (`osama-website/hindustan`) to download the remaining book queue (`remaining_booklist.json`, **4,308 books**) from **Google Colab** or any computer and sync completed PDFs back to Lexar — including an `obelix:8766`-style coordinator server with a live status dashboard.

> **Status note (2026-12-23):** `https://www.rekhta.org/EbookData/GetEbookPageIds/` has been returning **`HTTP 403`** on both Argon and the Mac mini since **14:46 CST (3:46 PM EST)** today. Both `run_worker.py` and `batch_download.py` stop cleanly after `--max-consecutive-errors 10`.

## Files

- `batch_sync_worker.py` — downloads a **set of 5 undone books** into `/tmp`, syncs the batch (`--mode rsync`, `--mode coordinator`, or `--mode drive`), releases `/tmp`, and moves to the next set of 5
- `colab_sync.py` — one-command Colab entrypoint (`--mode drive` or `--mode rsync` to Obelix / Mac mini)
- `coordinator.py` — zero-dependency HTTP coordinator + dark-mode live status dashboard (`/` and `/status`), patterned after `obelix:8766`
- `run_worker.py` — single-command worker supporting **Coordinator**, **Google Drive**, and **direct `rsync`** sync modes
- `batch_download.py` — multi-process batch downloader with `--sync-dir`, `--delete-after-sync`, and `--max-consecutive-errors`
- `rekhta-dl/rekhta_app.py`, `rekhta-dl/compress_pdf.py` — core downloader and lossless grayscale PDF compressor
- `remaining_booklist.json` — remaining books not present on Lexar or Obelix
- `colab_downloader.ipynb` — ready-to-run Google Colab notebook
- `sync_from_gdrive.py` — Mac mini script to pull completed PDFs from Google Drive straight into `/Volumes/Lexar/data/hindustani/pdfs/`
- `requirements.txt` — `requests`, `Pillow`, `pymupdf`

## Mode 1: Coordinator server (like `obelix:8766`)

1. Start the coordinator on **Obelix** (or behind HTTPS/tunnel):
   ```bash
   export COORDINATOR_TOKEN="pick-a-long-random-secret"
   python3 coordinator.py \
     --port 8768 \
     --pdfs-dir /home/data/hussam/hindustani \
     --booklist remaining_booklist.json
   ```
   Open `http://obelix.cs.uiowa.edu:8768/` for the live status dashboard (`/status` for JSON).
   *(Because `coordinator.py` scans `--pdfs-dir` on startup, anything already on Obelix is automatically skipped.)*
2. Run one or more workers on **Colab** or any laptop:
   ```bash
   pip install -r requirements.txt
   python3 run_worker.py \
     --coordinator http://obelix.cs.uiowa.edu:8768 \
     --token "$COORDINATOR_TOKEN" \
     --worker colab-1 \
     --delete-after-sync
   ```
3. On the **Mac mini**, mirror new PDFs from Obelix to Lexar:
   ```bash
   rsync -av --ignore-existing --include='/*.pdf' --exclude='*' \
     obelix:/home/data/hussam/hindustani/ /Volumes/Lexar/data/hindustani/pdfs/
   ```

## Mode 2: Google Drive sync (no open port needed)

1. Open `colab_downloader.ipynb` in Google Colab (for a private repo, add a read-only fine-grained PAT as Colab Secret **`GITHUB_TOKEN`**) and leave `COORDINATOR_URL = ''`.
2. Every finished PDF is copied atomically to `My Drive/hindustani_incoming/pdfs/`.
3. On the **Mac mini**, pull and verify onto Lexar:
   ```bash
   ~/.venvs/driveocr/bin/python /Volumes/Lexar/data/hindustani/portable_downloader/sync_from_gdrive.py \
     --interval 60 --delete-after-verify
   ```

## Mode 3: Direct `rsync` (from any machine with SSH access to Lexar)

```bash
python3 run_worker.py \
  --rsync-dest user@host:/Volumes/Lexar/data/hindustani/pdfs/ \
  --delete-after-sync
```
