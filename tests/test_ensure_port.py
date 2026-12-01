"""Regression tests for tools/ensure_port.py (Windows port guard before startup)."""
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tools import ensure_port  # noqa: E402


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class EnsurePortTests(unittest.TestCase):
    def test_free_port_returns_zero(self):
        port = _free_port()
        self.assertEqual(ensure_port.ensure_port_ready("127.0.0.1", port), 0)

    def test_non_muse_process_is_not_killed(self):
        port = _free_port()
        proc = subprocess.Popen(
            [sys.executable, "-m", "http.server", str(port), "--bind", "127.0.0.1"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        try:
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline and not ensure_port._listening_pids(port):
                time.sleep(0.1)
            self.assertTrue(ensure_port._listening_pids(port))
            rc = ensure_port.ensure_port_ready("127.0.0.1", port)
            self.assertEqual(rc, 2)
            self.assertIsNone(proc.poll(), "Non-muse process must not be killed")
        finally:
            proc.terminate()
            proc.wait(timeout=5)

    def test_old_muse2api_process_is_reclaimed(self):
        port = _free_port()
        with tempfile.TemporaryDirectory(prefix="muse-port-test-") as td:
            fake_app = Path(td) / "app.py"
            fake_app.write_text(
                f"import socket, time\n"
                f"s = socket.socket()\ns.bind(('127.0.0.1', {port}))\ns.listen(1)\n"
                f"time.sleep(30)\n",
                encoding="utf-8",
            )
            proc = subprocess.Popen(
                [sys.executable, str(fake_app)],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            try:
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline and not ensure_port._listening_pids(port):
                    time.sleep(0.1)
                self.assertTrue(ensure_port._listening_pids(port))
                rc = ensure_port.ensure_port_ready("127.0.0.1", port)
                self.assertEqual(rc, 0)
                proc.wait(timeout=5)
                self.assertFalse(ensure_port._listening_pids(port))
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)


if __name__ == "__main__":
    unittest.main(verbosity=2)
