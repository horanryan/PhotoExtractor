"""Watch the OCC QC archive for new Zero Defect PDFs and extract their images."""

import argparse
from contextlib import closing, contextmanager
import logging
from logging.handlers import RotatingFileHandler
import msvcrt
import os
from pathlib import Path
import re
import sqlite3
import sys
import tempfile
import time

import pymupdf


COMPANY = Path.home() / "Absolute Aluminum, Inc"
QC_FOLDER = COMPANY / "Production Document Archive - Documents" / "OCC" / "QC"
PHOTOS_FOLDER = COMPANY / "Company Photos - Summer PMI Photos" / "Incoming Photos"
STATE_FILE = (
    Path(os.environ.get("LOCALAPPDATA", Path.home()))
    / "OCC QC Photo Watcher"
    / "state.sqlite3"
)
ZERO_DEFECT = re.compile(r"\bZERO\s+DEFECTS?\b", re.IGNORECASE)


def save_image(target, image):
    """Publish completed image bytes and preserve an existing file on a conflict."""
    with tempfile.NamedTemporaryFile(
        dir=target.parent, suffix=".tmp", delete=False
    ) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(image)
            stream.flush()
            os.fsync(stream.fileno())
        except OSError:
            stream.close()
            temporary.unlink(missing_ok=True)
            raise

    try:
        try:
            temporary.rename(target)  # On Windows, rename refuses an existing target.
        except FileExistsError:
            if target.read_bytes() != image:
                raise FileExistsError(
                    f"Image already exists with different contents: {target.name}"
                ) from None
    finally:
        temporary.unlink(missing_ok=True)


def signature(path):
    stat = path.stat()
    return stat.st_size, stat.st_mtime_ns


def extract_photos(pdf_file, photos_folder, expected_signature):
    images = []
    with pymupdf.open(pdf_file) as pdf:
        if not pdf.is_pdf or pdf.needs_pass or not len(pdf):
            raise ValueError("Unable to read PDF pages")

        first_page = pdf[0].get_text()
        if not first_page.strip():
            raise ValueError("First page has no readable text for Zero Defect identification")
        if not ZERO_DEFECT.search(first_page):
            return None

        for page in pdf:
            blocks = page.get_text(
                "dict",
                flags=pymupdf.TEXT_PRESERVE_IMAGES,
                clip=pymupdf.INFINITE_RECT(),
            )["blocks"]
            image_number = 0
            for block in blocks:
                if block["type"] != 1:
                    continue
                image_number += 1
                image, extension = block["image"], block["ext"]

                if block.get("mask"):
                    base = pymupdf.Pixmap(image)
                    if base.alpha:
                        base = pymupdf.Pixmap(base, 0)
                    if base.colorspace.n > 3:
                        base = pymupdf.Pixmap(pymupdf.csRGB, base)
                    mask = pymupdf.Pixmap(block["mask"])
                    image = pymupdf.Pixmap(base, mask).tobytes("png")
                    extension = "png"

                if extension == "jpeg":
                    extension = "jpg"

                filename = (
                    f"{pdf_file.stem}_p{page.number + 1:02d}"
                    f"_{image_number:02d}.{extension}"
                )
                images.append((photos_folder / filename, image))

    if expected_signature != signature(pdf_file):
        raise OSError("PDF changed while being read")

    for target, image in images:
        save_image(target, image)

    return len(images)


@contextmanager
def worker_lock(state_file):
    with state_file.with_suffix(".lock").open("a+b") as lock:
        lock.seek(0)
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as error:
            raise RuntimeError("Another watcher is already using this state file") from error
        yield


def list_pdfs(source):
    return {
        path.name.casefold(): path
        for path in source.iterdir()
        if path.suffix.casefold() == ".pdf" and path.is_file()
    }


def initialize_state(db, source):
    """Record the initial inventory and activation marker in one transaction."""
    source_key = os.path.normcase(str(source))
    with db:
        db.execute("CREATE TABLE IF NOT EXISTS settings (source TEXT NOT NULL)")
        db.execute("CREATE TABLE IF NOT EXISTS handled (name TEXT PRIMARY KEY)")
        configured = db.execute("SELECT source FROM settings").fetchone()
        if configured:
            if configured[0] != source_key:
                raise ValueError("State file belongs to a different source. Choose another --state path.")
            return

        existing = list_pdfs(source)
        db.executemany("INSERT INTO handled VALUES (?)", ((name,) for name in existing))
        db.execute("INSERT INTO settings VALUES (?)", (source_key,))

    logging.info("First run: recorded %s existing PDFs. Watching for new filenames.", len(existing))


def scan(db, source, photos_folder, observed):
    handled = {row[0] for row in db.execute("SELECT name FROM handled")}
    pending = {}

    for name, path in list_pdfs(source).items():
        if name in handled:
            continue
        try:
            current = signature(path)
            if current != observed.get(name):
                pending[name] = current
                continue

            count = extract_photos(path, photos_folder, current)
            if current != signature(path):
                raise OSError("PDF changed while being read")

            with db:
                db.execute("INSERT INTO handled VALUES (?)", (name,))

            if count is None:
                logging.info("Skipped a PDF without a Zero Defect heading: %s", path.name)
            else:
                logging.info("Exported %s embedded images: %s", count, path.name)
        except Exception as error:
            logging.warning("Will retry %s (%s)", path.name, error)

    return pending


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=QC_FOLDER)
    parser.add_argument("--photos", type=Path, default=PHOTOS_FOLDER)
    parser.add_argument("--state", type=Path, default=STATE_FILE)
    parser.add_argument("--interval", type=int, default=30, help="Seconds between scans")
    args = parser.parse_args()

    if args.interval < 1:
        parser.error("--interval must be at least 1")

    source, photos, state = (
        path.expanduser().resolve()
        for path in (args.source, args.photos, args.state)
    )
    state.parent.mkdir(parents=True, exist_ok=True)

    log = RotatingFileHandler(
        state.with_suffix(".log"),
        maxBytes=2_000_000,
        backupCount=2,
        encoding="utf-8",
    )
    handlers = [log, logging.StreamHandler()] if sys.stderr is not None else [log]
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=handlers,
    )

    try:
        with worker_lock(state), closing(sqlite3.connect(state)) as db:
            logging.info("Watching %s | Photos: %s", source, photos)
            observed = {}
            initialized = False
            while True:
                try:
                    if not photos.is_dir():
                        raise OSError(f"Destination folder unavailable: {photos}")
                    if not initialized:
                        initialize_state(db, source)
                        initialized = True
                    observed = scan(db, source, photos, observed)
                except OSError as error:
                    logging.warning("Folder check failed, will retry (%s)", error)
                    observed = {}
                time.sleep(args.interval)
    except KeyboardInterrupt:
        logging.info("Stopped by user")
        return 0
    except (OSError, RuntimeError, ValueError, sqlite3.Error):
        logging.exception("Watcher stopped")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())