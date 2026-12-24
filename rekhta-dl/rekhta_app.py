import argparse
import hashlib
import os
import queue
import re
import shutil
import sys
import threading
import time
from urllib.parse import urlparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from io import BytesIO

import requests
from PIL import Image
from requests.adapters import HTTPAdapter


# ==============================================================================
# CONSTANTS
# ==============================================================================

BLOCK_SIZE = 50
OFFSET = 16
SOURCE_MULTIPLIER = BLOCK_SIZE + OFFSET

DEFAULT_BOOK_URL = (
    "https://www.rekhta.org/ebooks/"
    "ruqaat-e-aalamgeer-volume-001-sultan-aurangzeb-alamgeer-ebooks"
)
DEFAULT_PAGES = 419
DEFAULT_WORKERS = 2
DEFAULT_DELAY = 0.5
DEFAULT_OUTPUT_DIR = "temp_rekhta_images"

REKHTA_HOSTS = {"rekhta.org", "www.rekhta.org"}


# ==============================================================================
# SESSION MANAGEMENT
# ==============================================================================

def build_session(pool_size=4):
    """Configure a requests.Session with connection pooling and browser headers."""
    session = requests.Session()

    adapter = HTTPAdapter(
        pool_connections=pool_size,
        pool_maxsize=pool_size,
        max_retries=0,
    )

    session.mount("https://", adapter)
    session.mount("http://", adapter)

    session.headers.update({
        "User-Agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/120.0.0.0 Safari/537.36"
        ),
        "Referer": "https://www.rekhta.org/",
        "Accept": "application/json, text/javascript, */*; q=0.01",
        "X-Requested-With": "XMLHttpRequest",
    })

    return session


# ==============================================================================
# HELPERS
# ==============================================================================

def safe_filename(value, max_len=200):
    """Convert a slug into a safe local filename within OS path-length limits."""
    value = value.strip()
    value = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", value)
    if len(value.encode("utf-8")) > max_len:
        digest = hashlib.sha1(value.encode("utf-8")).hexdigest()[:10]
        value = value[: max_len - 11].rstrip("_-.") + "_" + digest
    return value or "rekhta_book"


def validate_positive_int(value, name):
    if value <= 0:
        raise ValueError(f"{name} must be greater than zero")


def validate_download_options(workers, delay):
    if not 1 <= workers <= 8:
        raise ValueError("workers must be between 1 and 8")

    if delay < 0:
        raise ValueError("delay cannot be negative")


# ==============================================================================
# BOOK URL / METADATA
# ==============================================================================

def normalize_rekhta_url(book_url):
    """Normalize and validate a Rekhta e-book URL."""
    book_url = book_url.strip()

    if not book_url:
        raise ValueError("Rekhta e-book URL cannot be empty")

    if not re.match(r"^https?://", book_url, re.IGNORECASE):
        book_url = "https://" + book_url

    parsed = urlparse(book_url)
    host = (parsed.hostname or "").lower()

    if host not in REKHTA_HOSTS:
        raise ValueError(
            "URL must be a Rekhta.org e-book URL "
            f"(received host: {host or 'unknown'})"
        )

    if not parsed.path or parsed.path == "/":
        raise ValueError("URL does not contain an e-book path")

    if "/ebooks/detail/" in parsed.path:
        parsed = parsed._replace(path=parsed.path.replace("/ebooks/detail/", "/ebooks/", 1))
        book_url = parsed.geturl()

    return book_url


def extract_slug_from_url(book_url):
    """Extract the e-book slug from the final non-empty URL path component."""
    parsed = urlparse(book_url)
    parts = [part for part in parsed.path.split("/") if part]

    if not parts:
        raise ValueError("Could not determine the book slug from the URL")

    return parts[-1]


def extract_book_id(page_html):
    """
    Extract the Rekhta book UUID from the e-book HTML source.

    Rekhta has historically exposed values such as:
        var bookid = '...';
        var bookslug = '...';

    We accept several common quote/casing variations.
    """
    patterns = [
        r"""(?i)\bbookid\b\s*=\s*['"]([0-9a-f]{8}-[0-9a-f-]{27,36})['"]""",
        r"""(?i)\bbookid\b\s*:\s*['"]([0-9a-f]{8}-[0-9a-f-]{27,36})['"]""",
        r"""(?i)["']bookid["']\s*:\s*["']([0-9a-f]{8}-[0-9a-f-]{27,36})["']""",
        r"""(?i)\bbookId\b\s*=\s*['"]([0-9a-f]{8}-[0-9a-f-]{27,36})['"]""",
        r"""(?i)\bbookId\b\s*:\s*['"]([0-9a-f]{8}-[0-9a-f-]{27,36})['"]""",
    ]

    for pattern in patterns:
        match = re.search(pattern, page_html)
        if match:
            return match.group(1)

    raise ValueError(
        "Could not find the book UUID in the Rekhta page source. "
        "The site's page structure may have changed."
    )


