import gzip
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import archive_journal as archive


def record(cursor):
    return dict(__CURSOR=cursor, __REALTIME_TIMESTAMP="12345", _BOOT_ID="boot",
                MESSAGE="GET /callback?code=private&state=secret HTTP/1.1")


class ArchiveTest(unittest.TestCase):
    def test_redaction(self):
        self.assertNotIn(b"private", archive.encode(record("one")))
        self.assertNotIn(b"Bearer", archive.encode({"MESSAGE": "Authorization: Bearer abc"}))
        self.assertNotIn(b"123", archive.encode({"MESSAGE": [123]}))

    @patch.dict("os.environ", LOG_BUCKET="example")
    @patch("archive_journal.subprocess.run")
    @patch("archive_journal.subprocess.Popen")
    def test_checkpoint_only_after_acknowledgement(self, popen, run):
        with tempfile.TemporaryDirectory() as tmp, patch.object(archive, "CURSOR", Path(tmp) / "cursor"):
            journal = popen.return_value.__enter__.return_value
            journal.wait.return_value = 0
            archive.CURSOR.write_text("previous")
            lines = b"".join(json.dumps(record(c)).encode() + b"\n" for c in ("one", "two"))
            journal.stdout = io.BytesIO(lines)
            run.side_effect = subprocess.CalledProcessError(1, "aws")
            with self.assertRaises(subprocess.CalledProcessError):
                archive.flush()
            self.assertEqual(archive.CURSOR.read_text(), "previous")
            run.side_effect = None
            journal.stdout = io.BytesIO(lines)
            archive.flush()
            self.assertIn("--after-cursor=previous", popen.call_args.args[0])
            self.assertEqual(archive.CURSOR.read_text(), "two")
            self.assertTrue(run.call_args.args[0][4].startswith("s3://example/admin/boot/"))
            entries = gzip.decompress(run.call_args.kwargs["input"]).splitlines()
            self.assertEqual([json.loads(e)["__CURSOR"] for e in entries], ["one", "two"])
            archive.flush()
            self.assertIn("--after-cursor=two", popen.call_args.args[0])
            self.assertEqual(run.call_count, 2)

    @patch("archive_journal.flush")
    def test_shutdown_flush(self, flush):
        with patch.object(archive, "STOP"), patch("signal.signal"):
            archive.STOP.is_set.side_effect = [False, True]
            archive.main()
            self.assertEqual(flush.call_count, 2)
