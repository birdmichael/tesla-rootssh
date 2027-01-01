"""Run the actual shared restore shell against temporary legacy and modern layouts."""
import hashlib
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "mac"))
import boot_restore


@unittest.skipUnless(Path("/.dockerenv").exists() and
                     {p.name for p in Path("/sys/class/net").iterdir()} == {"lo"},
                     "requires a network-isolated test container")
class RestoreShellTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.hook = self.home / "autostart.sh"
        self.hook.write_text("echo legacy >> calls\n")
        self.entry(".bootstrap")
        self.entry("live")
        self.command = (boot_restore.ALLPLAY_RESUME
                        .replace("/home/allplay-tesla", "./home")
                        .replace("/tmp/allplay-tesla", "./runtime")
                        .replace("/run/allplay-rootd.sock", "./rootd.sock")
                        .replace("/proc/", "./proc/"))
        self.assertIn(boot_restore.ALLPLAY_RESUME, boot_restore.render_boot_restore({}))

    def entry(self, folder):
        base = self.home / folder
        (base / "bin").mkdir(parents=True)
        (base / "bin/allplay-updater").write_text("stub")
        (base / "install.sh").write_text("""
folder=$(basename "$(dirname "$0")")
echo "$folder-$1" >> calls
if [ "$1" = status ]; then
  [ ! -e bad-status ] || exit 2
  if [ -f status-fields ]; then cat status-fields; exit 0; fi
  chain=no
  if cmp -s home/.bootstrap/install.sh home/live/install.sh &&
     cmp -s home/.bootstrap/bin/allplay-updater home/live/bin/allplay-updater &&
     grep -Fxq 'exec /bin/sh ./home/.bootstrap/install.sh boot' home/autostart.sh &&
     [ -s home/.epoch ]; then chain=yes; fi
  printf 'PROTOCOL=2\\nCHAIN=%s\\nBUSY=no\\nRUNNING=yes\\nUPDATER=yes\\n' "$chain"
  if [ -e home/.transaction ] || [ -e home/.bootstrap/prepared ]; then
    echo STATE=pending
  else
    echo STATE=ready
  fi
else
  if [ -e reject ]; then exit 2; fi
  if [ -e rollback ]; then rm home/.transaction; fi
fi
""")
        (base / "SHA256SUMS").write_text("".join(
            hashlib.sha256((base / f).read_bytes()).hexdigest() + "  " + f + "\n"
            for f in ("install.sh", "bin/allplay-updater")))

    def run_shell(self):
        # Only the temporary hook is launched. Do not touch host processes.
        env = """pgrep() { return 1; }
sleep() { /bin/sleep 0.005; }
setsid() { "$@"; }
"""
        p = subprocess.run(["/bin/sh", "-c", env + self.command], capture_output=True,
                           text=True, cwd=self.root, timeout=5)
        calls = self.root / "calls"
        return p.stdout.strip(), calls.read_text().splitlines() if calls.exists() else []

    def test_stale_bootstrap_never_shadows_legacy(self):
        self.assertEqual(self.run_shell(), ("AP_LEGACY_UNVERIFIED", ["legacy"]))

    def test_rollback_reselects_old_hook_and_checks_health(self):
        (self.home / ".transaction").write_text("journal")
        (self.root / "rollback").touch()
        receipt, calls = self.run_shell()
        self.assertEqual(calls, [".bootstrap-status", ".bootstrap-boot", "legacy"])
        self.assertEqual(receipt, "AP_LEGACY_UNVERIFIED")

    def test_legacy_worker_paths_and_socket_required(self):
        service = socket.socket(socket.AF_UNIX)
        self.addCleanup(service.close)
        service.bind(str(self.root / "rootd.sock"))
        runtime = self.root / "runtime"
        runtime.mkdir()
        for marker, content in (("workers", "3 4 7"), ("rootd.pid", "1"), ("supervisor.pid", "2")):
            (runtime / marker).write_text(content + "\n")
        for pid, exe in enumerate(("allplay-rootd", "carplay-supervisor", "carplay-allplay", "carplay-view"), 1):
            path = self.root / "proc" / str(pid)
            path.mkdir(parents=True)
            (path / "exe").symlink_to("./runtime/bin/" + exe)
        self.assertEqual(self.run_shell(), ("AP_LEGACY_OK", []))

    def test_chain_matches_live_and_hook_before_start(self):
        (self.home / ".epoch").write_text("current")
        self.assertEqual(self.run_shell(), ("AP_DAMAGED", [".bootstrap-status"]))
        (self.root / "calls").unlink()
        self.hook.write_text("exec /bin/sh ./home/.bootstrap/install.sh boot\n")
        # A boot attempt would fail without motion evidence. A healthy instance
        # must return immediately from the verified status probe alone.
        (self.root / "reject").touch()
        self.assertEqual(self.run_shell(), ("AP_OK", [".bootstrap-status"]))

    def test_only_confirmed_healthy_status_skips_boot(self):
        (self.home / ".epoch").write_text("current")
        (self.root / "reject").touch()
        ready = "PROTOCOL=2\nCHAIN=yes\nBUSY=no\nRUNNING=yes\nUPDATER=yes\nSTATE=ready\nPARKED=no\nMOTION=missing\n"
        for old, new, expected in [
            ("BUSY=no", "BUSY=yes", "AP_NOT_READY"),
            ("CHAIN=yes", "CHAIN=no", "AP_DAMAGED"),
            ("RUNNING=yes", "RUNNING=no", "AP_BOOT_FAILED"),
            ("UPDATER=yes", "UPDATER=no", "AP_BOOT_FAILED"),
            ("STATE=ready", "STATE=degraded", "AP_BOOT_FAILED"),
            ("STATE=ready", "", "AP_BOOT_FAILED"),
            ("PROTOCOL=2", "PROTOCOL=1", "AP_NOT_READY"),
        ]:
            with self.subTest(field=old):
                (self.root / "status-fields").write_text(ready.replace(old, new))
                receipt, calls = self.run_shell()
                self.assertEqual(receipt, expected)
                self.assertEqual(".bootstrap-boot" in calls, expected == "AP_BOOT_FAILED")
                (self.root / "calls").unlink()
        (self.root / "status-fields").write_text(ready)
        self.assertEqual(self.run_shell(), ("AP_OK", [".bootstrap-status"]))
        (self.home / ".transaction").write_text("journal")
        self.assertEqual(self.run_shell()[0], "AP_DAMAGED")

    def test_empty_rollback_is_not_service_success(self):
        (self.home / ".transaction").write_text("journal")
        (self.root / "rollback").touch()
        self.hook.unlink()
        (self.home / "live").rename(self.home / "not-installed")
        receipt, calls = self.run_shell()
        self.assertEqual(calls, [".bootstrap-status", ".bootstrap-boot"])
        self.assertEqual(receipt, "AP_ROLLED_BACK_EMPTY")

    def test_corrupt_bootstrap_requires_repair(self):
        (self.home / ".epoch").write_text("current")
        (self.home / ".bootstrap/install.sh").write_text("exit 1")
        self.assertEqual(self.run_shell(), ("AP_DAMAGED", []))

    def test_failed_status_or_boot_does_not_bypass_gate(self):
        (self.home / ".bootstrap/prepared").write_text("pending")
        (self.root / "bad-status").touch()
        self.assertEqual(self.run_shell(), ("AP_STATUS_ERROR", [".bootstrap-status"]))
        (self.root / "bad-status").unlink()
        (self.root / "calls").unlink()
        (self.root / "reject").touch()
        self.assertEqual(self.run_shell(), ("AP_BOOT_FAILED", [".bootstrap-status", ".bootstrap-boot"]))