def extract_initial_page_ids(page_html):
    """Extract embedded pageIds[i] entries from the Rekhta reader HTML."""
    initial = {}
    for idx_str, guid in re.findall(r'pageIds\[(\d+)\]\s*=\s*"([^"]+)"', page_html):
        initial[int(idx_str)] = guid
    return initial


def extract_total_pages(page_html):
    """Extract totalPageCount from Rekhta reader HTML."""
    m = re.search(r'var\s+totalPageCount\s*=\s*(\d+)', page_html)
    if m:
        return int(m.group(1))
    m2 = re.search(r'var\s+pages\s*=\s*\[(.*?)\];', page_html, re.S)
    if m2:
        pages = re.findall(r'"([^"]+)"', m2.group(1))
        if pages:
            return len(pages)
    raise ValueError("Could not detect totalPageCount in Rekhta page source.")


def resolve_book_metadata(book_url, session):
    """
    Fetch a Rekhta e-book page and automatically determine:

      - book ID / UUID from the HTML source
      - book slug from the URL
      - initial embedded page IDs (e.g. pages 0..8)
      - total page count from the HTML source

    Returns:
        (book_id, book_slug, initial_page_ids, total_pages)
    """
    book_url = normalize_rekhta_url(book_url)
    book_slug = extract_slug_from_url(book_url)

    print(f"[*] Inspecting Rekhta URL: {book_url}")
    print(f"[*] Detected book slug: {book_slug}")
    print("[*] Looking up book UUID from page source...")

    response = session.get(book_url, timeout=20)
    response.raise_for_status()

    book_id = extract_book_id(response.text)
    initial_page_ids = extract_initial_page_ids(response.text)
    detected_pages = extract_total_pages(response.text)

    print(f"[+] Detected book UUID: {book_id} ({detected_pages} pages)")
    if initial_page_ids:
        print(f"[+] Extracted {len(initial_page_ids)} embedded page ID(s) from HTML")

    return book_id, book_slug, initial_page_ids, detected_pages


# ==============================================================================
# IMAGE RECONSTRUCTION & PAGE PROCESSING
# ==============================================================================

def reconstruct_image(scrambled_img_bytes, mapping_data, output_path):
    """
    Reassemble scrambled 50x50 tiles into the correct orientation.

    The mapping is expected to contain entries in mapping_data["Sub"],
    with source tile coordinates X1/Y1 and destination coordinates X2/Y2.
    """

    if not isinstance(mapping_data, dict):
        raise ValueError("Mapping payload is not a JSON object")

    blocks = mapping_data.get("Sub")

    if not isinstance(blocks, list) or not blocks:
        raise ValueError("Mapping does not contain a valid 'Sub' list")

    with Image.open(BytesIO(scrambled_img_bytes)) as scrambled_img:
        scrambled_img = scrambled_img.convert("RGB")

        # Prefer dimensions explicitly supplied by Rekhta.
        width = mapping_data.get("PageWidth")
        height = mapping_data.get("PageHeight")

        # If dimensions are missing, infer them from destination coordinates.
        if width is None or height is None:
            max_x = 0
            max_y = 0

            for block in blocks:
                try:
                    dx = int(block["X2"])
                    dy = int(block["Y2"])
                except (KeyError, TypeError, ValueError) as exc:
                    raise ValueError(f"Invalid mapping block: {block}") from exc

                max_x = max(max_x, dx * BLOCK_SIZE + BLOCK_SIZE)
                max_y = max(max_y, dy * BLOCK_SIZE + BLOCK_SIZE)

            width = max_x if width is None else width
            height = max_y if height is None else height

        try:
            width = int(width)
            height = int(height)
        except (TypeError, ValueError) as exc:
            raise ValueError(
                f"Invalid page dimensions: {width} x {height}"
            ) from exc

        if width <= 0 or height <= 0:
            raise ValueError(f"Invalid page dimensions: {width} x {height}")

        final_img = Image.new("RGB", (width, height), "white")

        for block in blocks:
            try:
                sx = int(block["X1"]) * SOURCE_MULTIPLIER
                sy = int(block["Y1"]) * SOURCE_MULTIPLIER
                dx = int(block["X2"]) * BLOCK_SIZE
                dy = int(block["Y2"]) * BLOCK_SIZE
            except (KeyError, TypeError, ValueError) as exc:
                raise ValueError(f"Invalid mapping block: {block}") from exc

            # Ignore destination tiles completely outside the page.
            if dx >= width or dy >= height:
                continue

            # Ensure the destination crop does not exceed page dimensions.
            tile_width = min(BLOCK_SIZE, width - dx)
            tile_height = min(BLOCK_SIZE, height - dy)

            if tile_width <= 0 or tile_height <= 0:
                continue

            # The source image should contain the full 50x50 tile.
            if sx < 0 or sy < 0:
                raise ValueError(
                    f"Invalid source coordinates: ({sx}, {sy})"
                )

            if sx + tile_width > scrambled_img.width:
                raise ValueError(
                    f"Source tile exceeds image width: "
                    f"x={sx}, width={scrambled_img.width}"
                )

            if sy + tile_height > scrambled_img.height:
                raise ValueError(
                    f"Source tile exceeds image height: "
                    f"y={sy}, height={scrambled_img.height}"
                )

            tile = scrambled_img.crop(
                (sx, sy, sx + tile_width, sy + tile_height)
            )

            final_img.paste(tile, (dx, dy))

        # Write atomically. A partially written JPEG must never be treated
        # as a completed cached page.
        temp_path = output_path + ".part"

        try:
            final_img.save(temp_path, format="JPEG", quality=95)
            final_img.close()

            # Validate the file before replacing the final target.
            with Image.open(temp_path) as check:
                check.verify()

            os.replace(temp_path, output_path)

        finally:
            if os.path.exists(temp_path):
                try:
                    os.remove(temp_path)
                except OSError:
                    pass


