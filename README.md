# Event Photo Uploader

A Windows folder watcher for event photographers. It fits a metadata-stripped JPEG copy within a size limit, queues offline work in SQLite and checks the server's SHA-256 response. The optional receiver stores files outside the web root. Originals stay on disk.

## Local trial (no credentials or photos needed)

Use Python 3.12 or newer. In a virtual environment run:

    python -m pip install -r requirements.txt
    python -m unittest discover -s tests -v

Tests use generated fixtures and a loopback receiver. They cover retries, restart, duplicate handling, delayed capture and modified files. The actual watcher uses a Windows single-instance lock.

## Configure your own server

1. Put only server/upload.php behind HTTPS on PHP 8.2+. Forward the Authorization header. Set EVENT_UPLOAD_CONFIG in the PHP process to the absolute path of your private copy of server/config.example.php outside the web root.
2. Set a unique random token (at least 32 characters), create an empty private writable storage directory outside the web root, and allowlist an event. Never commit the real config. Restrict access, request size and rate at your reverse proxy.
3. Copy config.example.json to config.json. Set the endpoint, event and absolute incoming and state folders. Keep state outside incoming and away from shared drives. Provide the same token via EVENT_PHOTO_UPLOAD_TOKEN in the watcher's environment.
4. Run `python uploader.py --config config.json`. Start with an empty incoming folder and a non-sensitive test file. Existing files are ignored at first start unless include_existing is true. Keep it running to clear delayed jobs. Set capture_delay_seconds to zero to disable the default 20-minute wait. Use a new state directory per event.

Use unique non-identifying filenames (ASCII letters, digits, underscores, dots and hyphens; begin with a letter or digit). The receiver sees the filename stem and event. Queue files and logs contain local paths. A picture may identify a person even without EXIF. Get consent and manage access, retention, and deletion yourself. No gallery, public links, cloud backup or automatic deletion. Never remove originals on the strength of a queue entry.
