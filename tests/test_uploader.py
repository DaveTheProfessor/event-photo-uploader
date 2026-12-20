import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
import base64

from PIL import Image
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from uploader import Uploader, delivery_copy


class Receiver(BaseHTTPRequestHandler):
    fail = False
    wrong_checksum = False
    records = []

    def do_POST(self):
        if self.headers.get('Authorization') != 'Bearer ' + 't' * 40:
            self.send_error(401)
            return
        body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        if self.fail:
            self.send_error(503)
            return
        image = base64.b64decode(body['image_base64'])
        assert hashlib.sha256(image).hexdigest() == body['sha256']
        self.records.append(body)
        self.send_response(200)
        self.end_headers()
        self.wfile.write(json.dumps({'ok': True, 'sha256': 'wrong' if self.wrong_checksum else body['sha256'],
                                    'bytes': len(image)}).encode())

    def log_message(self, *args):
        pass


class UploadTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.watch = self.root / 'layouts'
        self.watch.mkdir()
        self.server = HTTPServer(('127.0.0.1', 0), Receiver)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        Receiver.fail = False
        Receiver.wrong_checksum = False
        Receiver.records = []
        os.environ['EVENT_PHOTO_UPLOAD_TOKEN'] = 't' * 40
        self.config = {'watch_folder': str(self.watch), 'state_folder': str(self.root / 'state'),
                       'event': 'test-2026', 'endpoint': f'http://127.0.0.1:{self.server.server_port}/upload',
                       'settle_seconds': 1, 'include_existing': True}
        self.uploader = Uploader(self.config, allow_local_http=True)

    def tearDown(self):
        self.uploader.close()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
        self.temp.cleanup()

    def photo(self, name='000123.jpg'):
        path = self.watch / name
        Image.new('RGB', (2400, 1600), 'red').save(path)
        return path

    def test_resize_original_layout_and_metadata(self):
        path = self.photo()
        original = path.read_bytes()
        data, size = delivery_copy(path)
        self.assertEqual(size, (1200, 800))
        self.assertLessEqual(len(data), 200000)
        self.assertEqual(path.read_bytes(), original)
        with Image.open(io.BytesIO(data)) as image:
            self.assertFalse(image.getexif())
            self.assertEqual(image.getpixel((0, 0))[0], image.getpixel((1199, 799))[0])

    def test_high_detail_meets_file_size_limit(self):
        path = self.watch / 'noise.png'
        Image.effect_noise((2500, 1600), 100).convert('RGB').save(path)
        data, size = delivery_copy(path, max_bytes=30000)
        self.assertLessEqual(len(data), 30000)
        self.assertLessEqual(max(size), 1200)

    def test_upload_preserves_number_and_does_not_duplicate(self):
        self.photo()
        self.uploader.tick(100)
        self.assertEqual(len(Receiver.records), 0)  # file settling
        self.uploader.tick(102)
        self.uploader.tick(103)
        self.assertEqual(len(Receiver.records), 1)
        self.assertEqual(Receiver.records[0]['file_number'], '000123')
        self.assertEqual(Receiver.records[0]['event'], 'test-2026')

    def test_failure_recovers_after_restart(self):
        self.photo()
        self.uploader.tick(100)
        Receiver.fail = True
        self.uploader.tick(102)
        self.assertEqual(self.uploader.db.execute('SELECT status FROM files').fetchone()[0], 'pending')
        self.uploader.close()
        self.uploader = Uploader(self.config, allow_local_http=True)
        Receiver.fail = False
        self.uploader.tick(120)
        self.assertEqual(len(Receiver.records), 1)
        self.assertEqual(self.uploader.db.execute('SELECT status FROM files').fetchone()[0], 'done')

    def test_wrong_receipt_is_not_marked_done(self):
        self.photo()
        self.uploader.tick(100)
        Receiver.wrong_checksum = True
        self.uploader.tick(102)
        self.assertEqual(self.uploader.db.execute('SELECT status FROM files').fetchone()[0], 'pending')

    def test_changed_layout_is_uploaded_again(self):
        path = self.photo()
        self.uploader.tick(100)
        self.uploader.tick(102)
        Image.new('RGB', (2400, 1600), 'blue').save(path)
        self.uploader.tick(110)
        self.uploader.tick(112)
        self.assertEqual(len(Receiver.records), 2)
        self.assertNotEqual(Receiver.records[0]['sha256'], Receiver.records[1]['sha256'])

    def test_existing_files_skipped_by_default(self):
        self.uploader.close()
        self.config['state_folder'] = str(self.root / 'fresh-state')
        self.config['include_existing'] = False
        self.photo()
        self.uploader = Uploader(self.config, allow_local_http=True)
        self.uploader.tick(100)
        self.uploader.tick(102)
        self.assertEqual(len(Receiver.records), 0)

    def test_source_changed_during_conversion_stays_pending(self):
        from unittest.mock import patch
        path = self.photo()
        original = delivery_copy
        def mutate(*args, **kwargs):
            result = original(*args, **kwargs)
            path.write_bytes(path.read_bytes() + b'changed')
            return result
        self.uploader.tick(100)
        with patch('uploader.delivery_copy', side_effect=mutate):
            self.uploader.tick(102)
        self.assertEqual(len(Receiver.records), 0)
        self.assertEqual(self.uploader.db.execute('SELECT status FROM files').fetchone()[0], 'pending')

    def test_context_change_rejected(self):
        changed = dict(self.config, event='other-season')
        with self.assertRaises(ValueError):
            Uploader(changed, allow_local_http=True)

    def test_production_rejects_plain_http(self):
        with self.assertRaises(ValueError):
            Uploader(self.config)


if __name__ == '__main__':
    unittest.main()
