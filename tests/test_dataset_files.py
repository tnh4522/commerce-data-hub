"""File-level safety tests. All writes are confined to per-test directories."""

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch

from commerce_hub.__main__ import main
from commerce_hub.core import WRITE_DIR, read_refunds_csv
from commerce_hub.generate import (
    DATA_FILES, RecoveryRequired, append_late_refunds, generate_dataset,
)


class DatasetFileTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / ".env").write_bytes(b"keep this configuration")

    def contents(self):
        return {p.name: p.read_bytes() for p in self.root.iterdir()}

    def test_generator_refuses_each_existing_target_before_writing_any(self):
        for name in DATA_FILES:
            with self.subTest(name=name):
                target = self.root / name
                target.write_bytes(b"do not replace")
                before = self.contents()
                with self.assertRaises(FileExistsError):
                    generate_dataset(self.root, num_orders=20)
                errors = io.StringIO()
                with redirect_stderr(errors):
                    self.assertEqual(main(["generate", "--data-dir", str(self.root)]), 1)
                self.assertIn(name, errors.getvalue())
                self.assertIn("--data-dir", errors.getvalue())
                self.assertEqual(self.contents(), before)
                target.unlink()

    def test_concurrent_creation_cannot_clobber_the_winner(self):
        link = os.link

        def create_competing_file(src, dst):
            if dst.name == "manifest.json":
                dst.write_bytes(b"created by another process")
            link(src, dst)

        before = self.contents()
        with patch("commerce_hub.generate.os.link", side_effect=create_competing_file):
            with self.assertRaises(FileExistsError):
                generate_dataset(self.root, num_orders=20)
        self.assertEqual(self.contents(), {**before, "manifest.json": b"created by another process"})

    def test_reject_staged_csv_corruption(self):
        before = self.contents()
        with patch("commerce_hub.generate._write_refunds_csv", side_effect=lambda path, rows: path.write_text("bad")):
            with self.assertRaisesRegex(ValueError, "header"):
                generate_dataset(self.root, num_orders=20)
        self.assertEqual(self.contents(), before)

    def test_append_requires_a_matching_complete_manifest(self):
        manifest = generate_dataset(self.root, num_orders=30)
        path = self.root / "manifest.json"
        path.unlink()
        with self.assertRaises(FileNotFoundError):
            append_late_refunds(self.root)
        for bad in ({}, {**manifest, "order_count": 31}, {**manifest, "generated_at": "invalid"},
                    {**manifest, "total_tax_cents": None}):
            with self.subTest(bad=bad):
                path.write_text(json.dumps(bad), encoding="utf-8")
                before = self.contents()
                with redirect_stderr(io.StringIO()):
                    self.assertEqual(main(["add-late-refunds", "--data-dir", str(self.root)]), 1)
                self.assertEqual(self.contents(), before)

    def test_second_replace_failure_rolls_back_and_can_retry(self):
        generate_dataset(self.root, num_orders=30)
        before = self.contents()
        replace = os.replace

        def fail_manifest(src, dst):
            if dst.name == "manifest.json":
                self.assertNotEqual((self.root / "refunds.csv").read_bytes(), before["refunds.csv"])
                raise OSError("manifest write failed")
            replace(src, dst)

        with patch("commerce_hub.generate.os.replace", side_effect=fail_manifest):
            with self.assertRaisesRegex(OSError, "manifest write failed"):
                append_late_refunds(self.root)
        self.assertEqual(self.contents(), before)
        self.assertEqual(len(append_late_refunds(self.root)), 5)
        for name in (".env", "orders.json"):
            self.assertEqual(self.contents()[name], before[name])

    def test_failed_rollback_keeps_backups_and_blocks_another_writer(self):
        generate_dataset(self.root, num_orders=30)
        before = self.contents()
        replace = os.replace

        def fail_after_first(src, dst):
            if dst.name == "manifest.json" or src.parent.name == "previous":
                raise OSError("disk error")
            replace(src, dst)

        with patch("commerce_hub.generate.os.replace", side_effect=fail_after_first):
            with self.assertRaisesRegex(RecoveryRequired, "Rollback failed"):
                append_late_refunds(self.root)
        for action in (generate_dataset, append_late_refunds):
            with self.assertRaises(RecoveryRequired):
                action(self.root)
        with self.assertRaisesRegex(ValueError, "interrupted"):
            read_refunds_csv(self.root / "refunds.csv")
        for name in ("refunds.csv", "manifest.json"):
            self.assertEqual((self.root / WRITE_DIR / "previous" / name).read_bytes(), before[name])
