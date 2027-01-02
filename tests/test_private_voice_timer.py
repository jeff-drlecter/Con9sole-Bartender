"""The operator stopwatch runs outside the Bot and never contacts Discord."""
from pathlib import Path
import shutil
import subprocess
import unittest


class PrivateVoiceTimerTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which('node'), 'Node.js required for operator stopwatch')
    def test_private_voice_timer(self):
        subprocess.run(['node', str(Path(__file__).with_name('private_voice_timer.cjs'))],
                       check=True, timeout=5)
