"""Exercise a supplied full archive and its test-only updater in a disposable container."""
import hashlib
import io
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import time

if not Path("/.dockerenv").exists() or {p.name for p in Path("/sys/class/net").iterdir()} != {"lo"}:
    sys.exit("Use run_offline_checks.sh with a disposable networkless container")
if any(shutil.which(c) for c in ("ssh", "scp", "sftp")) or not __debug__:
    sys.exit("SSH must be absent and assertions enabled")
if not any(" /home " in line and "noexec" in line for line in Path("/proc/mounts").read_text().splitlines()):
    sys.exit("Expected disposable noexec home")

import allplay as ap
import restore
import test_000_transport_guard  # noqa: F401

HOME = Path("/home/allplay-tesla")
LIVE = HOME / "live"
CACHE = Path("/tmp/allplay-tesla")
BUSY = Path("/tmp/mock-busy")
JOURNAL = HOME / ".transaction"


def digest(data):
    return hashlib.sha256(data).hexdigest()


def publish(data, sha, build):
    name = ap.PREFIX + sha + ".tar.gz"
    tag = f"atom-{build}-{sha[:10]}"
    url = f"https://github.com/{ap.REPO}/releases/download/{tag}/{name}"
    checksum = (digest(data) + "  " + name + "\n").encode()
    assets = [dict(name=name, state="uploaded", size=len(data), digest="sha256:" + digest(data),
                   browser_download_url=url, id=1),
              dict(name=name + ".sha256", state="uploaded", size=len(checksum),
                   browser_download_url=url + ".sha256")]
    meta = dict(tag_name=tag, target_commitish=sha, assets=assets, draft=False, prerelease=False)
    replies = {ap.LATEST: json.dumps(meta).encode(), url: data, url + ".sha256": checksum}
    ap.fetch = lambda url, limit: replies[url]


def shell(cmd, data=b"", timeout=90, host_file=None):
    if host_file and not data:
        host_file.write_text("local ssh-ed25519 c2FtcGxl")
    cmd = (cmd.replace("/proc/cpuinfo", "/case/cpu").replace("/run/service/qtcar/qtcar.pid", "/case/pid")
           .replace("/proc/$pid/maps", "/case/maps"))
    p = subprocess.run(["/bin/sh", "-c", cmd], input=data, capture_output=True, timeout=min(timeout, 90))
    if host_file is None:
        return p.returncode, p.stdout.decode(), p.stderr.decode()
    return p.returncode, p.stdout, p.stderr


def deploy(operation):
    preview = ap.run("check")
    assert preview.get("operation") == operation, preview["msg"]
    return ap.run(operation, preview["token"])["msg"]


def interrupt(operation, fault):
    flag = Path("/tmp/mock-" + fault)
    flag.touch()
    try:
        deploy(operation)
    except ValueError as error:
        assert not flag.exists(), error
    else:
        raise AssertionError("missing fault " + fault)


def mock(name):
    return Path("/tmp/mock-" + name)


def snapshot_recovery():
    # Real runtime layout after upgrade uses links. Recreate an older independent
    # tmp directory, with A present before stop and B arriving just after stop.
    state = CACHE / "phone-state"
    assert state.is_symlink()
    state.unlink()
    state.mkdir()
    for old in (LIVE / "phone-state").iterdir():
        old.unlink()
    (state / "id").write_text("A")
    mock("write-b").touch()
    interrupt("repair", "stop-crash")
    assert (state / "id").read_text() == "B"
    deploy("recover")
    assert (LIVE / "phone-state/id").read_text() == "B"
    assert (state / "id").read_text() == "B"
    print("Recovery preferred B in surviving tmp over stale snapshot A")

    assert state.is_symlink()
    state.unlink()
    state.mkdir()
    (LIVE / "phone-state/id").unlink()
    (state / "id").write_text("A")
    mock("clear").touch()
    interrupt("repair", "stop-crash")
    assert not (state / "id").exists()
    deploy("recover")
    assert not (LIVE / "phone-state/id").exists() and not (state / "id").exists()
    print("Cleared tmp data stayed absent after recovery")


