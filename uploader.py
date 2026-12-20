"""Automatic transfer of finished Darkroom layouts. Never modifies source files."""
import argparse
import base64
import hashlib
import io
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import re
import sqlite3
import time
from datetime import datetime
import urllib.request
from urllib.parse import urlsplit

from PIL import Image, ImageOps

NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,119}$")
EXTENSIONS = {".jpg", ".jpeg", ".png", ".tif", ".tiff"}


def delivery_copy(path, long_edge=1200, max_bytes=200000, quality=80):
    """Fit (not crop) the complete saved layout, strip metadata, bound file size."""
    with Image.open(path) as original:
        original.load()
        image = ImageOps.exif_transpose(original)
        if image.mode in ("RGBA", "LA") or "transparency" in image.info:
            rgba = image.convert("RGBA")
            rgb = Image.new("RGB", rgba.size, "white")
            rgb.paste(rgba, mask=rgba.getchannel("A"))
            image = rgb
        else:
            image = image.convert("RGB")
        image.thumbnail((long_edge, long_edge), Image.Resampling.LANCZOS)
        # Clear EXIF/ICC/comment data; only the finished visual content is sent.
        image.info.clear()
        for _ in range(12):
            for q in range(quality, 39, -10):
                buffer = io.BytesIO()
                image.save(buffer, "JPEG", quality=q, optimize=True, progressive=True)
                data = buffer.getvalue()
                if len(data) <= max_bytes:
                    return data, image.size
            image = image.resize((max(1, int(image.width * .8)),
                                  max(1, int(image.height * .8))), Image.Resampling.LANCZOS)
    raise ValueError("Cannot meet configured delivery size")


