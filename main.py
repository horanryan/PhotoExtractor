"""Watch a QC PDF folder and export images from Zero Defect photo pages.

Folders come from command-line options or from settings.local.json beside this
script (see settings.example.json); command-line options override the file.
State and logs default to %LOCALAPPDATA%/pdf-photo-watcher, outside the repository.
"""

import argparse
import json
from contextlib import closing, contextmanager
import logging
from logging.handlers import RotatingFileHandler
import msvcrt
import os
from pathlib import Path
import re
import sqlite3
from stat import FILE_ATTRIBUTE_OFFLINE
import subprocess
import sys
import tempfile
import time

import pymupdf


SETTINGS_FILE = Path(__file__).resolve().parent / "settings.local.json"
STATE_FILE = (
    Path(os.environ.get("LOCALAPPDATA", Path.home()))
    / "pdf-photo-watcher"
    / "state.sqlite3"
)
ZERO_DEFECT = re.compile(r"\bZERO\s+DEFECTS?\b", re.IGNORECASE)
PHOTO_DOCUMENTATION = re.compile(r"^\s*PHOTO\s+DOCUMENTATION\s*$", re.IGNORECASE)
QC_FILENAME = re.compile(r"(.+?)[ _]+([0-9]+)[ _]+QC", re.IGNORECASE)
FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS = 0x00400000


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


def is_online_only(path):
    attributes = path.stat().st_file_attributes
    return bool(attributes & (FILE_ATTRIBUTE_OFFLINE | FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS))


def release_to_cloud(path):
    """Ask OneDrive to make the synced file online-only."""
    attrib = Path(os.environ.get("SystemRoot", "C:/Windows")) / "System32" / "attrib.exe"
    result = subprocess.run(
        [str(attrib), "+U", "-P", str(path)],
        capture_output=True,
        text=True,
        errors="replace",
        timeout=30,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    if result.returncode:
        detail = (result.stderr or result.stdout).strip()
        raise OSError(f"attrib failed ({result.returncode}): {detail}")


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
            # The form pages contain the logo and signature. Inspection images
            # are on pages headed Photo Documentation.
            text = first_page if page.number == 0 else page.get_text()
            if not any(PHOTO_DOCUMENTATION.fullmatch(line) for line in text.splitlines()):
                continue

            blocks = page.get_text(
                "dict",
                flags=pymupdf.TEXT_PRESERVE_IMAGES,
                clip=pymupdf.INFINITE_RECT(),
            )["blocks"]
            for block in blocks:
                if block["type"] != 1:
                    continue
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

                images.append((image, extension))

    if expected_signature != signature(pdf_file):
        raise OSError("PDF changed while being read")

    if not images:
        return []

    match = QC_FILENAME.fullmatch(pdf_file.stem)
    if not match:
        raise ValueError("Expected a QC filename containing the customer name and job number")
    customer = re.sub(r"[ _]+", " ", match[1]).strip()
    if not customer:
        raise ValueError("QC filename has no customer name")
    job_folder = photos_folder / f"{customer} {match[2]}"
    job_folder.mkdir(exist_ok=True)

    number_width = max(2, len(str(len(images))))
    published = []
    for number, (image, extension) in enumerate(images, start=1):
        filename = f"{pdf_file.stem}_{number:0{number_width}d}.{extension}"
        target = job_folder / filename
        save_image(target, image)
        published.append(target)

    return published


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
        db.execute(
            "CREATE TABLE IF NOT EXISTS cloud_releases "
            "(filename TEXT PRIMARY KEY, size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL, "
            "folder TEXT)"
        )
        columns = {row[1] for row in db.execute("PRAGMA table_info(cloud_releases)")}
        if "folder" not in columns:
            db.execute("ALTER TABLE cloud_releases ADD COLUMN folder TEXT")
        configured = db.execute("SELECT source FROM settings").fetchone()
        if configured:
            if configured[0] != source_key:
                raise ValueError("State file belongs to a different source. Choose another --state path.")
            return

        existing = list_pdfs(source)
        db.executemany("INSERT INTO handled VALUES (?)", ((name,) for name in existing))
        db.execute("INSERT INTO settings VALUES (?)", (source_key,))

    logging.info("First run: recorded %s existing PDFs. Watching for new filenames.", len(existing))


def retry_cloud_releases(db, source):
    queued = db.execute("SELECT filename, size, mtime_ns, folder FROM cloud_releases").fetchall()
    for filename, size, mtime_ns, folder in queued:
        path = (Path(folder) if folder is not None else source) / filename
        try:
            if signature(path) == (size, mtime_ns):
                if not is_online_only(path):
                    release_to_cloud(path)
                    if not is_online_only(path):
                        logging.info("Waiting for OneDrive to free the local copy: %s", path)
                        continue
                logging.info("Verified online-only storage: %s", path)
            else:
                logging.warning("Dropped cloud release for a changed file: %s", path)
        except FileNotFoundError:
            logging.info("Dropped cloud release for a missing file: %s", path)
        except (OSError, subprocess.TimeoutExpired) as error:
            logging.warning("Cloud release pending for %s (%s)", path, error)
            continue

        with db:
            db.execute("DELETE FROM cloud_releases WHERE filename = ?", (filename,))


def scan(db, source, photos_folder, observed, release_cloud=False):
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

            photos = extract_photos(path, photos_folder, current)
            if current != signature(path):
                raise OSError("PDF changed while being read")

            with db:
                db.execute("INSERT INTO handled VALUES (?)", (name,))
                if release_cloud:
                    releases = [(path.name, *current, None)]
                    releases.extend(
                        (photo.name, *signature(photo), str(photo.parent))
                        for photo in (photos or ())
                    )
                    db.executemany(
                        "INSERT INTO cloud_releases (filename, size, mtime_ns, folder) VALUES (?, ?, ?, ?)",
                        releases,
                    )

            if photos is None:
                logging.info("Skipped a PDF without a Zero Defect heading: %s", path.name)
            else:
                logging.info("Exported %s inspection photos: %s", len(photos), path.name)
        except Exception as error:
            logging.warning("Will retry %s (%s)", path.name, error)

    if release_cloud:
        retry_cloud_releases(db, source)

    return pending


def load_settings(parser):
    """Apply machine-specific defaults from an untracked settings.local.json."""
    if not SETTINGS_FILE.exists():
        return
    try:
        settings = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        parser.error(f"Cannot read {SETTINGS_FILE.name}: {error}")
    known = {action.dest for action in parser._actions}
    unknown = set(settings) - known
    if not isinstance(settings, dict) or unknown:
        parser.error(f"Unknown settings in {SETTINGS_FILE.name}: {sorted(unknown)}")
    parser.set_defaults(**settings)


def main():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--source", type=Path, help="Folder of QC PDFs to watch")
    parser.add_argument("--photos", type=Path, help="Root folder for customer job photos")
    parser.add_argument("--state", type=Path, default=STATE_FILE)
    parser.add_argument("--interval", type=int, default=30, help="Seconds between scans")
    parser.add_argument(
        "--release-to-cloud",
        action="store_true",
        help="Request online-only storage for processed QC PDFs and exported photos",
    )
    load_settings(parser)
    args = parser.parse_args()

    for name in ("source", "photos"):
        if getattr(args, name) is None:
            parser.error(f"--{name} is required (or set \"{name}\" in {SETTINGS_FILE.name})")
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
                    observed = scan(db, source, photos, observed, args.release_to_cloud)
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