def observe_recovery(partial):
    interrupt("repair", "start-crash")
    assert JOURNAL.exists() and mock("running").exists() and not mock("updater").exists()
    assert mock("no-listener").exists()
    if partial:
        mock("no-listener").unlink()
        mock("partial").touch()
    mock("unknown").touch()
    assert "token" not in ap.run("check")
    mock("unknown").unlink()
    preview = ap.run("check")
    assert preview.get("operation") == "recover", preview["msg"]
    # Remove evidence after preview. A previously issued token cannot substitute
    # for another observation or for the installer's in-lock verification.
    BUSY.touch()
    try:
        ap.run("recover", preview["token"])
    except ValueError as exc:
        assert "空闲" in str(exc)
    else:
        raise AssertionError("Stale recovery authorization was accepted")
    assert JOURNAL.exists()
    BUSY.unlink()
    if partial:
        interrupt("recover", "repark")
        assert mock("moving").exists() and JOURNAL.exists()
        assert "token" not in ap.run("check")
        time.sleep(6)
        assert JOURNAL.exists() and not mock("updater").exists()
        mock("moving").unlink()
        for _ in range(30):
            if not JOURNAL.exists():
                break
            time.sleep(1)
    else:
        deploy("recover")
    assert not JOURNAL.exists() and mock("updater").exists()
    assert "STATE=ready" in shell("sh /home/allplay-tesla/live/install.sh status")[1]
    print("Independent observation passed:", "partial workers and second shift" if partial else "no listener")


def real_boot_after_interruption():
    # The previous installation exists only in /tmp and has no bootstrap.
    # Stop again during restore and then use the actual desktop boot selector.
    (CACHE / "bin").mkdir(parents=True)
    (CACHE / "bin/allplay-rootd").write_text("old")
    (CACHE / "restart_media.sh").write_text("old")
    pair = CACHE / "phone-state/pair"
    pair.parent.mkdir()
    pair.write_text("legacy pairing")
    interrupt("upgrade-repair", "poweroff")
    interrupt("recover", "restored-crash")
    assert JOURNAL.exists() and (HOME / ".bootstrap/install.sh").is_file()
    shutil.rmtree(CACHE)
    interrupt("recover", "tmp-rename")
    assert JOURNAL.exists() and pair.read_text() == "legacy pairing"
    # No production media processes in the mock. Keep the process health
    # check intact, only omit its one-minute wait for nonexistent processes.
    rc, out, err = shell("sleep() { :; }\n" + restore.boot_restore.ALLPLAY_RESUME)
    assert rc != 0 and "AP_LEGACY_UNVERIFIED" in out, (rc, out, err)
    assert "RECOVERED=yes" in out and "RESTORED_HEALTH=legacy" in out
    assert not JOURNAL.exists() and not (HOME / ".bootstrap").exists()
    assert not LIVE.exists() and pair.read_text() == "legacy pairing"
    assert mock("running").exists()
    print("Real boot selected pending bootstrap, tmp-only reentry preserved pairing; no fake service success")
    shutil.rmtree(CACHE)
    mock("running").unlink(missing_ok=True)


