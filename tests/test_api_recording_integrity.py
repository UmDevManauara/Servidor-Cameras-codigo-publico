import sqlite3
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import api_recording_collector as collector


class RecordingIntegrityTests(unittest.TestCase):
    def test_timestamp_regression_does_not_discard_decodable_dav(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "sample.dav"
            source.write_bytes(b"x" * 1024)
            metadata = {"streams": [{"codec_type": "video", "codec_name": "h264",
                                     "duration": "5.0"}], "format": {"duration": "5.0"}}
            packets = {"packets": [{"dts_time": str(value)} for value in
                                   (0, 1, 2, 1.5, 3, 4, 5)]}
            outputs = [type("Result", (), {"stdout": json.dumps(value).encode(),
                                            "returncode": 0})()
                       for value in (metadata, packets)]
            with patch.object(collector.subprocess, "run", side_effect=outputs):
                profile = collector._verify_dav(source, expected_seconds=5, decode=False)
            self.assertEqual(profile["timestamp_regressions"], 1)
            self.assertEqual(profile["gaps"], ())

    def test_gap_comparison_distinguishes_new_copy(self):
        original = {"packets": 251, "gaps": (11.0,), "max_gap": 11.43}
        repeated = {"packets": 255, "gaps": (11.3,), "max_gap": 11.1}
        improved = {"packets": 462, "gaps": (), "max_gap": 2.6}
        self.assertTrue(collector._same_gaps(original, repeated))
        self.assertFalse(collector._same_gaps(original, improved))
        self.assertTrue(collector._better_copy(improved, original))

    def test_repeated_gap_is_preserved_for_review(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            database = root / "isolated.sqlite3"
            with sqlite3.connect(database) as db:
                db.execute("""CREATE TABLE api_recording_clips
                    (id TEXT PRIMARY KEY,start_at TEXT,state TEXT,attempts INTEGER,
                     retry_at REAL,source_path TEXT,network_attempts INTEGER,
                     integrity_review INTEGER)""")
                db.execute("""INSERT INTO api_recording_clips
                    VALUES('test','2026-11-24T10:00:00','pending',0,0,NULL,0,0)""")

            def isolated_connection():
                db = sqlite3.connect(database)
                db.row_factory = sqlite3.Row
                return db

            source = root / "test.dav"
            first = root / "first.part"
            first.write_bytes(b"first")
            profile = {"packets": 251, "gaps": (11.0,), "max_gap": 11.43}
            with patch.object(collector, "connection", isolated_connection), \
                 patch.object(collector, "_activity"), \
                 patch.object(collector, "_verify_dav", return_value=profile):
                with isolated_connection() as db:
                    clip = db.execute("SELECT * FROM api_recording_clips").fetchone()
                collector._hold_suspect_copy(clip, "test", source, first, profile, 1, 30)
                self.assertEqual(source.read_bytes(), b"first")
                for attempt in (2, 3):
                    candidate = root / "next.part"
                    candidate.write_bytes(b"next")
                    collector._hold_suspect_copy(clip, "test", source, candidate,
                                                 profile, attempt, 30)
                with isolated_connection() as db:
                    result = db.execute("SELECT state,attempts,integrity_review FROM api_recording_clips").fetchone()
                self.assertEqual(tuple(result), ("failed", 3, 1))
                self.assertTrue(source.is_file())

    def test_clean_second_copy_enters_queue(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            database = root / "isolated.sqlite3"
            with sqlite3.connect(database) as db:
                db.execute("""CREATE TABLE api_recording_clips
                    (id TEXT PRIMARY KEY,serial TEXT,start_at TEXT,end_at TEXT,
                     state TEXT,attempts INTEGER,retry_at REAL,source_path TEXT,
                     network_attempts INTEGER,integrity_review INTEGER,output_path TEXT)""")
                db.execute("""INSERT INTO api_recording_clips VALUES
                    ('test','camera','2026-11-24T10:00:00','2026-11-24T10:00:30',
                     'pending',0,0,NULL,0,0,NULL)""")

            def isolated_connection():
                db = sqlite3.connect(database)
                db.row_factory = sqlite3.Row
                return db

            class FakeBridge:
                copies = 0

                def recording_command(self, _action, _port, _start, _end,
                                      _user, _password, destination):
                    self.copies += 1
                    Path(destination).write_bytes(b"gap" if self.copies == 1 else b"clean")
                    return ["SAVED|ok"]

            def inspect(path, _expected=None, decode=True):
                has_gap = Path(path).read_bytes() == b"gap"
                return {"packets": 251 if has_gap else 462,
                        "gaps": (11.0,) if has_gap else (),
                        "max_gap": 11.43 if has_gap else 2.6}

            bridge = FakeBridge()
            with patch.object(collector, "connection", isolated_connection), \
                 patch.object(collector, "ROOT", root), \
                 patch.object(collector, "_verify_dav", side_effect=inspect), \
                 patch.object(collector, "_activity"), \
                 patch.object(collector, "_enqueue") as enqueue:
                self.assertTrue(collector._download_one(bridge, 1, "camera", "test", "u", "p"))
                with isolated_connection() as db:
                    first = db.execute("SELECT state,attempts FROM api_recording_clips").fetchone()
                    self.assertEqual(tuple(first), ("retry", 1))
                    db.execute("UPDATE api_recording_clips SET retry_at=0")
                    db.commit()
                self.assertTrue(collector._download_one(bridge, 1, "camera", "test", "u", "p"))
                with isolated_connection() as db:
                    second = db.execute("SELECT state,attempts,integrity_review FROM api_recording_clips").fetchone()
                self.assertEqual(tuple(second), ("downloaded", 2, 0))
                self.assertEqual(enqueue.call_count, 1)
                self.assertEqual(bridge.copies, 2)


if __name__ == "__main__":
    unittest.main()
