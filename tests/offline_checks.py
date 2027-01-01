"""Run selected offline tests only in a disposable Linux container without SSH or network."""
from pathlib import Path
import shutil
import sys
import unittest

if not Path("/.dockerenv").exists() or {p.name for p in Path("/sys/class/net").iterdir()} != {"lo"}:
    sys.exit("Requires a disposable Docker container with --network none")
if any(shutil.which(cmd) for cmd in ("ssh", "scp", "sftp", "sshpass")):
    sys.exit("Use a container without SSH clients")

blocked = []
def guard(event, args):
    if event == "subprocess.Popen" and args[0] == "/bin/sh":
        return
    if event in ("subprocess.Popen", "os.system", "os.exec", "os.posix_spawn", "socket.connect"):
        import traceback
        traceback.print_stack(limit=15)
        blocked.append((event, str(args[0])[:80]))
        raise RuntimeError("unexpected external command or connection")

sys.addaudithook(guard)
suite = unittest.defaultTestLoader.loadTestsFromNames([
    "test_car_diag_fixes", "test_fsd_cn_phase12", "test_restore_custom", "test_allplay_restore", "test_allplay",
])
result = unittest.TextTestRunner().run(suite)
print("Blocked calls:", len(blocked), blocked[:4])
if blocked or not result.wasSuccessful():
    sys.exit(1)