def repair_damaged_install():
    pair = LIVE / "phone-state/keep"
    pair.write_text("retained")
    for component in ("install.sh", "bin/allplay-updater", "bin/allplay-rootd"):
        (LIVE / component).unlink()
        if component == "bin/allplay-rootd":
            shutil.rmtree(CACHE)
        interrupt("repair", "prepared")
        msg = deploy("recover")
        assert "仍需修复" in msg and "备份目录 " in msg, msg
        backup = Path(msg.split("备份目录 ")[1].splitlines()[0])
        assert backup.is_dir() and not JOURNAL.exists()
        if component == "bin/allplay-updater":
            rc, out, err = shell("sh /home/allplay-tesla/.bootstrap/install.sh status")
            assert rc == 0, err
            assert {"STATE=degraded", "RUNNING=yes", "UPDATER=no"} <= set(out.splitlines()), out
            assert not restore._restore_allplay()["ok"]
        assert pair.read_text() == "retained"
        assert "需修复" in ap.run("check")["msg"]
        deploy("repair")
        assert (LIVE / component).is_file() and pair.read_text() == "retained"
        print("Damaged live interrupted repair preserved backup and explicit exit:", component)

    settings = HOME / ".updates/settings"
    settings.parent.mkdir(exist_ok=True)
    mode = settings.parent / "mode"
    mode.unlink(missing_ok=True)
    broken = '{"Mode":2,"ModeGeneration":4}'
    settings.write_text(broken)
    interrupt("repair-reset", "prepared")
    msg = deploy("recover")
    assert "仍需修复" in msg and "备份目录 " in msg, msg
    assert settings.read_text() == broken and not JOURNAL.exists()
    msg = deploy("repair-reset")
    config = Path(msg.split("原配置备份 ")[1].splitlines()[0])
    assert (config / "settings").read_text() == broken
    assert json.loads(settings.read_text())["Mode"] == 0 and "自动更新已关闭" in msg
    assert pair.read_text() == "retained"
    print("Missing mode generation required explicit reset, original settings backed up and updates off")


def reject_late_busy():
    interrupt("repair", "start-crash")
    preview = ap.run("check")
    assert preview.get("operation") == "recover"
    mock("late-busy").touch()
    try:
        ap.run("recover", preview["token"])
    except ValueError as error:
        assert BUSY.exists() and JOURNAL.exists(), error
    else:
        raise AssertionError("Recovery accepted busy state after approval")
    assert mock("running").exists()
    BUSY.unlink()
    for _ in range(25):
        if not JOURNAL.exists():
            break
        time.sleep(1)
    if JOURNAL.exists():
        deploy("recover")
    assert not JOURNAL.exists() and mock("updater").exists()
    print("Late busy transition blocked recovery before stop")


