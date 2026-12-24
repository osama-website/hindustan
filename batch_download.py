#!/usr/bin/env python3
"""Self-contained parallel batch Rekhta PDF downloader with optional live sync to Google Drive / folder."""

import argparse
import contextlib
import io
import json
import os
import shutil
import signal
import sys
import time
from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, wait
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE_DIR / "rekhta-dl"))
import rekhta_app

_stop = False
_WORKER_SESSION = None


def disk_free_bytes(path: Path) -> int:
    return shutil.disk_usage(str(path)).free


def dir_size_bytes(path: Path) -> int:
    total = 0
    for root, _, files in os.walk(str(path)):
        for name in files:
            try:
                total += os.path.getsize(os.path.join(root, name))
            except OSError:
                pass
    return total


def load_or_init_state(state_path: Path, out_dir: Path) -> dict:
    if state_path.exists():
        return json.loads(state_path.read_text(encoding="utf-8"))
    free_now = disk_free_bytes(out_dir)
    state = {
        "initial_free_bytes": free_now,
        "min_free_bytes": free_now // 2,
        "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "status": "running",
    }
    state_path.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
    return state


def save_state(state_path: Path, state: dict) -> None:
    tmp = state_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, state_path)


def slug_from_url(url: str) -> str:
    return rekhta_app.safe_filename(url.rstrip("/").split("/")[-1])


def sync_completed_pdf(
    pdf_path: Path,
    sync_pdfs_dir: Path,
    sync_log_path: Path,
    record: dict,
    delete_after_sync: bool,
) -> int:
    """Copy a completed PDF into sync_pdfs_dir atomically and append the log record."""
    dest = sync_pdfs_dir / pdf_path.name
    tmp = sync_pdfs_dir / f".{pdf_path.name}.part"
    src_size = pdf_path.stat().st_size
    shutil.copyfile(str(pdf_path), str(tmp))
    dst_size = tmp.stat().st_size
    if dst_size != src_size or dst_size == 0:
        tmp.unlink(missing_ok=True)
        raise RuntimeError(f"Sync size mismatch for {pdf_path.name}: src={src_size} dst={dst_size}")
    os.replace(tmp, dest)
    with open(sync_log_path, "a", encoding="utf-8") as sf:
        sf.write(json.dumps(record, ensure_ascii=False) + "\n")
    if delete_after_sync:
        pdf_path.unlink(missing_ok=True)
    return dst_size


def download_one(
    entry: dict,
    out_dir_str: str,
    page_workers: int,
    delay: float,
    min_free_bytes: int,
    work_dir_str: str = "",
) -> dict:
    out_dir = Path(out_dir_str)
    work_dir = Path(work_dir_str) if work_dir_str else out_dir
    url = entry["url"]
    slug = slug_from_url(url)
    pdf_path = out_dir / f"{slug}.pdf"

    if pdf_path.exists() and pdf_path.stat().st_size > 0:
        return {"slug": slug, "url": url, "status": "skipped_exists", "bytes": pdf_path.stat().st_size}

    free_now = disk_free_bytes(out_dir)
    if free_now <= min_free_bytes:
        return {"slug": slug, "url": url, "status": "paused_disk_limit", "free_bytes": free_now}

    temp_dir = work_dir / f".tmp_{slug}"
    global _WORKER_SESSION
    if _WORKER_SESSION is None:
        _WORKER_SESSION = rekhta_app.build_session(pool_size=page_workers + 2)
    session = _WORKER_SESSION
    buf = io.StringIO()
    report = {}
    t0 = time.time()
    try:
        pages_hint = int(entry.get("pages") or 0)
        book_id_hint = entry.get("book_id") or None
        with contextlib.redirect_stdout(buf):
            ok = rekhta_app.download_book(
                url,
                pages_hint,
                session,
                str(temp_dir),
                workers=page_workers,
                delay=delay,
                compress=True,
                pdf_dir=str(out_dir),
                book_id=book_id_hint,
                allow_incomplete=True,
                extra_sweeps=4,
                report_out=report,
            )
        elapsed = time.time() - t0
        if ok and pdf_path.exists() and pdf_path.stat().st_size > 0:
            rec = {
                "slug": slug,
                "url": url,
                "status": "ok",
                "bytes": pdf_path.stat().st_size,
                "elapsed_s": round(elapsed, 1),
            }
            if report.get("partial"):
                rec["partial"] = True
                rec["valid_pages"] = report.get("valid_pages")
                rec["total_pages"] = report.get("total_pages")
                rec["missing_pages"] = report.get("missing_pages", [])
                rec["retry_sweeps"] = report.get("retry_sweeps", 0)
            return rec
        return {
            "slug": slug,
            "url": url,
            "status": "failed_incomplete",
            "elapsed_s": round(elapsed, 1),
            "tail": buf.getvalue().splitlines()[-5:],
        }
    except Exception as exc:
        return {
            "slug": slug,
            "url": url,
            "status": "failed_error",
            "error": str(exc),
            "elapsed_s": round(time.time() - t0, 1),
        }
    finally:
        if temp_dir.exists():
            shutil.rmtree(temp_dir, ignore_errors=True)