class Uploader:
    def __init__(self, config, allow_local_http=False):
        self.config = config
        self.watch = Path(config["watch_folder"]).resolve()
        self.state = Path(config["state_folder"]).resolve()
        if not self.watch.is_dir():
            raise ValueError("Watch folder does not exist")
        if self.state == self.watch or self.watch in self.state.parents:
            raise ValueError("State folder must be outside the watched folder")
        endpoint = urlsplit(config["endpoint"])
        local_test = allow_local_http and endpoint.hostname in {"localhost", "127.0.0.1"}
        if endpoint.scheme != "https" and not local_test:
            raise ValueError("Upload endpoint must use HTTPS")
        if endpoint.username or endpoint.password or not endpoint.hostname:
            raise ValueError("Invalid endpoint")
        if not NAME.fullmatch(config["event"]):
            raise ValueError("Invalid event identifier")
        if not 100 <= config.get("long_edge", 1200) <= 1600:
            raise ValueError("long_edge must be between 100 and 1600")
        if not 10000 <= config.get("max_bytes", 200000) <= 1000000:
            raise ValueError("max_bytes must be between 10000 and 1000000")
        if not 50 <= config.get("quality", 80) <= 95:
            raise ValueError("quality must be between 50 and 95")
        if config.get("settle_seconds", 10) < 1 or config.get("poll_seconds", 5) < 1:
            raise ValueError("Timing settings must be at least one second")
        if not 0 <= config.get("capture_delay_seconds", 0) <= 86400:
            raise ValueError("Capture delay must be between zero and one day")
        self.token = os.environ.get(config.get("token_env", "EVENT_PHOTO_UPLOAD_TOKEN"), "")
        if len(self.token) < 32:
            raise ValueError("Set upload token environment variable (minimum 32 characters)")
        self.state.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.state / "queue.sqlite3")
        self.db.execute("CREATE TABLE IF NOT EXISTS files (path TEXT PRIMARY KEY, fingerprint TEXT, status TEXT, attempts INTEGER, next_try REAL)")
        self.db.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT)")
        self.db.execute("CREATE TABLE IF NOT EXISTS capture_times (path TEXT PRIMARY KEY, captured_at REAL, source TEXT)")
        context = json.dumps([str(self.watch), config["endpoint"], config["event"],
                              config.get("long_edge", 1200), config.get("max_bytes", 200000),
                              config.get("quality", 80)])
        prior = self.db.execute("SELECT value FROM settings WHERE key='context'").fetchone()
        if prior and prior[0] != context:
            self.db.close()
            raise ValueError("Use a new state folder when changing event, endpoint or delivery settings")
        self.db.execute("INSERT OR IGNORE INTO settings VALUES ('context', ?)", (context,))
        self.db.commit()
        if not self.db.execute("SELECT 1 FROM settings WHERE key='initialized'").fetchone():
            if not config.get("include_existing", False):
                for path in self.paths():
                    self.db.execute("INSERT OR IGNORE INTO files VALUES (?, ?, 'ignored', 0, 0)",
                                    (str(path), self.fingerprint(path)))
            self.db.execute("INSERT INTO settings VALUES ('initialized', '1')")
            self.db.commit()

    def paths(self):
        if self.config.get("darkroom_catalogs", False):
            # Darkroom stores captures under dated catalogs alongside application assets.
            catalog_files = []
            for catalog in self.watch.iterdir():
                if (not re.fullmatch(r"[0-9]{8}", catalog.name) or not catalog.is_dir()
                        or catalog.is_symlink() or catalog.is_junction()):
                    continue
                for directory, subdirs, names in os.walk(catalog):
                    folder = Path(directory)
                    subdirs[:] = [name for name in subdirs if not (folder / name).is_junction()]
                    for name in names:
                        path = folder / name
                        if path.suffix.lower() in {".jpg", ".jpeg"} and not path.is_symlink():
                            catalog_files.append(path)
            return sorted(catalog_files)
        pattern = "**/*" if self.config.get("recursive", False) else "*"
        return sorted(p for p in self.watch.glob(pattern)
                      if p.is_file() and not p.is_symlink() and p.suffix.lower() in EXTENSIONS)

    @staticmethod
    def fingerprint(path):
        s = path.stat()
        return f"{s.st_size}:{s.st_mtime_ns}"

    def transfer(self, path, fingerprint):
        if not NAME.fullmatch(path.stem):
            raise ValueError("Unsupported file-number characters")
        data, size = delivery_copy(path, self.config.get("long_edge", 1200),
                                   self.config.get("max_bytes", 200000), self.config.get("quality", 80))
        if self.fingerprint(path) != fingerprint:
            raise ValueError("Source changed while preparing image; will retry")
        digest = hashlib.sha256(data).hexdigest()
        payload = json.dumps({"event": self.config["event"], "file_number": path.stem,
                              "sha256": digest, "image_base64": base64.b64encode(data).decode("ascii")}).encode()
        request = urllib.request.Request(self.config["endpoint"], data=payload,
                    headers={"Authorization": "Bearer " + self.token, "Content-Type": "application/json"})
        # Do not follow redirects carrying an upload credential to another location.
        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *args, **kwargs):
                return None
        opener = urllib.request.build_opener(NoRedirect())
        with opener.open(request, timeout=30) as response:
            reply = json.loads(response.read(4096))
        if reply.get("ok") is not True or reply.get("sha256") != digest or reply.get("bytes") != len(data):
            raise ValueError("Server did not confirm image integrity")
        logging.info("Confirmed %s/%s (%s bytes, %sx%s)", self.config["event"], path.stem, len(data), *size)

    def captured_at(self, path, first_seen):
        """Persist the original capture anchor; later edits must not reset it."""
        prior = self.db.execute("SELECT captured_at FROM capture_times WHERE path=?", (str(path),)).fetchone()
        if prior:
            return prior[0]
        captured = None
        source = "first-seen-fallback"
        with Image.open(path) as image:
            exif = image.getexif()
            original = exif.get_ifd(34665) if 34665 in exif else exif
            raw = original.get(36867) or exif.get(36867)
            offset = original.get(36881) or exif.get(36881)
            if raw:
                try:
                    stamp = datetime.strptime(str(raw).strip(), "%Y:%m:%d %H:%M:%S")
                    if offset:
                        stamp = datetime.strptime(str(raw).strip()+str(offset).strip(), "%Y:%m:%d %H:%M:%S%z")
                    captured = stamp.timestamp()  # Unzoned camera timestamps use the computer's local timezone.
                    source = "exif-original"
                except (ValueError, OverflowError):
                    pass
        if captured is not None and first_seen - captured > 86400:
            # A stale camera clock must not make a newly observed photo immediately eligible.
            captured = first_seen
            source = "stale-exif-first-seen"
        if captured is None:
            captured = first_seen
        self.db.execute("INSERT OR IGNORE INTO capture_times VALUES (?, ?, ?)", (str(path), captured, source))
        self.db.commit()
        return captured

    def tick(self, now=None):
        now = time.time() if now is None else now
        for path in self.paths():
            row = None
            try:
                fingerprint = self.fingerprint(path)
                row = self.db.execute("SELECT fingerprint,status,attempts,next_try FROM files WHERE path=?", (str(path),)).fetchone()
                if row is not None and row[1] == "ignored" and self.config.get("darkroom_catalogs", False):
                    continue
                if row is not None and row[1] in {"done", "ignored"} and row[0] == fingerprint:
                    continue
                delay = self.config.get("capture_delay_seconds", 0)
                captured = self.captured_at(path, now) if delay else None
                if row is None or row[0] != fingerprint:
                    self.db.execute("INSERT OR REPLACE INTO files VALUES (?, ?, 'pending', 0, ?)",
                                    (str(path), fingerprint, now + self.config.get("settle_seconds", 10)))
                    self.db.commit()
                    continue
                if row[1] in {"done", "ignored"} or now < row[3]:
                    continue
                if delay and now < captured + delay:
                    continue
                self.transfer(path, fingerprint)
                self.db.execute("UPDATE files SET status='done',attempts=0 WHERE path=?", (str(path),))
                self.db.commit()
            except Exception as error:
                # Log the type only: remote errors must not leak request data or credentials.
                attempts = (row[2] if row else 0) + 1
                delay = min(900, 5 * 2 ** min(attempts, 8))
                self.db.execute("UPDATE files SET status='pending',attempts=?,next_try=? WHERE path=?",
                                (attempts, now + delay, str(path)))
                self.db.commit()
                logging.warning("Transfer pending for %s: %s; retry in %ss", path.name, type(error).__name__, delay)

    def close(self):
        self.db.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True)
    parser.add_argument("--once", action="store_true", help="Scan once; pending jobs remain queued")
    args = parser.parse_args()
    config = json.loads(Path(args.config).read_text(encoding="utf-8-sig"))
    state = Path(config["state_folder"])
    state.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        handlers=[RotatingFileHandler(state / "uploader.log", maxBytes=1000000, backupCount=3)])
    # Windows single-instance lock. This also prevents two scheduled instances uploading together.
    import msvcrt
    lock = open(state / "running.lock", "a+b")
    lock.seek(0)
    lock.write(b"0")
    lock.flush()
    lock.seek(0)
    try:
        msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError:
        raise SystemExit("Uploader already running")
    uploader = Uploader(config)
    logging.info("Uploader started")
    try:
        while True:
            uploader.tick()
            if args.once:
                break
            time.sleep(config.get("poll_seconds", 5))
    except KeyboardInterrupt:
        pass
    finally:
        uploader.close()
        lock.close()


if __name__ == "__main__":
    main()
