import os
import time
from datetime import datetime, timezone
from unittest.mock import Mock
from unittest import TestCase
from PIL import Image
import test_uploader
from uploader import Uploader


class CaptureDelayTests(TestCase):
    tearDown = test_uploader.UploadTests.tearDown
    photo = test_uploader.UploadTests.photo

    def setUp(self):
        test_uploader.UploadTests.setUp(self)
        self.config['capture_delay_seconds'] = 1200
        self.uploader.transfer = Mock()

    def test_exif_original_waits_until_exact_twenty_minutes(self):
        path = self.watch / 'capture.jpg'
        exif = Image.Exif()
        exif[36867] = '2026:11:14 14:00:00'
        exif[36881] = '-05:00'
        Image.new('RGB', (100, 100)).save(path, exif=exif)
        at = datetime(2026, 11, 14, 19, tzinfo=timezone.utc).timestamp()
        self.uploader.tick(at+3)
        self.uploader.tick(at+1199)
        self.uploader.transfer.assert_not_called()
        self.uploader.tick(at+1200)
        self.uploader.transfer.assert_called_once()
        self.uploader.tick(at+1300)
        self.uploader.transfer.assert_called_once()

    def test_fallback_anchor_survives_modification_and_restart(self):
        path = self.photo()
        now = time.time()
        os.utime(path, (now, now))
        self.uploader.tick(now)
        anchor = self.uploader.captured_at(path, now)
        os.utime(path, (now+600, now+600))
        self.uploader.tick(now+600)
        self.assertEqual(self.uploader.captured_at(path, now+600), anchor)
        self.uploader.close()
        self.uploader = Uploader(self.config, allow_local_http=True)
        self.uploader.transfer = Mock()
        self.assertEqual(self.uploader.captured_at(path, now+600), anchor)
        self.uploader.tick(anchor+1199)
        self.uploader.transfer.assert_not_called()
        self.uploader.tick(anchor+1200)
        self.uploader.transfer.assert_called_once()

    def test_queued_photos_from_before_change_are_also_delayed(self):
        path = self.photo()
        now = time.time()
        self.uploader.db.execute('INSERT INTO files VALUES (?, ?, ?, 0, 0)',
                                 (str(path), self.uploader.fingerprint(path), 'pending'))
        self.uploader.db.commit()
        self.uploader.tick(now+1)
        self.uploader.transfer.assert_not_called()
        self.uploader.tick(now+1201)
        self.uploader.transfer.assert_called_once()

    def test_stale_exif_uses_first_seen_across_restart_and_edit(self):
        path = self.watch / 'stale-clock.jpg'
        exif = Image.Exif()
        exif[36867] = '2011:01:01 12:00:00'
        Image.new('RGB', (100, 100)).save(path, exif=exif)
        now = time.time()
        self.uploader.tick(now)
        self.assertEqual(self.uploader.captured_at(path, now), now)
        self.assertEqual(self.uploader.db.execute(
            'SELECT source FROM capture_times WHERE path=?', (str(path),)
        ).fetchone()[0], 'stale-exif-first-seen')
        self.uploader.close()
        os.utime(path, (now+600, now+600))
        self.uploader = Uploader(self.config, allow_local_http=True)
        self.uploader.transfer = Mock()
        self.uploader.tick(now+600)
        self.assertEqual(self.uploader.captured_at(path, now+600), now)
        self.uploader.tick(now+1199)
        self.uploader.transfer.assert_not_called()
        self.uploader.tick(now+1200)
        self.uploader.transfer.assert_called_once()

    def test_existing_pending_stale_exif_is_delayed(self):
        path = self.watch / 'stale-pending.jpg'
        exif = Image.Exif()
        exif[36867] = '2011:01:01 12:00:00'
        Image.new('RGB', (100, 100)).save(path, exif=exif)
        self.uploader.db.execute('INSERT INTO files VALUES (?, ?, ?, 0, 0)',
                                 (str(path), self.uploader.fingerprint(path), 'pending'))
        self.uploader.db.commit()
        now = time.time()
        self.uploader.tick(now)
        self.uploader.tick(now+1199)
        self.uploader.transfer.assert_not_called()
        self.uploader.tick(now+1200)
        self.uploader.transfer.assert_called_once()

    def test_missing_exif_old_mtime_uses_persisted_first_seen(self):
        path = self.photo('missing-exif.jpg')
        now = time.time()
        os.utime(path, (now-86400*100, now-86400*100))
        self.uploader.tick(now)
        self.assertEqual(self.uploader.captured_at(path, now), now)
        self.assertEqual(self.uploader.db.execute(
            'SELECT source FROM capture_times WHERE path=?', (str(path),)
        ).fetchone()[0], 'first-seen-fallback')
        self.uploader.close()
        os.utime(path, (now+600, now+600))
        self.uploader = Uploader(self.config, allow_local_http=True)
        self.uploader.transfer = Mock()
        self.uploader.tick(now+600)
        self.assertEqual(self.uploader.captured_at(path, now+600), now)
        self.uploader.tick(now+1199)
        self.uploader.transfer.assert_not_called()
        self.uploader.tick(now+1200)
        self.uploader.transfer.assert_called_once()