def process_single_page(
    book_id,
    page_num,
    pgid,
    session,
    output_dir,
    delay,
    max_retries=4,
):
    """
    Fetch layout JSON and scrambled image, reconstruct the page,
    and save it as a JPEG.

    Returns:
        (page_num, status)
    """

    filename = f"{page_num:03d}.jpg"
    target_path = os.path.join(output_dir, f"page_{filename}")

    # Valid cached page.
    if os.path.exists(target_path) and os.path.getsize(target_path) > 0:
        try:
            with Image.open(target_path) as img:
                img.verify()
            return page_num, "skipped (cached)"
        except Exception:
            # Corrupt cached image; remove it and download again.
            try:
                os.remove(target_path)
            except OSError:
                pass

    json_url = "https://www.rekhta.org/EbookData/GetEbookFromApi/"
    img_url = f"https://ebooksapi.rekhta.org/images/{book_id}/{filename}"

    json_params = {
        "bkId": book_id,
        "pgIdx": page_num,
        "pgid": pgid,
    }

    last_error = None

    for attempt in range(1, max_retries + 1):
        try:
            current_timeout = 15 * attempt

            # ------------------------------------------------------------------
            # Fetch mapping JSON
            # ------------------------------------------------------------------
            json_resp = session.get(
                json_url,
                params=json_params,
                timeout=current_timeout,
            )
            json_resp.raise_for_status()

            mapping = json_resp.json()

            if not isinstance(mapping, dict) or not mapping.get("Sub"):
                raise ValueError("Empty or invalid mapping payload")

            # ------------------------------------------------------------------
            # Fetch scrambled image
            # ------------------------------------------------------------------
            img_resp = session.get(
                img_url,
                timeout=current_timeout,
            )
            img_resp.raise_for_status()

            if not img_resp.content:
                raise ValueError("Downloaded image is empty")

            # ------------------------------------------------------------------
            # Reconstruct page
            # ------------------------------------------------------------------
            reconstruct_image(
                img_resp.content,
                mapping,
                target_path,
            )

            if delay > 0:
                time.sleep(delay)

            return page_num, "ok"

        except Exception as exc:
            last_error = exc

            if attempt < max_retries:
                # Longer backoff on rate-limit / gateway errors
                msg = str(exc)
                if "429" in msg or "502" in msg or "503" in msg or "504" in msg:
                    time.sleep(max(12, 4 * (2 ** attempt)))
                else:
                    time.sleep(2 ** attempt)

    return page_num, f"failed ({last_error})"


# ==============================================================================
# PDF CREATION & CLEANUP
# ==============================================================================

def generate_images(file_list):
    """
    Generate RGB PIL images sequentially.

    Each source file is closed immediately after conversion so that the
    number of open file descriptors remains small.
    """
    for file_path in file_list:
        with Image.open(file_path) as img:
            yield img.convert("RGB")


def get_page_number(file_path):
    """Extract the numeric page number from page_NNN.jpg."""
    base = os.path.splitext(os.path.basename(file_path))[0]

    if not base.startswith("page_"):
        return None

    try:
        return int(base[5:])
    except ValueError:
        return None


def collect_page_files(output_dir):
    """Return page JPEGs sorted numerically."""
    image_files = []

    for filename in os.listdir(output_dir):
        if not filename.startswith("page_"):
            continue

        if not filename.lower().endswith(".jpg"):
            continue

        number = get_page_number(filename)

        if number is not None:
            image_files.append(
                os.path.join(output_dir, filename)
            )

    image_files.sort(key=lambda path: get_page_number(path))

    return image_files


