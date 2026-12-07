import json
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import fixtures as fx
from agentmem import search
from agentmem.config import Config


class EmbedGuardTest(unittest.TestCase):
    def setUp(self):
        self._tmp = fx.tmpdir()
        self.tmp = Path(self._tmp.name)
        self.cfg = fx.make_vault(self.tmp, embeddings=True)
        self.cfg.qmd_index = "scratch"
        self.calls = []

    def tearDown(self):
        self._tmp.cleanup()

    def _fake_qmd(self, args, timeout=120, index=""):
        self.calls.append(list(args))
        return type("R", (), {"returncode": 0})()

    def _run(self, memory_gb, lock_path):
        with mock.patch.object(search, "_qmd", side_effect=self._fake_qmd), \
                mock.patch.object(search, "_free_memory_gb", return_value=memory_gb), \
                mock.patch.object(search, "_heavy_lock_path", return_value=lock_path):
            return search.update_index(self.cfg)

    def test_skips_embed_on_low_memory(self):
        self.cfg.embed_min_free_memory_gb = 6.0
        out = self._run(memory_gb=1.0, lock_path=self.tmp / "missing.lock")
        self.assertEqual(out.get("embed_skipped"), "low-memory")
        self.assertNotIn("embed", out)
        self.assertEqual([call[0] for call in self.calls], ["update"])
        self.assertEqual(out.get("update"), 0)

    def test_skips_embed_when_heavy_lock_held(self):
        self.cfg.embed_min_free_memory_gb = 6.0
        lock = self.tmp / "hx-check.lock"
        lock.write_text(json.dumps({"pid": os.getpid()}), encoding="utf-8")
        out = self._run(memory_gb=64.0, lock_path=lock)
        self.assertEqual(out.get("embed_skipped"), "heavy-run")
        self.assertNotIn("embed", out)
        self.assertEqual([call[0] for call in self.calls], ["update"])

    def test_runs_embed_when_memory_and_lock_clear(self):
        self.cfg.embed_min_free_memory_gb = 6.0
        lock = self.tmp / "hx-check.lock"
        lock.write_text(json.dumps({"pid": 0}), encoding="utf-8")
        out = self._run(memory_gb=64.0, lock_path=lock)
        self.assertNotIn("embed_skipped", out)
        self.assertEqual(out.get("embed"), 0)
        self.assertEqual([call[0] for call in self.calls], ["update", "embed"])

    def test_runs_embed_without_any_lock_file(self):
        self.cfg.embed_min_free_memory_gb = 6.0
        out = self._run(memory_gb=64.0, lock_path=self.tmp / "missing.lock")
        self.assertNotIn("embed_skipped", out)
        self.assertEqual(out.get("embed"), 0)

    def test_threshold_uses_config_value(self):
        self.cfg.embed_min_free_memory_gb = 0.5
        out = self._run(memory_gb=1.0, lock_path=self.tmp / "missing.lock")
        self.assertNotIn("embed_skipped", out)
        self.assertEqual(out.get("embed"), 0)


class EmbedGuardDefaultTest(unittest.TestCase):
    def test_default_threshold_is_six_gb(self):
        self.assertEqual(Config(vault=Path(".")).embed_min_free_memory_gb, 6.0)


if __name__ == "__main__":
    unittest.main()