def main() -> int:
    global _stop
    ap = argparse.ArgumentParser(description="Portable parallel batch Rekhta PDF downloader.")
    ap.add_argument("--booklist", default=str(BASE_DIR / "remaining_booklist.json"))
    ap.add_argument("--out-dir", default=str(BASE_DIR / "pdfs"))
    ap.add_argument("--work-dir", default="", help="Optional local scratch directory for temp page images/state/log")
    ap.add_argument("--sync-dir", default="", help="Optional mounted sync root (e.g. /content/drive/MyDrive/hindustani_incoming)")
    ap.add_argument("--delete-after-sync", action="store_true", help="Remove local PDF copy after verifying it in --sync-dir")
    ap.add_argument("--book-workers", type=int, default=2)
    ap.add_argument("--page-workers", type=int, default=3)
    ap.add_argument("--delay", type=float, default=0.1)
    ap.add_argument("--limit", type=int, default=0, help="Max new books to attempt (0 = unlimited)")
    ap.add_argument("--max-dir-gb", type=float, default=0.0, help="Pause when out-dir reaches this many GiB (0 = no cap)")
    ap.add_argument("--max-consecutive-errors", type=int, default=10, help="Pause cleanly after this many consecutive failures (0 = disabled)")
    ap.add_argument("--skip-slugs-file", default="", help="Optional newline-delimited slugs already downloaded elsewhere")
    ap.add_argument("--defer-slugs-file", default="", help="Optional newline-delimited slugs to try after untried books")
    ap.add_argument("--state-file", default="", help="Optional custom state JSON path")
    ap.add_argument("--log-file", default="", help="Optional custom JSONL log path")
    ap.add_argument("--min-free-gb", type=float, default=2.0, help="Pause when free space drops to this many GiB (0 = 50%% of initial free)")
    ap.add_argument("--retry-errors", action="store_true", help="Do not skip slugs marked failed_error in previous log")
    args = ap.parse_args()

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    work_dir = Path(args.work_dir) if args.work_dir else out_dir
    work_dir.mkdir(parents=True, exist_ok=True)
    state_path = Path(args.state_file) if args.state_file else (work_dir / "batch_state.json")
    log_path = Path(args.log_file) if args.log_file else (work_dir / "batch_log.jsonl")

    sync_pdfs_dir = None
    sync_log_path = None
    if args.sync_dir:
        sync_root = Path(args.sync_dir)
        sync_pdfs_dir = sync_root / "pdfs"
        sync_pdfs_dir.mkdir(parents=True, exist_ok=True)
        sync_log_path = sync_root / "batch_log.jsonl"
        print(f"Live sync enabled -> {sync_pdfs_dir} (delete_after_sync={args.delete_after_sync})", flush=True)

    state = load_or_init_state(state_path, out_dir)
    if args.min_free_gb > 0:
        min_free = int(args.min_free_gb * 1024**3)
        state["min_free_bytes"] = min_free
    else:
        min_free = int(state["min_free_bytes"])
    init_free = int(state["initial_free_bytes"])
    max_dir_bytes = int(args.max_dir_gb * 1024**3) if args.max_dir_gb > 0 else 0
    current_dir_bytes = dir_size_bytes(out_dir)
    state["max_dir_bytes"] = max_dir_bytes
    print(
        f"Disk guard: initial_free={init_free / 1024**3:.2f} GiB, "
        f"pause_below={min_free / 1024**3:.2f} GiB, "
        f"current_free={disk_free_bytes(out_dir) / 1024**3:.2f} GiB | "
        f"dir_cap={max_dir_bytes / 1024**3:.2f} GiB, current_dir={current_dir_bytes / 1024**3:.2f} GiB",
        flush=True,
    )

    books = json.loads(Path(args.booklist).read_text(encoding="utf-8"))
    print(f"Loaded {len(books)} books from {args.booklist}", flush=True)

    seen_ok = set()
    seen_failed = set()
    for lp in [log_path] + ([sync_log_path] if sync_log_path else []):
        if not lp.exists():
            continue
        with open(lp, encoding="utf-8") as lf:
            for line in lf:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                    if rec.get("status") == "ok":
                        seen_ok.add(rec.get("slug"))
                    elif rec.get("status") == "failed_error":
                        seen_failed.add(rec.get("slug"))
                except Exception:
                    pass
    if seen_ok:
        print(f"Skipping {len(seen_ok)} already-completed slug(s) from log(s)", flush=True)
    if seen_failed and not args.retry_errors:
        print(f"Skipping {len(seen_failed)} previously errored slug(s) (pass --retry-errors to retry)", flush=True)

    def handle_sig(*_):
        global _stop
        print("\nSignal received; draining active book downloads...", flush=True)
        _stop = True

    signal.signal(signal.SIGINT, handle_sig)
    signal.signal(signal.SIGTERM, handle_sig)

    skip_slugs = set()
    if args.skip_slugs_file and Path(args.skip_slugs_file).exists():
        skip_slugs = {s.strip() for s in Path(args.skip_slugs_file).read_text(encoding="utf-8").splitlines() if s.strip()}
        print(f"Loaded {len(skip_slugs)} external skip slug(s)", flush=True)

    defer_slugs = set()
    if args.defer_slugs_file and Path(args.defer_slugs_file).exists():
        defer_slugs = {s.strip() for s in Path(args.defer_slugs_file).read_text(encoding="utf-8").splitlines() if s.strip()}
        print(f"Loaded {len(defer_slugs)} deferred slug(s)", flush=True)

    pending_primary = []
    pending_deferred = []
    skipped_existing = 0
    for entry in books:
        slug = slug_from_url(entry["url"])
        pdf_path = out_dir / f"{slug}.pdf"
        sync_path = (sync_pdfs_dir / f"{slug}.pdf") if sync_pdfs_dir else None
        if (
            slug in skip_slugs
            or slug in seen_ok
            or (pdf_path.exists() and pdf_path.stat().st_size > 0)
            or (sync_path is not None and sync_path.exists() and sync_path.stat().st_size > 0)
        ):
            skipped_existing += 1
            continue
        if not args.retry_errors and slug in seen_failed:
            continue
        if slug in defer_slugs:
            pending_deferred.append(entry)
        else:
            pending_primary.append(entry)
    pending = pending_primary + pending_deferred
    if args.limit > 0:
        pending = pending[: args.limit]
    print(f"Skipped existing={skipped_existing}, queued={len(pending)} (primary={len(pending_primary)}, deferred={len(pending_deferred)})", flush=True)

    ok = 0
    failed = 0
    consecutive_errors = 0
    idx = 0
    pause_reason = None
    state["status"] = "running"
    save_state(state_path, state)

    def handle_result(res: dict, lf) -> None:
        nonlocal ok, failed, consecutive_errors, current_dir_bytes, pause_reason
        global _stop
        lf.write(json.dumps(res, ensure_ascii=False) + "\n")
        lf.flush()
        st = res["status"]
        if st == "ok":
            ok += 1
            consecutive_errors = 0
            pdf_path = out_dir / f"{res['slug']}.pdf"
            sync_note = ""
            if sync_pdfs_dir is not None and sync_log_path is not None and pdf_path.exists():
                try:
                    sync_completed_pdf(pdf_path, sync_pdfs_dir, sync_log_path, res, args.delete_after_sync)
                    sync_note = " | synced"
                except Exception as exc:
                    sync_note = f" | SYNC_FAIL: {exc}"
            if not args.delete_after_sync:
                current_dir_bytes += int(res.get("bytes", 0))
            if ok % 50 == 0:
                current_dir_bytes = dir_size_bytes(out_dir)
            free_gb = disk_free_bytes(out_dir) / 1024**3
            size_mb = res["bytes"] / 1024**2
            partial_note = ""
            if res.get("partial"):
                mp = res.get("missing_pages", [])
                mp_txt = f"{mp[:10]}{'...' if len(mp) > 10 else ''}"
                partial_note = (
                    f" [PARTIAL {res.get('valid_pages')}/{res.get('total_pages')}, "
                    f"sweeps={res.get('retry_sweeps')}, missing={mp_txt}]"
                )
                with open(work_dir / "partial_books.jsonl", "a", encoding="utf-8") as pf:
                    pf.write(json.dumps(res, ensure_ascii=False) + "\n")
            print(
                f"[ok={ok} failed={failed} idx={idx}/{len(pending)}] "
                f"{res['slug']} ({size_mb:.2f} MB in {res['elapsed_s']}s){partial_note}{sync_note} | "
                f"dir={current_dir_bytes / 1024**3:.2f} GiB | free={free_gb:.2f} GiB",
                flush=True,
            )
        elif st == "paused_disk_limit":
            pause_reason = "paused_disk_limit"
            _stop = True
        elif st == "skipped_exists":
            pass
        else:
            failed += 1
            consecutive_errors += 1
            print(
                f"[ok={ok} failed={failed} idx={idx}/{len(pending)}] "
                f"FAILED {res['slug']}: {res.get('error') or res.get('tail')}",
                flush=True,
            )
            if args.max_consecutive_errors > 0 and consecutive_errors >= args.max_consecutive_errors:
                print(
                    f"[PAUSE] Reached {consecutive_errors} consecutive failures; stopping cleanly so remaining books stay queued.",
                    flush=True,
                )
                pause_reason = "paused_consecutive_errors"
                _stop = True

    with ProcessPoolExecutor(max_workers=args.book_workers) as pool, open(
        log_path, "a", encoding="utf-8"
    ) as lf:
        active = set()
        while (idx < len(pending) or active) and not _stop:
            while len(active) < args.book_workers and idx < len(pending) and not _stop:
                free_now = disk_free_bytes(out_dir)
                if free_now <= min_free:
                    print(
                        f"[PAUSE] Free space {free_now / 1024**3:.2f} GiB <= floor {min_free / 1024**3:.2f} GiB. Stopping new downloads.",
                        flush=True,
                    )
                    pause_reason = "paused_disk_limit"
                    _stop = True
                    break
                if max_dir_bytes > 0 and current_dir_bytes >= max_dir_bytes:
                    current_dir_bytes = dir_size_bytes(out_dir)
                    if current_dir_bytes >= max_dir_bytes:
                        print(
                            f"[PAUSE] Folder size {current_dir_bytes / 1024**3:.2f} GiB >= cap {max_dir_bytes / 1024**3:.2f} GiB. Stopping new downloads.",
                            flush=True,
                        )
                        pause_reason = "paused_size_limit"
                        _stop = True
                        break
                entry = pending[idx]
                idx += 1
                fut = pool.submit(
                    download_one, entry, str(out_dir), args.page_workers, args.delay, min_free, str(work_dir)
                )
                active.add(fut)

            if not active:
                break

            done_futs, active = wait(active, return_when=FIRST_COMPLETED)
            for fut in done_futs:
                handle_result(fut.result(), lf)

        if active:
            for fut in active:
                handle_result(fut.result(), lf)

    final_free = disk_free_bytes(out_dir)
    final_dir_bytes = dir_size_bytes(out_dir)
    if pause_reason:
        state["status"] = pause_reason
    elif final_free <= min_free:
        state["status"] = "paused_disk_limit"
    elif max_dir_bytes > 0 and final_dir_bytes >= max_dir_bytes:
        state["status"] = "paused_size_limit"
    elif _stop:
        state["status"] = "paused_signal"
    else:
        state["status"] = "completed"
    state["last_free_bytes"] = final_free
    state["last_dir_bytes"] = final_dir_bytes
    state["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    save_state(state_path, state)
    print(
        f"Summary: ok={ok} failed={failed} status={state['status']} "
        f"dir={final_dir_bytes / 1024**3:.2f} GiB free={final_free / 1024**3:.2f} GiB",
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
