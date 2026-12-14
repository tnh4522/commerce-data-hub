"""The benchmark must reject the wrong source before calling Docker."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import benchmark


class BenchmarkSeedTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.source = Path(tmp.name)
        self.manifest = self.source / "manifest.json"

    def assert_rejected(self, message):
        with patch.object(benchmark, "compose") as compose:
            with self.assertRaisesRegex(SystemExit, message):
                next(benchmark.trial_rows(1, self.source))
            compose.assert_not_called()

    def test_missing_or_invalid_manifest(self):
        self.assert_rejected("Cannot read")
        self.manifest.write_text("{", encoding="utf-8")
        self.assert_rejected("Cannot read")

    def test_wrong_seed_or_counts(self):
        for field, value in (("seed", 42), ("seed", None), ("order_count", 9999),
                             ("refund_row_count", 908), ("net_sales_cents", 86250150)):
            with self.subTest(field=field, value=value):
                data = {**benchmark.SEED_TOTALS, field: value}
                self.manifest.write_text(json.dumps(data), encoding="utf-8")
                self.assert_rejected(field)

    def test_correct_totals_do_not_hide_changed_snapshot(self):
        self.manifest.write_text(json.dumps(benchmark.SEED_TOTALS), encoding="utf-8")
        for name, digest in benchmark.SNAPSHOT.items():
            with self.subTest(name=name), patch.object(benchmark, "SNAPSHOT", {name: digest}):
                (self.source / name).write_bytes(b"changed")
                self.assert_rejected(f"Wrong SHA-256 for {name}")
