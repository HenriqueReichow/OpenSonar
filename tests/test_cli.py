"""Tests the opensonar export command."""
import os
import sys
import tempfile
import unittest
import warnings

import numpy as np

ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(ROOT, "src"))
from opensonar.cli import main  # noqa: E402

SON = os.path.join(ROOT, "samples", "cut1.son")


@unittest.skipUnless(os.path.exists(SON), "samples/cut1.son not available")
class TestCli(unittest.TestCase):
    def setUp(self):
        warnings.filterwarnings("ignore")

    def test_formats(self):
        from PIL import Image
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(main(["export", SON, d, "--ping", "0"]), 0)
            self.assertEqual(main(["export", SON, d, "--format", "tiff", "--type", "rtheta", "--ping", "1"]), 0)
            self.assertEqual(main(["export", SON, d, "--format", "npz", "--ping", "2"]), 0)
            png = np.array(Image.open(os.path.join(d, "cut1_xy_00000.png")))
            tif = np.array(Image.open(os.path.join(d, "cut1_rtheta_00001.tif")))
            z = np.load(os.path.join(d, "cut1_xy_00002.npz"))
            self.assertEqual(png.dtype, np.uint16)
            self.assertEqual(tif.shape, (271, 768))
            self.assertEqual(z["image"].shape, png.shape)

    def test_invalid_ping(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(main(["export", SON, d, "--ping", "99"]), 1)


if __name__ == "__main__":
    unittest.main()


EXP = os.path.join(ROOT, "samples", "exp1.son")


@unittest.skipUnless(os.path.exists(EXP), "samples/exp1.son not available")
class TestRecord(unittest.TestCase):
    def test_live_with_split(self):
        import threading
        import time
        sys.path.insert(0, os.path.join(ROOT, "tools"))
        from sonar_emulator import Emulator
        from opensonar.cli import record
        from opensonar.son import SonFile
        emu = Emulator(EXP, compress_signal=True)
        emu.quiet = True
        threading.Thread(target=emu.serve_tcp, args=(0,), daemon=True).start()
        while emu.tcp_port is None:
            time.sleep(0.01)
        with tempfile.TemporaryDirectory() as d:
            files = record(f"127.0.0.1:{emu.tcp_port}", os.path.join(d, "dive", "run"), heads=[0],
                           range_=[10], split=0.5 / 60, duration=2.0, out=lambda *_: None)
            self.assertGreater(len(files), 1)
            self.assertEqual(files[0], os.path.join(d, "dive", "run_000.son"))
            self.assertTrue(all(SonFile(f).n_pings() > 0 for f in files))

    def test_from_file(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(main(["record", EXP, os.path.join(d, "copy"), "--pings", "4"]), 0)
            from opensonar.son import SonFile
            self.assertEqual(SonFile(os.path.join(d, "copy.son")).n_pings(), 4)
