"""Offline checks for the AllPlay installer, including the staging shell in a sandbox."""
import hashlib
import io
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest import mock

# Narrow test selections may skip the early discovery module.
if __package__:
    from . import test_000_transport_guard
else:
    import test_000_transport_guard
import json

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "mac"))
import allplay as ap

SHA = "b" * 40
NAME = ap.PREFIX + SHA + ".tar.gz"
TAG = "atom-11-" + SHA[:10]
URL = "https://github.com/%s/releases/download/%s/%s" % (ap.REPO, TAG, NAME)
IDS = {key: str(i) * 40 for i, key in enumerate(ap.LIBS, 1)}


def package(extra=None, omit=(), changes=None):
    files = dict.fromkeys(ap.FILES - set(omit), b"sample")
    files[ap.PROFILE + "qtcar.buildids"] = "".join(
        "ALLPLAY_QTCAR_%s_BUILD_ID=%s\n" % pair for pair in IDS.items()).encode()
    if "install.sh" in files:
        files["install.sh"] = (ROOT / "tests/allplay_fixture.sh").read_bytes()
    files["VERSION"] = (SHA + "\n").encode()
    files["BUILD"] = b"11\n"
    files["SHA256SUMS"] = "".join(
        hashlib.sha256(content).hexdigest() + "  " + name + "\n"
        for name, content in files.items() if name != "SHA256SUMS").encode()
    files.update(changes or {})
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w:gz") as tar:
        for path, content in sorted(files.items()):
            item = tarfile.TarInfo("allplay-tesla/" + path)
            item.size = len(content)
            item.mode = 0o755 if path in ap.PROGRAMS else 0o644
            tar.addfile(item, io.BytesIO(content))
        if extra:
            tar.addfile(extra)
    raw = data.getvalue()
    return dict(name=NAME, id=22, tag=TAG, commit=SHA, state="uploaded", size=len(raw),
                browser_download_url=URL, checksum_url=URL + ".sha256",
                digest="sha256:" + hashlib.sha256(raw).hexdigest()), raw


def checksum(item):
    return (item["digest"][7:] + "  " + item["name"] + "\n").encode()


class PackageTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.cache = Path(temp.name) / "atom-full.tar.gz"
        patch = mock.patch.object(ap, "cache_file", return_value=self.cache)
        patch.start()
        self.addCleanup(patch.stop)

    def test_latest_release_requires_matching_package_and_checksum(self):
        item, data = package()
        hosted = dict(item, name=NAME.replace("-full-", "-hosted-"))
        sha = dict(name=NAME + ".sha256", size=145, state="uploaded",
                   browser_download_url=URL + ".sha256")
        release = dict(tag_name=TAG, target_commitish=SHA, draft=False, prerelease=False, assets=[hosted, item, sha])
        with mock.patch.object(ap, "fetch", side_effect=[json.dumps(release), checksum(item), data]) as fetch:
            self.assertIn(SHA[:10], ap.run("verify")["msg"])
            self.assertEqual(fetch.call_args_list[0].args[0], "https://api.github.com/repos/" + ap.REPO + "/releases/latest")
        for changes in (dict(draft=True), dict(prerelease=True), dict(assets=[hosted, sha]),
                        dict(tag_name="atom-12-aaaaaaaaaa"), dict(tag_name="v1"),
                        dict(target_commitish="main"), dict(target_commitish=SHA[:10] + "a" * 30),
                        dict(assets=[item]), dict(assets=[item, item, sha]),
                        dict(assets=[dict(item, browser_download_url="https://example.org/foreign"), sha])):
            with mock.patch.object(ap, "fetch", return_value=json.dumps(dict(release, **changes))):
                with self.assertRaises(ValueError):
                    ap.latest()

    def test_identity_upload_requires_probed_ssh_host(self):
        path = self.cache.parent / "known hosts"
        response = subprocess.CompletedProcess([], 0, b"", b"")
        with mock.patch.object(subprocess, "run", return_value=response) as invoke:
            for data, policy in ((b"", "accept-new"), (b"test input", "yes")):
                ap.model_manager._ssh_input("test", data, host_file=path)
                args = invoke.call_args.args[0]
                self.assertIn("StrictHostKeyChecking=" + policy, args)
                self.assertNotIn("StrictHostKeyChecking=no", args)
                self.assertIn('UserKnownHostsFile="' + path.as_posix() + '"', args)
                self.assertNotIn("test input", " ".join(args))
                self.assertEqual(invoke.call_args.kwargs["input"], data)

    def test_release_download_does_not_require_vehicle_or_cli(self):
        item, data = package()
        with mock.patch.object(ap, "latest", return_value=item), \
                mock.patch.object(ap, "fetch", side_effect=[checksum(item), data]), \
                mock.patch.object(ap, "remote", side_effect=AssertionError("vehicle")), \
                mock.patch.object(subprocess, "run", side_effect=AssertionError("command")):
            result = ap.run("verify")
        self.assertIn(TAG, result["msg"])
        self.assertNotIn("token", result)
        self.assertEqual(self.cache.read_bytes(), data)

    def test_timeout_keeps_switch_and_backup_receipts(self):
        partial = ("BACKUP=/home/allplay-tesla/backup-1\nINSTALLED=" + SHA + "\n").encode()
        timeout = subprocess.TimeoutExpired("offline", 1, output=partial)
        with mock.patch.object(subprocess, "run", side_effect=timeout):
            with self.assertRaisesRegex(ValueError, "(?s)切换至.*backup-1"):
                ap.remote("offline", host_file=self.cache, applying=True)

    def test_archive_limits(self):
        import gzip
        for data in (b"x" * (ap.LIMIT + 1), gzip.compress(b"x" * (2 * ap.LIMIT + 1))):
            with self.assertRaises(ValueError):
                ap.verify(dict(size=len(data), digest="sha256:" + hashlib.sha256(data).hexdigest()), data)

    def test_query_shows_artifact_without_download(self):
        item, _ = package()
        with mock.patch.object(ap, "latest", return_value=item), mock.patch.object(ap, "fetch") as download:
            self.assertIn(NAME, ap.run("latest")["msg"])
            download.assert_not_called()

    def test_cache_requires_current_metadata_and_matching_bytes(self):
        item, data = package()
        self.cache.write_bytes(b"old")
        with mock.patch.object(ap, "latest", return_value=item) as lookup, \
                mock.patch.object(ap, "fetch", side_effect=[checksum(item), data, checksum(item)]) as download:
            self.assertIn("已下载", ap.run("verify")["msg"])
            self.assertEqual(self.cache.read_bytes(), data)
            self.assertIn("已复用", ap.run("verify")["msg"])
            self.assertEqual(lookup.call_count, 2)
            self.assertEqual(download.call_args_list.count(mock.call(URL, ap.LIMIT)), 1)
            lookup.side_effect = ValueError("offline")
            with self.assertRaisesRegex(ValueError, "offline"):
                ap.run("verify")

    def test_invalid_download_never_replaces_cache(self):
        item, _ = package()
        self.cache.write_bytes(b"previous")
        for replies in ([checksum(item), b"bad"], [b"wrong"]):
            with mock.patch.object(ap, "latest", return_value=item), \
                    mock.patch.object(ap, "fetch", side_effect=replies):
                with self.assertRaisesRegex(ValueError, "校验"):
                    ap.run("verify")
            self.assertEqual(self.cache.read_bytes(), b"previous")

    def test_reject_damaged_or_unexpected_content(self):
        item, data = package()
        with self.assertRaisesRegex(ValueError, "SHA-256"):
            ap.verify(item, data[:-1])
        link = tarfile.TarInfo("allplay-tesla/identity")
        link.type = tarfile.SYMTYPE
        link.linkname = "/"
        for extra in (link, tarfile.TarInfo("../x")):
            with self.assertRaisesRegex(ValueError, "文件或权限"):
                ap.verify(*package(extra=extra))

    def test_legacy_and_mismatched_release_rejected_before_ssh(self):
        for opts, reason in [
            (dict(omit=["install.sh"]), "旧版"),
            (dict(omit=["bin/allplay-updater"]), "缺少组件"),
            (dict(changes={"VERSION": b"a" * 40 + b"\n"}), "VERSION"),
            (dict(changes={"BUILD": b"12\n"}), "BUILD"),
            (dict(changes={"install.sh": b"changed"}), "SHA256SUMS"),
        ]:
            item, data = package(**opts)
            with mock.patch.object(ap, "latest", return_value=item), \
                    mock.patch.object(ap, "fetch", side_effect=[checksum(item), data]), \
                    mock.patch.object(ap, "remote") as remote, self.assertRaisesRegex(ValueError, reason):
                ap.run("check")
            remote.assert_not_called()

    def test_latest_does_not_disable_diagnosis_or_replace_its_result(self):
        swift = (ROOT / "mac/app/RootSSH/main.swift").read_text()
        windows = (ROOT / "win/PageAllPlay.cs").read_text()
        self.assertIn("if query { apQuerying = true } else { apBusy = true }", swift)
        self.assertIn("guard request == apRequest else { return }", swift)
        self.assertIn("if (query) latest.Enabled = false;", windows)
        self.assertIn("else identity.Enabled = buttons.Enabled = false;", windows)
        self.assertIn("panel.IsDisposed || request != requestId", windows)

    def test_both_platforms(self):
        self.assertEqual((ROOT / "mac/allplay.py").read_bytes(),
                         (ROOT / "win/scripts/allplay.py").read_bytes())
        for name in ("mac/build.sh", "mac/app/RootSSH/main.swift", "win/PageAllPlay.cs"):
            self.assertIn("allplay.py", (ROOT / name).read_text())
        for name in ("mac/app/RootSSH/main.swift", "win/PageAllPlay.cs"):
            view = (ROOT / name).read_text()
            self.assertIn("只读诊断", view)
            self.assertIn("修复并升级", view)
            self.assertIn("下载并校验", view)
            self.assertIn('"verify"', view)
            self.assertIn("MFi 身份文件", view)
            self.assertIn("清除选择", view)
            self.assertIn("--mfi-dir", view)
            self.assertIn("立即启动", view)
            self.assertIn("回滚", view)
            self.assertNotIn("不会自动启动服务", view)


