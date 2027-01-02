"""Physical enrollment paths only. No signed Git fixtures or live trust file."""
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from scripts import release_control as remote


class EnrollmentPathTests(unittest.TestCase):
    def test_fixed_physical_host_path(self):
        base = Path('/private/etc' if sys.platform == 'darwin' else '/etc')
        self.assertEqual(remote._INSTALL, base/'con9sole-release/authority.json')
        self.assertEqual(base.resolve(strict=True), base)

    def test_alternate_root_or_link_cannot_supply_authority(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            folder = base/'fixed'
            path = folder/'authority.json'
            with patch.object(remote, '_INSTALL', path), patch.object(remote, '_parse') as parse:
                self.assertIsNone(remote._enrollment())
                actual = base/'other'
                actual.mkdir()
                (actual/path.name).write_bytes(b'{}')
                folder.symlink_to(actual, target_is_directory=True)
                with self.assertRaises(ValueError):
                    remote._enrollment()
                folder.unlink()
                folder.mkdir()
                path.symlink_to(actual/path.name)
                with self.assertRaises(ValueError):
                    remote._enrollment()
                path.unlink()
                path.write_bytes(b'{}')
                path.chmod(0o666)
                with self.assertRaises(ValueError):
                    remote._enrollment()
                parse.assert_not_called()