def main():
    assert not HOME.exists() and not CACHE.exists()
    archive, = Path.cwd().glob("*.tar.gz")
    data = archive.read_bytes()
    assert Path(str(archive) + ".sha256").read_text().split() == [digest(data), archive.name]
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        files = {m.name.split("/", 1)[1]: tar.extractfile(m).read() for m in tar if m.isfile()}
    sha = files["VERSION"].decode().strip()
    build = int(files["BUILD"])
    assert archive.name == ap.PREFIX + sha + ".tar.gz"
    publish(data, sha, build)
    ids = ap.verify(ap.latest(), data)
    print(ap.__file__, sha, build, digest(data), ap.run("verify")["msg"])
    Path("pid").write_text("42")
    Path("cpu").write_text("model name: Intel Atom")
    maps = []
    for key, name in ap.LIBS.items():
        path = Path.cwd() / (name + ".so.1")
        path.write_bytes(bytes.fromhex("7f454c4602010000040000001400000003000000474e5500" + ids[key]))
        maps.append("0-1 r-xp 00 00:00 1 " + str(path))
    Path("maps").write_text("\n".join(maps))
    ap.model_manager._ssh_input = shell
    restore.mcu_mod.ssh = shell
    assert set(ap.run("diagnose")) == {"msg"}
    raw = ap.run("check")
    assert "token" not in raw and "车况源" in raw["msg"], raw
    print("Original status refused authorization without motion evidence")

    # Keep the published entry script. Replace only the updater and rebuild the manifest.
    sentinel = b"ALLPLAY_ISOLATED_TEST_DOUBLE_ONLY"
    assert sentinel not in files["bin/allplay-updater"], "test build in public package"
    files["bin/allplay-updater"] = Path("mock-updater").read_bytes()
    assert sentinel in files["bin/allplay-updater"], "expected the isolated koi mock"
    files["SHA256SUMS"] = "".join(digest(b) + "  " + name + "\n" for name, b in files.items()
                                   if name != "SHA256SUMS").encode()
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w:gz", compresslevel=1) as tar:
        for name, content in files.items():
            item = tarfile.TarInfo("allplay-tesla/" + name)
            item.mode = 0o755 if name in ap.PROGRAMS else 0o644
            item.size = len(content)
            tar.addfile(item, io.BytesIO(content))
    publish(out.getvalue(), sha, build)
    interrupt("install", "prepared")
    assert "当前未安装" in deploy("recover")
    assert not LIVE.exists() and not CACHE.exists()
    print("Empty first-install rollback passed")
    real_boot_after_interruption()

    for root in (LIVE, CACHE):
        (root / "bin").mkdir(parents=True)
        (root / "bin/allplay-rootd").write_text("legacy")
        (root / "restart_media.sh").write_text("legacy")
    (HOME / "autostart.sh").write_text("obsolete hook")
    (CACHE / "phone-state").mkdir()
    (CACHE / "phone-state/paired").write_text("keep")
    interrupt("upgrade-repair", "poweroff")
    assert JOURNAL.exists()
    # Simulate an unreadable original hook. A failed restore must retain the
    # only usable bootstrap until the original can be read on the next attempt.
    work = Path(json.loads(JOURNAL.read_text())["Work"])
    assert work.parent == HOME and work.name.startswith("backup-")
    saved = (work / "autostart.sh").rename(work / "unavailable")
    try:
        deploy("recover")
    except ValueError as exc:
        assert str(work / "autostart.sh") in str(exc), exc
        assert JOURNAL.is_file() and (HOME / ".bootstrap/install.sh").is_file()
    else:
        raise AssertionError("Missing hook backup was ignored")
    saved.rename(work / "autostart.sh")
    BUSY.touch()
    assert "token" not in ap.run("check")
    entry = "/home/allplay-tesla/.bootstrap/install.sh"
    rc, status, _ = shell(f"sh {entry} status")
    assert not rc and "IDLE=no" in status
    generation = dict(line.split("=", 1) for line in status.splitlines())["GENERATION"]
    assert re.fullmatch("[a-f0-9]{64}", generation)
    rc, _, _ = shell(f'sh {entry} recover --expected-generation "{generation}"')
    assert rc != 0 and JOURNAL.exists()
    BUSY.unlink()
    deploy("recover")
    assert not JOURNAL.exists() and (HOME / "autostart.sh").read_text() == "obsolete hook"
    assert not (HOME / ".bootstrap").exists()
    assert (CACHE / "phone-state/paired").read_text() == "keep"
    print("Interrupted migration refused busy recovery, restored legacy data after fresh idle evidence")
    deploy("upgrade-repair")
    assert (LIVE / "phone-state/paired").read_text() == "keep"
    mock("missing").touch()
    start = time.monotonic()
    assert restore._restore_allplay()["ok"]
    elapsed = time.monotonic() - start
    assert elapsed < 15  # coldBoot waits up to 90s for a fresh sample.
    assert "token" not in ap.run("check")
    mock("missing").unlink()
    print(f"Healthy instance confirmed in {elapsed:.2f}s without motion; no install token")
    (HOME / ".bootstrap/install.sh").write_text("exit 1")
    repair = restore._restore_allplay()
    assert not repair["ok"] and "修复" in repair["msg"], repair
    assert "CHAIN=no" in shell("sh /home/allplay-tesla/live/install.sh status")[1]
    assert shell("sh /home/allplay-tesla/live/install.sh boot")[0] != 0
    deploy("repair")
    Path("/tmp/mock-updater").unlink()
    assert restore._restore_allplay()["ok"] and Path("/tmp/mock-updater").exists()
    print("Broken bootstrap rejected, explicit repair and service restart passed")
    interrupt("repair", "gate75")
    BUSY.touch()
    time.sleep(6)
    assert JOURNAL.exists()
    BUSY.unlink()
    for _ in range(30):
        if not JOURNAL.exists():
            break
        time.sleep(1)
    assert not JOURNAL.exists() and (LIVE / "phone-state/paired").read_text() == "keep"
    assert "STATE=ready" in shell("sh /home/allplay-tesla/live/install.sh status")[1]
    print("Delayed recovery waited for idle and restored ready state")
    snapshot_recovery()
    observe_recovery(partial=False)
    observe_recovery(partial=True)
    repair_damaged_install()
    reject_late_busy()


if __name__ == "__main__":
    main()