@unittest.skipUnless(Path("/bin/sh").is_file() and shutil.which("sha256sum"), "requires sh and sha256sum")
class InstallTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.home = self.root / "home"
        self.dest = self.home / "live"
        (self.root / "tmp").mkdir()
        (self.root / "pid").write_text("42")
        (self.root / "cpu").write_text("model name : Intel(R) Atom(TM)")
        (self.root / "boot").write_text("ab000000-0000-0000-0000-000000000000")
        maps = []
        for key, name in ap.LIBS.items():
            file = self.root / (name + ".so.1")
            file.write_bytes(bytes.fromhex("7f454c4602010000040000001400000003000000474e5500" + IDS[key]))
            maps.append("0-1 r-xp 00 00:00 1 " + str(file))
        (self.root / "maps").write_text("\n".join(maps))
        self.item, self.data = package()
        self.uploads = 0
        self.fault = ""
        for obj, attr, kw in [(ap, "cache_file", {"return_value": self.root / "cache.tar.gz"}),
                              (ap, "latest", {"return_value": self.item}),
                              (ap, "fetch", {"side_effect": lambda url, limit: checksum(self.item) if url.endswith(".sha256") else self.data}),
                              (ap.model_manager, "_ssh_input", {"side_effect": self.local})]:
            patch = mock.patch.object(obj, attr, **kw)
            patch.start()
            self.addCleanup(patch.stop)

    def local(self, cmd, data, timeout, host_file=None):
        if host_file and not data:
            host_file.write_text("local ssh-ed25519 " + getattr(self, "peer", "c2FtcGxl"))
        if data:
            self.assertTrue(host_file and host_file.is_file())
        if data and "expected_old=" not in cmd:
            self.assertEqual(data, self.data)
        elif data:
            self.uploads += 1
            self.assertGreaterEqual(timeout, 360)
        for path, name in [("/run/$marker", "run/$marker"), ("/proc/cpuinfo", "cpu"), ("/run/service/qtcar/qtcar.pid", "pid"),
                           ("/proc/$pid/maps", "maps"), ("/proc/sys/kernel/random/boot_id", "boot"),
                           ("/home/allplay-tesla", "home"), ("/tmp/allplay-tesla", "tmp/allplay-tesla"), ("/tmp/.rootssh-", "tmp/.rootssh-")]:
            cmd = cmd.replace(path, str(self.root / name))
        cmd = 'export TEST_ROOT="$PWD"; uname() { echo x86_64; };\n' + self.fault + cmd
        p = subprocess.run(["/bin/sh", "-c", cmd], input=data, capture_output=True,
                           cwd=self.root, timeout=timeout)
        out = p.stdout.replace(str(self.home).encode(), b"/home/allplay-tesla")
        self.assertFalse(list((self.root / "tmp").glob(".rootssh-*")))
        return p.returncode, out, p.stderr

    def make_pair(self):
        # Disposable local test certificate; no Apple identity or real credentials.
        from datetime import datetime, timedelta, timezone
        try:
            from cryptography import x509
        except ModuleNotFoundError as exc:
            if exc.name != "cryptography":
                raise
            self.skipTest("MFi tests require cryptography")
        from cryptography.hazmat.primitives import hashes, serialization as ser
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.hazmat.primitives.serialization import pkcs7
        folder = self.root / "测试 身份"
        folder.mkdir(exist_ok=True)
        now = datetime.now(timezone.utc)
        key = ec.generate_private_key(ec.SECP256R1())
        subject = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "offline.invalid")])
        cert = (x509.CertificateBuilder().subject_name(subject).issuer_name(subject)
                .public_key(key.public_key()).serial_number(1).not_valid_before(now)
                .not_valid_after(now + timedelta(days=1)).sign(key, hashes.SHA256()))
        (folder / "identity.pk8").write_bytes(key.private_bytes(
            ser.Encoding.DER, ser.PrivateFormat.PKCS8, ser.NoEncryption()))
        (folder / "certificate.p7b").write_bytes(pkcs7.serialize_certificates([cert], ser.Encoding.DER))
        return folder

    def test_local_validation_never_connects(self):
        folder = self.make_pair()
        message = ap.run("mfi", mfi_dir=folder)["msg"]
        self.assertIn("匹配", message)
        self.assertNotIn(str(folder), message)
        ap.latest.assert_not_called()
        ap.fetch.assert_not_called()
        ap.model_manager._ssh_input.assert_not_called()

    def test_refuse_incomplete_invalid_symlink_and_mismatched_pair(self):
        folder = self.make_pair()
        old = (folder / "identity.pk8").read_bytes()
        self.make_pair()
        key = folder / "identity.pk8"
        key.write_bytes(old)
        with self.assertRaisesRegex(ValueError, "不匹配"):
            ap.run("check", mfi_dir=folder)
        key.write_bytes(b"invalid")
        with self.assertRaisesRegex(ValueError, "解析"):
            ap.run("check", mfi_dir=folder)
        key.unlink()
        with self.assertRaisesRegex(ValueError, "无法读取"):
            ap.run("check", mfi_dir=folder)
        key.symlink_to(folder / "certificate.p7b")
        with self.assertRaisesRegex(ValueError, "普通文件"):
            ap.run("check", mfi_dir=folder)
        ap.model_manager._ssh_input.assert_not_called()
        ap.fetch.assert_not_called()

    def test_first_install_with_identity(self):
        folder = self.make_pair()
        check = ap.run("check", mfi_dir=folder)
        self.assertIn("将写入", check["msg"])
        self.assertIn("SSH 指纹", check["msg"])
        self.assertEqual(self.uploads, 0)
        result = ap.run("install", check["token"], mfi_dir=folder)
        self.assertIn("已写入", result["msg"])
        self.assertEqual(self.uploads, 1)
        self.assertEqual((self.dest / "identity").stat().st_mode & 0o777, 0o700)
        for name in ("identity.pk8", "certificate.p7b"):
            path = self.dest / "identity" / name
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertTrue(path.read_bytes() == (folder / name).read_bytes())
            self.assertNotIn(path.read_bytes(), ap.cache_file().read_bytes())

    def test_changed_pair_or_host_requires_recheck(self):
        folder = self.make_pair()
        token = ap.run("check", mfi_dir=folder)["token"]
        self.make_pair()
        with self.assertRaisesRegex(ValueError, "已变化"):
            ap.run("install", token, mfi_dir=folder)
        token = ap.run("check", mfi_dir=folder)["token"]
        self.peer = "ZGlmZmVyZW50"
        with self.assertRaisesRegex(ValueError, "已变化"):
            ap.run("install", token, mfi_dir=folder)
        with self.assertRaisesRegex(ValueError, "已变化"):
            ap.run("install", token)
        self.assertEqual(self.uploads, 0)

    def test_replacing_identity_keeps_old_backup_and_pairing(self):
        folder = self.make_pair()
        live = self.existing()
        for name in ("identity.pk8", "certificate.p7b"):
            (live / "identity" / name).write_bytes(b"old")
        check = ap.run("check", mfi_dir=folder)
        self.assertIn("替换", check["msg"])
        ap.run("upgrade-repair", check["token"], mfi_dir=folder)
        backup = self.home / "previous"
        for name in ("identity.pk8", "certificate.p7b"):
            self.assertTrue((live / "identity" / name).read_bytes() == (folder / name).read_bytes())
            self.assertTrue((backup / "identity" / name).read_bytes() == b"old")
        self.assertEqual((live / "phone-state/keep").read_text(), "data")

    def test_transfer_failure_drops_staged_identity(self):
        folder = self.make_pair()
        live = self.existing()
        self.fault = "dd() { return 1; }\n"
        token = ap.run("check", mfi_dir=folder)["token"]
        with self.assertRaisesRegex(ValueError, "MFi 文件传输失败"):
            ap.run("upgrade-repair", token, mfi_dir=folder)
        self.assertEqual((live / "identity/keep").read_text(), "data")
        self.assertFalse((self.home / "previous").exists())

    def test_first_install(self):
        check = ap.run("check")
        self.assertIn("缺少授权", check["msg"])
        self.assertFalse(self.dest.exists())
        result = ap.run("install", check["token"])
        self.assertIn("健康检查通过", result["msg"])
        self.assertEqual((self.dest / "VERSION").read_text().strip(), SHA)
        self.assertEqual(self.uploads, 1)
        self.assertEqual(ap.latest.call_count, 2)
        self.assertEqual(ap.fetch.call_args_list.count(mock.call(URL, ap.LIMIT)), 1)
        self.assertEqual(ap.run("check")["operation"], "repair")

    def existing(self):
        self.home.mkdir()
        (self.home / "autostart.sh").write_text("SOURCE=/home/allplay-tesla/live")
        live = self.home / "live"
        (live / "bin").mkdir(parents=True)
        (live / "restart_media.sh").write_text("old")
        (live / "bin/allplay-rootd").write_text("old")
        for folder in ("phone-state", "identity", "wired-pair"):
            (live / folder).mkdir()
            (live / folder / "keep").write_text("data")
        return live

    def test_read_only_diagnosis_without_release_or_identity(self):
        live = self.existing()
        (live / ".rootssh-version").write_text(SHA)
        (self.home / ".transaction").write_text("pending")
        with mock.patch.object(ap, "read_mfi", side_effect=AssertionError):
            result = ap.run("diagnose", mfi_dir="ignored")
        self.assertEqual(set(result), {"msg"})
        self.assertIn("未完成事务", result["msg"])
        self.assertIn(SHA[:10], result["msg"])
        ap.latest.assert_not_called()
        ap.fetch.assert_not_called()
        self.assertEqual(ap.model_manager._ssh_input.call_args.args[1], b"")
        self.assertFalse((self.root / "cache.tar.gz").exists())

    def test_broken_hook_requires_explicit_repair_upgrade(self):
        live = self.existing()
        (self.home / "autostart.sh").write_text("broken")
        (live / "VERSION").write_text("a" * 40)
        (live / "BUILD").write_text("10")
        preview = ap.run("check")
        self.assertEqual(preview["operation"], "upgrade-repair")
        self.assertIn("修复并升级", preview["msg"])
        with self.assertRaisesRegex(ValueError, "已变化"):
            ap.run("install", preview["token"])
        self.assertEqual(self.uploads, 0)
        ap.run("upgrade-repair", preview["token"])
        self.assertEqual((live / "VERSION").read_text().strip(), SHA)

    def test_persistent_backup(self):
        live = self.existing()
        result = ap.run("upgrade-repair", ap.run("check")["token"])
        backup = self.home / "previous"
        self.assertIn("previous", result["msg"])
        self.assertEqual((backup / "bin/allplay-rootd").read_text(), "old")
        self.assertEqual((live / "bin/allplay-rootd").read_text(), "sample")
        for folder in ("phone-state", "identity", "wired-pair"):
            self.assertEqual((live / folder / "keep").read_text(), "data")
        self.assertEqual((live / "BUILD").read_text().strip(), "11")

    def test_shared_lock_version_race_and_rollback(self):
        live = self.existing()
        for error in ("车机正在升级", "版本已变化", "启动失败，已回滚", "回滚失败"):
            (self.root / "error").write_text(error)
            with self.assertRaisesRegex(ValueError, error):
                ap.run("upgrade-repair", ap.run("check")["token"])
            self.assertEqual((live / "bin/allplay-rootd").read_text(), "old")

    def test_auto_update_between_preview_and_install(self):
        live = self.existing()
        token = ap.run("check")["token"]
        (live / "VERSION").write_text(SHA)
        (live / "BUILD").write_text("11")
        with self.assertRaisesRegex(ValueError, "已变化"):
            ap.run("install", token)
        self.assertEqual(ap.run("check")["operation"], "repair")
        self.assertEqual(self.uploads, 0)
        folder = self.make_pair()
        ap.run("repair", ap.run("check", mfi_dir=folder)["token"], folder)
        self.assertEqual(self.uploads, 1)

    def test_update_keeps_vehicle_settings(self):
        self.existing()
        settings = self.home / ".updates/settings"
        settings.parent.mkdir()
        settings.write_text('{"Mode":2}')
        ap.run("upgrade-repair", ap.run("check")["token"])
        self.assertEqual(settings.read_text(), '{"Mode":2}')

    def test_newer_or_conflicting_build_blocks_downgrade(self):
        live = self.existing()
        (live / "VERSION").write_text("a" * 40)
        for build in ("11", "12"):
            (live / "BUILD").write_text(build)
            with self.assertRaisesRegex(ValueError, "阻止覆盖"):
                ap.run("check")
        self.assertEqual(self.uploads, 0)

    def test_busy_unknown_parking_and_same_version_change(self):
        live = self.existing()
        (live / "VERSION").write_text(SHA)
        (live / "BUILD").write_text("11")
        flags = self.root / "flags"
        for busy, parked, error in [("yes", "yes", "正在安装"), ("no", "no", "P 挡")]:
            flags.write_text(f"STATE=pending\nRUNNING=no\nUPDATER=no\nBUSY={busy}\nPARKED={parked}\n")
            diagnostics = ap.run("check")
            self.assertNotIn("token", diagnostics)
            self.assertIn(error, diagnostics["msg"])
        flags.write_text("STATE=degraded\nRUNNING=yes\nUPDATER=no\nBUSY=no\nPARKED=yes\n")
        preview = ap.run("check")
        self.assertIn("更新服务未就绪", preview["msg"])
        self.assertEqual(preview["operation"], "repair")
        with self.assertRaisesRegex(ValueError, "变化"):
            ap.run("install", preview["token"])
        (self.root / "generation").write_text("b" * 64)
        with self.assertRaisesRegex(ValueError, "变化"):
            ap.run("repair", preview["token"])
        self.assertEqual(self.uploads, 0)

    def test_read_only_motion_and_idle_diagnostics(self):
        protocol = self.root / "protocol"
        for motion, idle in (("missing", "yes"), ("invalid", "yes"), ("stale", "yes"), ("fresh", "no")):
            protocol.write_text(f"PROTOCOL=2\nCHAIN=no\nMOTION={motion}\nIDLE={idle}\n")
            diagnostic = ap.run("check")
            self.assertNotIn("token", diagnostic)
            self.assertIn("空闲心跳" if idle == "no" else "车况源", diagnostic["msg"])
            with self.assertRaisesRegex(ValueError, "仅诊断"):
                ap.run("install", "invalid")
        protocol.write_text("PROTOCOL=1\n")
        with self.assertRaisesRegex(ValueError, "状态协议"):
            ap.run("check")
        self.assertEqual(self.uploads, 0)

    def test_damaged_chain_offers_explicit_repair(self):
        live = self.existing()
        (live / "VERSION").write_text(SHA)
        (live / "BUILD").write_text("11")
        (live / "install.sh").write_text("broken")
        (self.root / "protocol").write_text("PROTOCOL=2\nCHAIN=no\nMOTION=fresh\nIDLE=yes\n")
        preview = ap.run("check")
        self.assertEqual(preview["operation"], "repair")
        self.assertIn("需修复", preview["msg"])
        with self.assertRaisesRegex(ValueError, "(?s)未确认.*备份目录"):
            ap.run("repair", preview["token"])

    def test_pending_requires_independent_observation_before_token_and_again_before_upload(self):
        (self.root / "flags").write_text("STATE=pending\nRUNNING=yes\nUPDATER=no\nBUSY=no\nPARKED=yes\n")
        proof = self.root / "observer"
        for answer in ("", "no", "unknown"):
            proof.write_text("RECOVERY_IDLE=" + answer + "\n" if answer else "")
            result = ap.run("check")
            self.assertNotIn("token", result)
            self.assertIn("恢复空闲证据", result["msg"])
        proof.write_text("RECOVERY_IDLE=yes\n")
        approved = ap.run("check")
        self.assertEqual(approved["operation"], "recover")
        proof.write_text("RECOVERY_IDLE=no\n")
        with self.assertRaisesRegex(ValueError, "恢复空闲证据"):
            ap.run("recover", approved["token"])
        self.assertEqual(self.uploads, 0)

    def test_recovery_receipt_must_match_observed_state(self):
        (self.root / "flags").write_text("STATE=pending\nRUNNING=no\nUPDATER=no\nBUSY=no\nPARKED=yes\n")
        (self.root / "restored-health").write_text("ready")
        with self.assertRaisesRegex(ValueError, "恢复回执"):
            ap.run("recover", ap.run("check")["token"])

    def test_invalid_mode_requires_explicit_reset_and_confirmed_backup(self):
        self.existing()
        (self.root / "invalid-mode").touch()
        preview = ap.run("check")
        self.assertEqual(preview["operation"], "repair-reset")
        self.assertIn("自动更新将关闭", preview["msg"])
        with self.assertRaisesRegex(ValueError, "已变化"):
            ap.run("repair", preview["token"])
        self.assertEqual(self.uploads, 0)
        msg = ap.run("repair-reset", preview["token"])["msg"]
        self.assertIn("previous/config", msg)
        self.assertIn("自动更新已关闭", msg)

    def test_reset_missing_backup_is_not_success(self):
        self.existing()
        (self.root / "invalid-mode").touch()
        (self.root / "missing-receipt").touch()
        with self.assertRaisesRegex(ValueError, "未确认原配置备份"):
            ap.run("repair-reset", ap.run("check")["token"])

    def test_degraded_recovery_returns_backup_then_requires_new_confirmation(self):
        self.existing()
        (self.root / "flags").write_text("STATE=pending\nRUNNING=no\nUPDATER=no\nBUSY=no\nPARKED=yes\n")
        (self.root / "invalid-mode").touch()
        preview = ap.run("check")
        self.assertEqual(preview["operation"], "recover")
        result = ap.run("recover", preview["token"])
        self.assertNotIn("token", result)
        self.assertIn("仍需修复", result["msg"])
        self.assertIn("previous", result["msg"])
        self.assertEqual(ap.run("check")["operation"], "repair-reset")

    def test_recover_separately(self):
        (self.root / "flags").write_text("STATE=pending\nRUNNING=no\nUPDATER=no\nBUSY=no\nPARKED=yes\n")
        preview = ap.run("check")
        self.assertEqual(preview["operation"], "recover")
        (self.root / "protocol").write_text("PROTOCOL=2\nCHAIN=no\nMOTION=fresh\nIDLE=no\n")
        with self.assertRaisesRegex(ValueError, "空闲"):
            ap.run("recover", preview["token"])
        self.assertEqual(self.uploads, 0)
        (self.root / "protocol").unlink()
        self.assertIn("当前未安装", ap.run("recover", ap.run("check")["token"])["msg"])

    def test_service_clears_previous_failure_without_second_apply(self):
        (self.root / "fail-once").touch()
        ap.run("install", ap.run("check")["token"])
        self.assertEqual(self.uploads, 1)
        self.assertFalse((self.root / "fail-once").exists())

    def test_post_install_status_required(self):
        self.existing()
        (self.root / "wrong").touch()
        with self.assertRaisesRegex(ValueError, "(?s)未确认.*切换至.*previous"):
            ap.run("upgrade-repair", ap.run("check")["token"])

    def test_migrate_temporary_install(self):
        self.existing().rename(self.root / "tmp/allplay-tesla")
        preview = ap.run("check")
        self.assertIn("迁移临时安装", preview["msg"])
        ap.run("upgrade-repair", preview["token"])
        self.assertEqual((self.dest / "wired-pair/keep").read_text(), "data")

    def test_refuse_changed_boot(self):
        token = ap.run("check")["token"]
        (self.root / "boot").write_text("c" * 36)
        with self.assertRaisesRegex(ValueError, "已变化"):
            ap.run("install", token)
        self.assertEqual(self.uploads, 0)

    def test_new_build_requires_confirmation(self):
        token = ap.run("check")["token"]
        with mock.patch.object(ap, "latest", return_value=dict(self.item, id=99)):
            with self.assertRaisesRegex(ValueError, "已变化"):
                ap.run("install", token)
        self.assertEqual(self.uploads, 0)

    def test_refuse_unknown_layout(self):
        (self.existing() / "restart_media.sh").unlink()
        with self.assertRaisesRegex(ValueError, "布局不受支持"):
            ap.run("check")

    def test_missing_checksum_tool_stops_before_upload(self):
        self.fault = 'command() { return 1; }\n'
        with self.assertRaisesRegex(ValueError, "缺少 sha256sum"):
            ap.run("check")
        self.assertEqual(self.uploads, 0)

    def test_remote_checksum_failure_keeps_live(self):
        live = self.existing()
        self.fault = 'sha256sum() { case "$1" in *.tgz) echo bad;; *) command sha256sum "$1";; esac; }\n'
        with self.assertRaisesRegex(ValueError, "车机端安装包校验失败"):
            ap.run("install", ap.run("check")["token"])
        self.assertEqual((live / "bin/allplay-rootd").read_text(), "old")
        self.assertFalse((self.home / "previous").exists())

    def test_incompatible_library_and_cpu(self):
        (self.root / "libQtCore.so.1").write_bytes(b"wrong")
        with self.assertRaisesRegex(ValueError, "libQtCore"):
            ap.run("check")
        (self.root / "cpu").write_text("AMD")
        with self.assertRaisesRegex(ValueError, "Intel Atom"):
            ap.run("check")
        self.assertEqual(self.uploads, 0)