def verify_all_pages(output_dir, total_pages):
    """
    Verify that every expected page exists and is a valid JPEG.

    Returns:
        (True, []) on success
        (False, missing_or_invalid_pages) otherwise
    """

    problems = []

    for page_num in range(1, total_pages + 1):
        path = os.path.join(
            output_dir,
            f"page_{page_num:03d}.jpg",
        )

        if not os.path.exists(path):
            problems.append(page_num)
            continue

        if os.path.getsize(path) == 0:
            problems.append(page_num)
            continue

        try:
            with Image.open(path) as img:
                img.verify()
        except Exception:
            problems.append(page_num)

    return not problems, problems


_LUT_GRAY8 = [
    255 if x >= 195 else (0 if x <= 45 else ((x // 36) * 36))
    for x in range(256)
]


def build_compressed_pdf_from_images(image_files, final_pdf_path, expected_pages):
    """
    Build a losslessly compressed PDF directly from page JPEGs using C-level
    PIL LUT quantization (8-level cleaned grayscale PNG for body pages, color
    JPEG q=75 for front/back covers), avoiding any intermediate raw PDF.
    """
    import pymupdf

    total = len(image_files)
    tmp_pdf_path = f"{final_pdf_path}.compress.part"
    out_doc = pymupdf.open()

    try:
        for i, img_path in enumerate(image_files):
            buf = BytesIO()
            with Image.open(img_path) as im:
                w, h = im.size
                if i == 0 or i == total - 1:
                    im.convert("RGB").save(buf, format="JPEG", quality=75)
                else:
                    im.convert("L").point(_LUT_GRAY8).save(buf, format="PNG")
            new_page = out_doc.new_page(width=w, height=h)
            new_page.insert_image(new_page.rect, stream=buf.getvalue())

        out_doc.save(tmp_pdf_path, garbage=4, deflate=True)
        out_doc.close()

        verify_doc = pymupdf.open(tmp_pdf_path)
        actual_pages = len(verify_doc)
        verify_doc.close()
        if actual_pages != expected_pages:
            raise ValueError(
                f"Compressed PDF page count mismatch: expected {expected_pages}, got {actual_pages}"
            )

        os.replace(tmp_pdf_path, final_pdf_path)
    finally:
        if os.path.exists(tmp_pdf_path):
            try:
                os.remove(tmp_pdf_path)
            except OSError:
                pass


def create_pdf_and_cleanup(output_dir, slug, total_pages, compress=True, pdf_dir=".", allow_incomplete=False):
    """
    Create the PDF when all requested pages are present (or with whatever valid
    pages exist when allow_incomplete=True).

    When compress=True (default), writes the lossless grayscale-PNG PDF directly
    from the reconstructed page images, verifies page count, and removes the
    temporary image directory.
    """

    print(f"\n[*] Verifying downloaded pages...")

    complete, problems = verify_all_pages(
        output_dir,
        total_pages,
    )

    if not complete and not allow_incomplete:
        print(
            f"[!] Cannot create PDF: {len(problems)} page(s) "
            f"are missing or invalid."
        )

        if len(problems) <= 30:
            print(
                "[!] Problem pages: "
                + ", ".join(str(p) for p in problems)
            )
        else:
            print(
                "[!] First problem pages: "
                + ", ".join(str(p) for p in problems[:30])
                + " ..."
            )

        print(
            "[!] Temporary images have been preserved so the job can be "
            "retried."
        )

        return False

    image_files = collect_page_files(output_dir)

    if not image_files:
        print("[!] Cannot create PDF: 0 valid page images found.")
        return False

    if not allow_incomplete and len(image_files) != total_pages:
        print(
            f"[!] Expected {total_pages} images but found "
            f"{len(image_files)}."
        )
        return False

    if not complete:
        print(
            f"[!] Compiling PARTIAL PDF: {len(image_files)}/{total_pages} valid page(s) "
            f"({len(problems)} missing)."
        )

    safe_slug = safe_filename(slug)
    os.makedirs(pdf_dir, exist_ok=True)
    pdf_path = os.path.join(pdf_dir, f"{safe_slug}.pdf")

    print(
        f"[*] Compiling {len(image_files)} images "
        f"into {pdf_path}..."
    )

    try:
        if compress:
            build_compressed_pdf_from_images(image_files, pdf_path, len(image_files))
        else:
            with Image.open(image_files[0]) as first_source:
                first_img = first_source.convert("RGB")
                image_iterator = generate_images(image_files[1:])
                first_img.save(
                    pdf_path,
                    save_all=True,
                    append_images=image_iterator,
                )
                first_img.close()

        print(
            f"[+] Successfully created '{pdf_path}' "
            f"({len(image_files)} pages, {os.path.getsize(pdf_path) / 1024 / 1024:.2f} MB)."
        )

        print("[*] Cleaning up temporary image directory...")

        shutil.rmtree(output_dir)

        print("[+] Cleanup complete. Job finished successfully!\n")

        return True

    except Exception as exc:
        print(f"[!] Error creating PDF: {exc}")
        print(
            "[!] Temporary images were preserved so you can retry "
            "PDF creation."
        )
        return False


# ==============================================================================
# PAGE GUID RETRIEVAL
# ==============================================================================

def fetch_page_guids(book_slug, total_pages, session, initial_page_ids=None):
    """
    Fetch page GUIDs in small windows, starting after any embedded pageIds.

    Returns:
        A complete list of page GUIDs.

    Raises:
        RuntimeError if the complete page list cannot be retrieved.
    """

    print(f"[*] Fetching page GUIDs for '{book_slug}'...")

    page_guids = [None] * total_pages
    if initial_page_ids:
        for idx, guid in initial_page_ids.items():
            if 0 <= idx < total_pages:
                page_guids[idx] = guid

    chunk_size = 50
    start_idx = 0

    while start_idx < total_pages:
        if page_guids[start_idx] is not None:
            start_idx += 1
            continue

        remaining = total_pages - start_idx
        count = min(chunk_size, remaining)

        url = (
            "https://www.rekhta.org/EbookData/GetEbookPageIds/"
        )

        params = {
            "slug": book_slug,
            "lang": 1,
            "from": start_idx,
            "count": count,
        }

        success = False
        last_error = None

        for attempt in range(1, 6):
            try:
                had_rkeb = "rkeb" in session.cookies
                resp = session.get(
                    url,
                    params=params,
                    timeout=15 * min(attempt, 3),
                )
                if resp.status_code == 429:
                    if not had_rkeb and "rkeb" in session.cookies:
                        continue
                    session.cookies.pop("rkeb", None)
                    if attempt < 5:
                        time.sleep(min(20, 2 * attempt))
                        continue
                resp.raise_for_status()
                thr = resp.headers.get("X-Ebook-Throttle", "")
                if "/" in thr and resp.headers.get("X-Ebook-Throttle-Key") == "c":
                    try:
                        used_s, lim_s = thr.split("/", 1)
                        if int(used_s) >= int(lim_s) - 3:
                            session.cookies.pop("rkeb", None)
                    except ValueError:
                        pass

                data = resp.json()

                if isinstance(data, dict):
                    ids = data.get("ids", [])
                elif isinstance(data, list):
                    # Be tolerant if the endpoint returns a bare array.
                    ids = data
                else:
                    ids = []

                if not isinstance(ids, list):
                    raise ValueError(
                        "GUID response contains an invalid 'ids' value"
                    )

                if not ids or len(ids) > remaining:
                    raise ValueError(
                        f"Expected 1..{remaining} page IDs at offset "
                        f"{start_idx}, received {len(ids)}"
                    )

                if any(not item for item in ids):
                    raise ValueError(
                        f"GUID response at offset {start_idx} "
                        f"contains an empty identifier"
                    )

                for offset, guid in enumerate(ids):
                    page_guids[start_idx + offset] = guid
                success = True
                break

            except Exception as exc:
                last_error = exc

                if attempt < 5:
                    msg = str(exc)
                    if any(code in msg for code in ("429", "502", "503", "504")):
                        time.sleep(min(30, 3 * (2 ** (attempt - 1))))
                    else:
                        time.sleep(2 ** (attempt - 1))

        if not success:
            raise RuntimeError(
                f"Failed to fetch page GUIDs at offset "
                f"{start_idx}: {last_error}"
            )

        start_idx += len(ids)
        # Small pause between GUID requests.
        time.sleep(0.05)

    if len(page_guids) != total_pages:
        raise RuntimeError(
            f"Retrieved {len(page_guids)} page identifiers, "
            f"expected {total_pages}"
        )

    if len(set(page_guids)) != len(page_guids):
        raise RuntimeError(
            "Duplicate page identifiers were returned by Rekhta"
        )

    print(
        f"[*] Retrieved {len(page_guids)} / "
        f"{total_pages} page identifiers."
    )

    return page_guids


# ==============================================================================
# ORCHESTRATOR
# ==============================================================================

def download_book(
    book_url,
    total_pages,
    session,
    output_dir,
    workers=2,
    delay=0.5,
    compress=True,
    pdf_dir=".",
    book_id=None,
    allow_incomplete=False,
    extra_sweeps=0,
    report_out=None,
):
    """Resolve a Rekhta URL, then download, reconstruct, verify, and compile."""

    validate_download_options(workers, delay)

    os.makedirs(output_dir, exist_ok=True)

    # --------------------------------------------------------------------------
    # 1. Resolve Book Metadata Automatically
    # --------------------------------------------------------------------------

    if book_id and total_pages > 0:
        normalized_url = normalize_rekhta_url(book_url)
        session.headers["Referer"] = normalized_url
        book_slug = extract_slug_from_url(normalized_url)
        initial_page_ids = []
        validate_positive_int(total_pages, "pages")
        print(
            f"[*] Using pre-resolved Book ID: {book_id} | "
            f"Slug: {book_slug} | Pages: {total_pages}"
        )
    else:
        book_id, book_slug, initial_page_ids, detected_pages = resolve_book_metadata(
            book_url,
            session,
        )

        if total_pages <= 0:
            total_pages = detected_pages
        validate_positive_int(total_pages, "pages")

    print()

    # --------------------------------------------------------------------------
    # 2. Fetch Page GUIDs
    # --------------------------------------------------------------------------

    page_guids = fetch_page_guids(
        book_slug,
        total_pages,
        session,
        initial_page_ids=initial_page_ids,
    )

    print(
        f"[*] Starting download with {workers} worker(s)..."
    )

    # --------------------------------------------------------------------------
    # 3. Parallel Download & Reconstruction
    # --------------------------------------------------------------------------

    completed = 0
    failed_pages = []

    with ThreadPoolExecutor(max_workers=workers) as executor:
        futures = {}

        for index, pgid in enumerate(page_guids):
            page_num = index + 1

            future = executor.submit(
                process_single_page,
                book_id,
                page_num,
                pgid,
                session,
                output_dir,
                delay,
            )

            futures[future] = (
                page_num,
                pgid,
            )

        for future in as_completed(futures):
            expected_page_num, pgid = futures[future]

            completed += 1

            try:
                returned_page_num, status = future.result()

            except Exception as exc:
                returned_page_num = expected_page_num
                status = f"failed (worker exception: {exc})"

            print(
                f"[{completed}/{total_pages}] "
                f"Page {returned_page_num}: {status}"
            )

            if status.startswith("failed"):
                failed_pages.append(
                    (returned_page_num, pgid)
                )

    # --------------------------------------------------------------------------
    # 4. Final Single-Threaded Retry Sweep(s)
    # --------------------------------------------------------------------------

    max_sweeps = max(1, 1 + int(extra_sweeps))
    sweeps_run = 0
    for sweep_idx in range(1, max_sweeps + 1):
        if not failed_pages:
            break
        sweeps_run = sweep_idx
        prev_count = len(failed_pages)
        print(f"\n[*] {prev_count} page(s) failed.")
        wait_s = 3 if sweep_idx > 1 else 5
        print(f"[*] Waiting {wait_s}s before retry sweep {sweep_idx}/{max_sweeps}...")
        time.sleep(wait_s)
        per_page_retries = 2 if sweep_idx == 1 else 1
        print(
            f"[*] Initiating single-threaded retry sweep {sweep_idx}/{max_sweeps} "
            f"(max_retries={per_page_retries})..."
        )

        still_failed = []
        for page_num, pgid in failed_pages:
            print(f" -> Retrying Page {page_num}...")
            returned_page_num, sweep_status = process_single_page(
                book_id,
                page_num,
                pgid,
                session,
                output_dir,
                delay=0.5,
                max_retries=per_page_retries,
            )
            print(f"    Result: {sweep_status}")
            if sweep_status.startswith("failed"):
                still_failed.append((returned_page_num, pgid))

        failed_pages = still_failed
        if failed_pages and len(failed_pages) == prev_count:
            print(
                f"[*] Retry sweep {sweep_idx} recovered 0 new pages; stopping early "
                "to avoid stalling on permanently missing pages."
            )
            break

    # --------------------------------------------------------------------------
    # 5. Final Verification
    # --------------------------------------------------------------------------

    complete, problems = verify_all_pages(
        output_dir,
        total_pages,
    )

    valid_files = collect_page_files(output_dir)
    if isinstance(report_out, dict):
        report_out.update({
            "total_pages": total_pages,
            "valid_pages": len(valid_files),
            "missing_pages": list(problems),
            "partial": not complete,
            "retry_sweeps": sweeps_run,
        })

    if not complete:
        print(
            f"\n[!] Download incomplete: {len(problems)} "
            f"page(s) are still missing or invalid."
        )

        if len(problems) <= 30:
            print(
                "[!] Problem pages: "
                + ", ".join(str(p) for p in problems)
            )
        else:
            print(
                "[!] First problem pages: "
                + ", ".join(str(p) for p in problems[:30])
                + " ..."
            )

        if not allow_incomplete or not valid_files:
            print("[!] PDF was NOT created.")
            print("[!] Temporary images were preserved.")
            return False

        print(
            f"[!] allow_incomplete enabled: saving most complete version "
            f"({len(valid_files)}/{total_pages} pages)."
        )

    # --------------------------------------------------------------------------
    # 6. Compile PDF & Delete Temporary JPEGs
    # --------------------------------------------------------------------------

    return create_pdf_and_cleanup(
        output_dir,
        book_slug,
        total_pages,
        compress=compress,
        pdf_dir=pdf_dir,
        allow_incomplete=allow_incomplete,
    )


# ==============================================================================
# TKINTER GRAPHICAL USER INTERFACE
# ==============================================================================

class StdoutRedirector:
    """Redirect stdout into a thread-safe queue for the GUI."""

    def __init__(self, text_queue):
        self.text_queue = text_queue

    def write(self, text):
        if text:
            self.text_queue.put(text)

    def flush(self):
        pass


def launch_gui():
    import tkinter as tk
    from tkinter import scrolledtext, ttk

    class RekhtaGUI:
        def __init__(self, root):
            self.root = root
            self.root.title("Rekhta E-Book Downloader")
            self.root.geometry("620x650")

            self.text_queue = queue.Queue()

            self.original_stdout = sys.stdout
            sys.stdout = StdoutRedirector(self.text_queue)

            self.download_thread = None

            self.create_widgets()

            self.root.protocol(
                "WM_DELETE_WINDOW",
                self.on_close,
            )

            self.root.after(
                100,
                self.process_queue,
            )

        def create_widgets(self):
            main_frame = ttk.Frame(
                self.root,
                padding="15",
            )

            main_frame.pack(
                fill=tk.BOTH,
                expand=True,
            )

            # ------------------------------------------------------------------
            # Form Fields
            # ------------------------------------------------------------------

            ttk.Label(
                main_frame,
                text="Rekhta E-Book URL:",
            ).grid(
                row=0,
                column=0,
                sticky="w",
                pady=5,
            )

            self.val_url = tk.StringVar(
                value=DEFAULT_BOOK_URL
            )

            ttk.Entry(
                main_frame,
                textvariable=self.val_url,
                width=70,
            ).grid(
                row=0,
                column=1,
                sticky="ew",
                pady=5,
            )

            ttk.Label(
                main_frame,
                text="Total Pages:",
            ).grid(
                row=1,
                column=0,
                sticky="w",
                pady=5,
            )

            self.val_pages = tk.IntVar(
                value=DEFAULT_PAGES
            )

            ttk.Spinbox(
                main_frame,
                from_=1,
                to=99999,
                textvariable=self.val_pages,
                width=10,
            ).grid(
                row=1,
                column=1,
                sticky="w",
                pady=5,
            )

            ttk.Label(
                main_frame,
                text="Temp Folder:",
            ).grid(
                row=2,
                column=0,
                sticky="w",
                pady=5,
            )

            self.val_out = tk.StringVar(
                value=DEFAULT_OUTPUT_DIR
            )

            ttk.Entry(
                main_frame,
                textvariable=self.val_out,
                width=54,
            ).grid(
                row=2,
                column=1,
                sticky="ew",
                pady=5,
            )

            # ------------------------------------------------------------------
            # Download Options
            # ------------------------------------------------------------------

            adv_frame = ttk.LabelFrame(
                main_frame,
                text="Download Options",
                padding="10",
            )

            adv_frame.grid(
                row=3,
                column=0,
                columnspan=2,
                sticky="ew",
                pady=10,
            )

            ttk.Label(
                adv_frame,
                text="Parallel Workers:",
            ).grid(
                row=0,
                column=0,
                sticky="w",
            )

            self.val_workers = tk.IntVar(
                value=DEFAULT_WORKERS
            )

            ttk.Spinbox(
                adv_frame,
                from_=1,
                to=4,
                textvariable=self.val_workers,
                width=5,
            ).grid(
                row=0,
                column=1,
                sticky="w",
            )

            ttk.Label(
                adv_frame,
                text="Delay (sec):",
            ).grid(
                row=0,
                column=2,
                sticky="e",
                padx=(20, 5),
            )

            self.val_delay = tk.DoubleVar(
                value=DEFAULT_DELAY
            )

            ttk.Entry(
                adv_frame,
                textvariable=self.val_delay,
                width=5,
            ).grid(
                row=0,
                column=3,
                sticky="w",
            )

            # ------------------------------------------------------------------
            # Trigger Button
            # ------------------------------------------------------------------

            self.btn_start = ttk.Button(
                main_frame,
                text="Start Download & Create PDF",
                command=self.start_download,
            )

            self.btn_start.grid(
                row=5,
                column=0,
                columnspan=2,
                pady=15,
            )

            # ------------------------------------------------------------------
            # Console Output
            # ------------------------------------------------------------------

            self.log_area = scrolledtext.ScrolledText(
                main_frame,
                height=16,
                state="disabled",
                font=("Consolas", 9),
            )

            self.log_area.grid(
                row=6,
                column=0,
                columnspan=2,
                sticky="nsew",
            )

            main_frame.rowconfigure(
                6,
                weight=1,
            )

            main_frame.columnconfigure(
                1,
                weight=1,
            )

        def process_queue(self):
            """Move worker-thread output into the Tkinter text widget."""
            try:
                while True:
                    msg = self.text_queue.get_nowait()

                    self.log_area.config(
                        state="normal"
                    )

                    self.log_area.insert(
                        tk.END,
                        msg,
                    )

                    self.log_area.see(
                        tk.END
                    )

                    self.log_area.config(
                        state="disabled"
                    )

            except queue.Empty:
                pass

            if self.root.winfo_exists():
                self.root.after(
                    100,
                    self.process_queue,
                )

        def start_download(self):
            if (
                self.download_thread is not None
                and self.download_thread.is_alive()
            ):
                return

            try:
                params = {
                    "url": self.val_url.get().strip(),
                    "pages": int(self.val_pages.get()),
                    "out": self.val_out.get().strip(),
                    "workers": int(self.val_workers.get()),
                    "delay": float(self.val_delay.get()),
                }

                if not params["url"]:
                    raise ValueError("Rekhta e-book URL cannot be empty")

                if not params["out"]:
                    raise ValueError("Temp folder cannot be empty")

                validate_positive_int(
                    params["pages"],
                    "pages",
                )

                validate_download_options(
                    params["workers"],
                    params["delay"],
                )

            except (ValueError, TypeError) as exc:
                print(
                    f"[!] Invalid input: {exc}\n"
                )
                return

            self.btn_start.config(
                state="disabled"
            )

            self.log_area.config(
                state="normal"
            )

            self.log_area.delete(
                "1.0",
                tk.END,
            )

            self.log_area.config(
                state="disabled"
            )

            self.download_thread = threading.Thread(
                target=self.run_worker,
                args=(params,),
                daemon=True,
            )

            self.download_thread.start()

        def run_worker(self, params):
            try:
                session = build_session(
                    pool_size=params["workers"] + 2
                )

                success = download_book(
                    params["url"],
                    params["pages"],
                    session,
                    params["out"],
                    workers=params["workers"],
                    delay=params["delay"],
                )

                if success:
                    print(
                        "[+] Download completed successfully.\n"
                    )
                else:
                    print(
                        "[!] Job did not complete successfully.\n"
                    )

            except Exception as exc:
                print(
                    f"\n[CRITICAL ERROR] {exc}\n"
                )

            finally:
                try:
                    session.close()
                except Exception:
                    pass

                self.root.after(
                    0,
                    lambda: self.btn_start.config(
                        state="normal"
                    ),
                )

        def on_close(self):
            """
            Restore stdout before destroying the GUI.

            A running download thread is deliberately not forcibly killed,
            because terminating a thread in the middle of file/network I/O
            can leave corrupted files behind.
            """
            sys.stdout = self.original_stdout
            self.root.destroy()

    root = tk.Tk()
    RekhtaGUI(root)
    root.mainloop()


# ==============================================================================
# COMMAND LINE
# ==============================================================================

def parse_cli_args():
    parser = argparse.ArgumentParser(
        description="Rekhta E-Book Downloader"
    )

    parser.add_argument(
        "--cli",
        action="store_true",
        help="Run in command-line mode without GUI",
    )

    parser.add_argument(
        "--url",
        default=DEFAULT_BOOK_URL,
        help="Rekhta e-book URL. Book UUID and slug are detected automatically.",
    )

    parser.add_argument(
        "--pages",
        type=int,
        default=0,
        help="Total page count (0 = auto-detect from reader HTML)",
    )

    parser.add_argument(
        "--out",
        default=DEFAULT_OUTPUT_DIR,
        help="Target temporary directory",
    )

    parser.add_argument(
        "--workers",
        type=int,
        default=DEFAULT_WORKERS,
        help="Parallel download threads (1-4, default: 2)",
    )

    parser.add_argument(
        "--delay",
        type=float,
        default=DEFAULT_DELAY,
        help="Delay between page requests (default: 0.5s)",
    )

    parser.add_argument(
        "--no-compress",
        action="store_true",
        help="Keep uncompressed RGB PDF instead of compressing and deleting raw PDF",
    )

    return parser.parse_args()


def main_cli(args):
    try:
        if args.pages < 0:
            raise ValueError("pages cannot be negative")

        validate_download_options(
            args.workers,
            args.delay,
        )

        if not args.url.strip():
            raise ValueError(
                "--url cannot be empty"
            )

        if not args.out.strip():
            raise ValueError(
                "--out cannot be empty"
            )

        session = build_session(
            pool_size=args.workers + 2
        )

        try:
            success = download_book(
                args.url.strip(),
                args.pages,
                session,
                args.out.strip(),
                workers=args.workers,
                delay=args.delay,
                compress=not args.no_compress,
            )

        finally:
            session.close()

        return 0 if success else 1

    except Exception as exc:
        print(f"[CRITICAL ERROR] {exc}")
        return 1


# ==============================================================================
# ENTRY POINT
# ==============================================================================

if __name__ == "__main__":
    if "--cli" in sys.argv:
        args = parse_cli_args()
        raise SystemExit(main_cli(args))
    else:
        launch_gui()

