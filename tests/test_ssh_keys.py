#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Tests for upstream v1.0.4 sync: SSH keypair repair, fixip.new trigger, tunnel probe."""
import json
import importlib.util
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MAC = os.path.join(ROOT, "mac")
WIN_SCRIPTS = os.path.join(ROOT, "win", "scripts")
if MAC not in sys.path:
    sys.path.insert(0, MAC)

import ssh_keys  # noqa: E402
import make_fixip  # noqa: E402
import make_usb  # noqa: E402
import car_config  # noqa: E402

HAS_KEYGEN = bool(shutil.which("ssh-keygen"))


def _copy_keys(dst):
    """在 dst 生成本机测试密钥（仓库不再携带私钥，issue #44）。"""
    Path(dst).mkdir(parents=True, exist_ok=True)
    ssh_keys.ensure_keys(dst)
    ssh_keys._keypair_check_cache.clear()   # 后续 ensure_keys 重新校验（对齐原“从仓库拷贝钥匙”行为）
    return Path(dst)


class SSHKeyTests(unittest.TestCase):
    def setUp(self):
        ssh_keys._keypair_check_cache.clear()

    def test_pub_material_ignores_comment_and_blank(self):
        self.assertEqual(
            ssh_keys._pub_material("\n# comment\nssh-ed25519 AAAAC3Nza comment text\n"),
            "ssh-ed25519 AAAAC3Nza",
        )
        self.assertEqual(ssh_keys._pub_material("   \n# only comment\n"), "")

    @unittest.skipUnless(HAS_KEYGEN, "需要 ssh-keygen")
    def test_readonly_matching_keys_not_modified_and_modes_preserved(self):
        with tempfile.TemporaryDirectory() as td:
            base = _copy_keys(os.path.join(td, "ssh"))
            before = {}
            for n in ("id_tesla", "id_rev", "host_rev_key"):
                priv = base / n
                pub = Path(str(priv) + ".pub")
                before[n] = (priv.read_bytes(), pub.read_bytes(),
                             priv.stat().st_mode & 0o777, pub.stat().st_mode & 0o777)
            paths = ssh_keys.ensure_keys(base)
            self.assertEqual(set(paths), {"tesla", "rev", "host_rev"})
            self.assertEqual(paths["tesla"], base / "id_tesla")
            self.assertEqual(paths["rev"], base / "id_rev")
            self.assertEqual(paths["host_rev"], base / "host_rev_key")
            for n in ("id_tesla", "id_rev", "host_rev_key"):
                priv = base / n
                pub = Path(str(priv) + ".pub")
                self.assertEqual((priv.read_bytes(), pub.read_bytes(),
                                  priv.stat().st_mode & 0o777,
                                  pub.stat().st_mode & 0o777), before[n])
            self.assertEqual(sorted(os.listdir(base)),
                             ["host_rev_key", "host_rev_key.pub", "id_rev",
                              "id_rev.pub", "id_tesla", "id_tesla.pub"])

    @unittest.skipUnless(HAS_KEYGEN, "需要 ssh-keygen")
    def test_mismatched_pub_raises_readonly_and_preserves_all_files(self):
        with tempfile.TemporaryDirectory() as td:
            base = _copy_keys(os.path.join(td, "ssh"))
            priv = base / "id_tesla"
            pub = base / "id_tesla.pub"
            old_stat = pub.stat()
            pub.write_text((base / "id_rev.pub").read_text(encoding="utf-8"),
                           encoding="utf-8")
            os.utime(pub, ns=(old_stat.st_atime_ns, old_stat.st_mtime_ns + 1_000_000))
            priv_before = priv.read_bytes(); pub_before = pub.read_bytes()
            priv_mode = priv.stat().st_mode & 0o777
            pub_mode = pub.stat().st_mode & 0o777
            listing = sorted(os.listdir(base))
            with self.assertRaises(ssh_keys.SSHKeyError) as cm:
                ssh_keys.ensure_keys(base)
            msg = str(cm.exception)
            self.assertIn("不匹配", msg)
            self.assertIn("只读校验", msg)
            self.assertIn("不会自动替换或覆盖", msg)
            self.assertIn("请自行备份", msg)
            self.assertEqual(priv.read_bytes(), priv_before)
            self.assertEqual(pub.read_bytes(), pub_before)
            self.assertEqual(priv.stat().st_mode & 0o777, priv_mode)
            self.assertEqual(pub.stat().st_mode & 0o777, pub_mode)
            self.assertEqual(sorted(os.listdir(base)), listing)
            self.assertFalse(Path(str(priv) + ".old").exists())
            self.assertFalse(Path(str(pub) + ".old").exists())

    @unittest.skipUnless(HAS_KEYGEN, "需要 ssh-keygen")
    def test_missing_pub_created_exclusive_0600_without_touching_private(self):
        with tempfile.TemporaryDirectory() as td:
            base = _copy_keys(os.path.join(td, "ssh"))
            priv = base / "id_rev"
            pub = base / "id_rev.pub"
            priv_before = priv.read_bytes(); priv_mode = priv.stat().st_mode & 0o777
            pub.unlink()
            ssh_keys.ensure_keys(base)
            self.assertEqual(priv.read_bytes(), priv_before)
            self.assertEqual(priv.stat().st_mode & 0o777, priv_mode)
            self.assertTrue(pub.exists())
            self.assertEqual(pub.stat().st_mode & 0o777, 0o600)
            keygen = shutil.which("ssh-keygen")
            _txt, expected = ssh_keys._derive_pub_material(priv, keygen)
            self.assertEqual(ssh_keys._pub_material(pub.read_text(encoding="utf-8")), expected)
            self.assertEqual(sorted(os.listdir(base)),
                             ["host_rev_key", "host_rev_key.pub", "id_rev",
                              "id_rev.pub", "id_tesla", "id_tesla.pub"])

    @unittest.skipUnless(HAS_KEYGEN, "需要 ssh-keygen")
    def test_invalid_existing_pub_raises_readonly_without_overwriting(self):
        with tempfile.TemporaryDirectory() as td:
            base = _copy_keys(os.path.join(td, "ssh"))
            priv = base / "id_tesla"
            pub = base / "id_tesla.pub"
            bad_pub = b"not-a-valid-public-key\n"
            pub.write_bytes(bad_pub)
            priv_before = priv.read_bytes(); listing = sorted(os.listdir(base))
            with self.assertRaises(ssh_keys.SSHKeyError) as cm:
                ssh_keys.ensure_keys(base)
            msg = str(cm.exception)
            self.assertIn("公钥已存在但内容无效", msg)
            self.assertIn("只读校验", msg)
            self.assertIn("不会自动覆盖", msg)
            self.assertIn("请自行备份", msg)
            self.assertEqual(priv.read_bytes(), priv_before)
            self.assertEqual(pub.read_bytes(), bad_pub)
            self.assertEqual(sorted(os.listdir(base)), listing)

    @unittest.skipUnless(HAS_KEYGEN, "需要 ssh-keygen")
    def test_missing_private_with_pub_raises_readonly_preserves_pub(self):
        with tempfile.TemporaryDirectory() as td:
            base = _copy_keys(os.path.join(td, "ssh"))
            priv = base / "id_rev"
            pub = base / "id_rev.pub"
            pub_before = pub.read_bytes(); listing = sorted(os.listdir(base))
            priv.unlink()
            with self.assertRaises(ssh_keys.SSHKeyError) as cm:
                ssh_keys.ensure_keys(base)
            msg = str(cm.exception)
            self.assertIn("缺少私钥但存在公钥", msg)
            self.assertIn("只读校验", msg)
            self.assertIn("请自行备份", msg)
            self.assertFalse(priv.exists())
            self.assertEqual(pub.read_bytes(), pub_before)
            self.assertEqual(sorted(os.listdir(base)),
                             [x for x in listing if x != "id_rev"])

    @unittest.skipUnless(HAS_KEYGEN, "需要 ssh-keygen")
    def test_generation_when_both_missing_created_0600_at_creation_time(self):
        with tempfile.TemporaryDirectory() as td:
            base = _copy_keys(os.path.join(td, "ssh"))
            priv = base / "id_rev"
            pub = base / "id_rev.pub"
            other_before = {n: (base / n).read_bytes()
                            for n in ("id_tesla", "id_tesla.pub",
                                      "host_rev_key", "host_rev_key.pub")}
            priv.unlink(); pub.unlink()
            real_open = os.open
            watched = []
            def spy_open(path, flags, mode=0o777, *a, **kw):
                fd = real_open(path, flags, mode, *a, **kw)
                if str(path) in (str(priv), str(pub)):
                    st = os.fstat(fd)
                    watched.append((str(path), flags, mode, st.st_mode & 0o777))
                return fd
            with mock.patch.object(ssh_keys.os, "open", side_effect=spy_open):
                ssh_keys.ensure_keys(base)
            self.assertTrue(priv.exists() and pub.exists())
            self.assertEqual(priv.stat().st_mode & 0o777, 0o600)
            self.assertEqual(pub.stat().st_mode & 0o777, 0o600)
            # 创建瞬间（os.open 返回 fd 立刻 fstat）就是 0600，且有 O_EXCL
            self.assertEqual(len(watched), 2, watched)
            by_path = {x[0]: x for x in watched}
            for p in (priv, pub):
                flags, mode, created_mode = by_path[str(p)][1:]
                self.assertEqual(mode, 0o600)
                self.assertEqual(created_mode, 0o600)
                self.assertTrue(flags & os.O_EXCL)
            keygen = shutil.which("ssh-keygen")
            _txt, expected = ssh_keys._derive_pub_material(priv, keygen)
            self.assertEqual(ssh_keys._pub_material(pub.read_text(encoding="utf-8")), expected)
            for n, data in other_before.items():
                self.assertEqual((base / n).read_bytes(), data)
            self.assertEqual([f for f in os.listdir(base) if f.startswith(".sshkeys-")], [])
            self.assertFalse(Path(str(priv) + ".old").exists())

    @unittest.skipUnless(HAS_KEYGEN, "需要 ssh-keygen")
    def test_missing_pub_exclusive_conflict_does_not_overwrite(self):
        with tempfile.TemporaryDirectory() as td:
            base = _copy_keys(os.path.join(td, "ssh"))
            priv = base / "id_rev"
            pub = base / "id_rev.pub"
            priv_before = priv.read_bytes(); priv_mode = priv.stat().st_mode & 0o777
            pub.unlink()
            real_create = ssh_keys._create_exclusive_600
            def conflict_on_pub(path, data):
                if str(path) == str(pub) and not pub.exists():
                    fd = os.open(str(pub), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                    try:
                        os.write(fd, b"EXTERNAL-PUB\n")
                    finally:
                        os.close(fd)
                return real_create(path, data)
            with mock.patch.object(ssh_keys, "_create_exclusive_600", side_effect=conflict_on_pub):
                with self.assertRaises(ssh_keys.SSHKeyError) as cm:
                    ssh_keys.ensure_keys(base)
            self.assertIn("公钥路径在创建前已出现", str(cm.exception))
            self.assertIn("拒绝覆盖", str(cm.exception))
            self.assertEqual(priv.read_bytes(), priv_before)
            self.assertEqual(priv.stat().st_mode & 0o777, priv_mode)
            self.assertEqual(pub.read_bytes(), b"EXTERNAL-PUB\n")

    @unittest.skipUnless(HAS_KEYGEN, "需要 ssh-keygen")
    def test_generation_or_publish_failure_leaves_no_partial_final_keys(self):
        with tempfile.TemporaryDirectory() as td:
            base = _copy_keys(os.path.join(td, "ssh"))
            priv = base / "id_rev"
            pub = base / "id_rev.pub"
            priv.unlink(); pub.unlink()
            real_run = subprocess.run
            def fail_generate(args, *a, **kw):
                if "-t" in args and "ed25519" in args:
                    return mock.Mock(returncode=1, stdout="", stderr="simulated generate failure")
                return real_run(args, *a, **kw)
            with mock.patch.object(ssh_keys.subprocess, "run", side_effect=fail_generate):
                with self.assertRaises(ssh_keys.SSHKeyError) as cm:
                    ssh_keys.ensure_keys(base)
            self.assertIn("生成 SSH 密钥失败", str(cm.exception))
            self.assertFalse(priv.exists()); self.assertFalse(pub.exists())
            self.assertEqual([f for f in os.listdir(base) if f.startswith(".sshkeys-")], [])
            # 发布公钥时失败：清理本次刚创建的私钥，保持双方均不存在
            real_create = ssh_keys._create_exclusive_600
            def fail_pub(path, data):
                if str(path) == str(pub):
                    raise OSError(5, "simulated pub publish failure")
                return real_create(path, data)
            with mock.patch.object(ssh_keys, "_create_exclusive_600", side_effect=fail_pub):
                with self.assertRaises(ssh_keys.SSHKeyError) as cm2:
                    ssh_keys.ensure_keys(base)
            self.assertIn("创建 SSH 密钥对失败", str(cm2.exception))
            self.assertFalse(priv.exists()); self.assertFalse(pub.exists())

    @unittest.skipUnless(HAS_KEYGEN, "需要 ssh-keygen")
    def test_uncertain_stat_read_timeout_tool_error_preserve_originals(self):
        with tempfile.TemporaryDirectory() as td:
            base = _copy_keys(os.path.join(td, "ssh"))
            priv = base / "id_tesla"
            pub = base / "id_tesla.pub"
            priv_before = priv.read_bytes(); pub_before = pub.read_bytes()
            priv_mode = priv.stat().st_mode & 0o777; pub_mode = pub.stat().st_mode & 0o777
            listing = sorted(os.listdir(base))
            # 1) 文件属性读取失败
            real_stat = os.stat
            def stat_fail(path, *a, **kw):
                if str(path) == str(pub):
                    raise PermissionError(13, "simulated stat denied", str(path))
                return real_stat(path, *a, **kw)
            with mock.patch.object(ssh_keys.os, "stat", side_effect=stat_fail):
                with self.assertRaises(ssh_keys.SSHKeyError) as cm:
                    ssh_keys.ensure_keys(base)
            self.assertIn("无法读取 SSH 密钥文件属性", str(cm.exception))
            self.assertIn("未改动任何现有文件", str(cm.exception))
            self.assertEqual(priv.read_bytes(), priv_before)
            self.assertEqual(pub.read_bytes(), pub_before)
            # 2) 校验进程超时
            with mock.patch.object(ssh_keys.subprocess, "run",
                                   side_effect=subprocess.TimeoutExpired("ssh-keygen", 15)):
                with self.assertRaises(ssh_keys.SSHKeyError) as cm:
                    ssh_keys.ensure_keys(base)
            self.assertIn("超时", str(cm.exception))
            self.assertIn("无法确认", str(cm.exception))
            self.assertIn("未改动任何现有文件", str(cm.exception))
            self.assertEqual(priv.read_bytes(), priv_before)
            self.assertEqual(pub.read_bytes(), pub_before)
            # 3) 校验进程非零/工具异常
            with mock.patch.object(
                    ssh_keys.subprocess, "run",
                    return_value=mock.Mock(returncode=255, stdout="", stderr="Permission denied")):
                with self.assertRaises(ssh_keys.SSHKeyError) as cm:
                    ssh_keys.ensure_keys(base)
            self.assertIn("无法确认", str(cm.exception))
            self.assertIn("未改动任何现有文件", str(cm.exception))
            self.assertEqual(priv.read_bytes(), priv_before)
            self.assertEqual(pub.read_bytes(), pub_before)
            # 4) 公钥文本解码失败
            bad_pub = b"\xff\xfe\x00not-utf8"
            old_stat = pub.stat()
            pub.write_bytes(bad_pub)
            os.utime(pub, ns=(old_stat.st_atime_ns, old_stat.st_mtime_ns + 1_000_000))
            ssh_keys._keypair_check_cache.clear()
            with self.assertRaises(ssh_keys.SSHKeyError) as cm:
                ssh_keys.ensure_keys(base)
            self.assertIn("无法确认", str(cm.exception))
            self.assertIn("未改动任何现有文件", str(cm.exception))
            self.assertEqual(priv.read_bytes(), priv_before)
            self.assertEqual(pub.read_bytes(), bad_pub)
            self.assertEqual(priv.stat().st_mode & 0o777, priv_mode)
            self.assertEqual(pub.stat().st_mode & 0o777, pub_mode)
            self.assertEqual(sorted(os.listdir(base)), listing)

    @unittest.skipUnless(HAS_KEYGEN, "需要 ssh-keygen")
    def test_missing_pub_derive_failure_preserves_private(self):
        with tempfile.TemporaryDirectory() as td:
            base = _copy_keys(os.path.join(td, "ssh"))
            priv = base / "id_tesla"
            pub = base / "id_tesla.pub"
            priv_before = priv.read_bytes(); priv_mode = priv.stat().st_mode & 0o777
            pub.unlink()
            real_run = subprocess.run
            def fail_derive(args, *a, **kw):
                if "-y" in args:
                    raise subprocess.TimeoutExpired(args, 15)
                return real_run(args, *a, **kw)
            with mock.patch.object(ssh_keys.subprocess, "run", side_effect=fail_derive):
                with self.assertRaises(ssh_keys.SSHKeyError) as cm:
                    ssh_keys.ensure_keys(base)
            self.assertIn("超时", str(cm.exception))
            self.assertIn("已保留原私钥", str(cm.exception))
            self.assertEqual(priv.read_bytes(), priv_before)
            self.assertEqual(priv.stat().st_mode & 0o777, priv_mode)
            self.assertFalse(pub.exists())
            def rc_derive(args, *a, **kw):
                if "-y" in args:
                    return mock.Mock(returncode=255, stdout="", stderr="bad key")
                return real_run(args, *a, **kw)
            with mock.patch.object(ssh_keys.subprocess, "run", side_effect=rc_derive):
                with self.assertRaises(ssh_keys.SSHKeyError) as cm2:
                    ssh_keys.ensure_keys(base)
            self.assertIn("返回非零", str(cm2.exception))
            self.assertIn("已保留原私钥", str(cm2.exception))
            self.assertEqual(priv.read_bytes(), priv_before)
            self.assertFalse(pub.exists())

    def test_ssh_keygen_unavailable_skips_validation_without_error(self):
        with tempfile.TemporaryDirectory() as td:
            base = _copy_keys(os.path.join(td, "ssh"))
            pub = base / "id_tesla.pub"
            pub.write_text((base / "id_rev.pub").read_text(encoding="utf-8"),
                           encoding="utf-8")
            priv_before = (base / "id_tesla").read_bytes()
            pub_before = pub.read_bytes()
            listing = sorted(os.listdir(base))
            with mock.patch.object(ssh_keys, "_keygen_exe",
                                   side_effect=ssh_keys.SSHKeyError("no ssh-keygen")):
                ssh_keys.ensure_keys(base)
            self.assertEqual((base / "id_tesla").read_bytes(), priv_before)
            self.assertEqual(pub.read_bytes(), pub_before)
            self.assertEqual(sorted(os.listdir(base)), listing)

    @unittest.skipUnless(HAS_KEYGEN, "需要 ssh-keygen")
    def test_pair_check_cache_avoids_repeated_keygen(self):
        with tempfile.TemporaryDirectory() as td:
            base = _copy_keys(os.path.join(td, "ssh"))
            calls = {"n": 0}
            real_run = subprocess.run

            def counting_run(*a, **kw):
                calls["n"] += 1
                return real_run(*a, **kw)

            ssh_keys._keypair_check_cache.clear()
            with mock.patch.object(ssh_keys.subprocess, "run", side_effect=counting_run):
                ssh_keys.ensure_keys(base)
                first = calls["n"]
                self.assertEqual(first, 3)
                ssh_keys.ensure_keys(base)
                self.assertEqual(calls["n"], first)

    def test_no_auto_replace_or_backup_code_and_dual_scripts_identical(self):
        with open(os.path.join(MAC, "ssh_keys.py"), encoding="utf-8") as f:
            src = f.read()
        with open(os.path.join(WIN_SCRIPTS, "ssh_keys.py"), encoding="utf-8") as f:
            win_src = f.read()
        self.assertEqual(src, win_src)
        for token in ("allow_replace", ".old", "_replace_keypair",
                      "_backup_existing_file", "_rollback_targets", "回滚"):
            self.assertNotIn(token, src, token)
        for token in ("O_EXCL", "0o600", "ok", "mismatch", "incomplete_pub", "uncertain"):
            self.assertIn(token, src, token)


class FixipAndTriggerTests(unittest.TestCase):
    def test_templates_use_placeholders_not_static_keys(self):
        for path in (os.path.join(MAC, "fixip.template.sh"),
                     os.path.join(WIN_SCRIPTS, "fixip.template.sh")):
            with open(path, encoding="utf-8") as f:
                text = f.read()
            self.assertIn("__TESLA_AUTH_PUBKEY__", text)
            self.assertIn("__REV_PRIVATE_KEY__", text)
            self.assertNotIn("AAAAC3NzaC1lZDI1NTE5AAAAIItNlI1mXEKNMuc9B4U1QkN7GiRM4Oardt+uYHjFeo0z", text)
            self.assertNotIn("-----BEGIN OPENSSH PRIVATE KEY-----", text)

    @unittest.skipUnless(HAS_KEYGEN, "需要 ssh-keygen")
    def test_render_fixip_injects_current_paired_keys_and_runs_sh_n(self):
        for src_dir in (MAC, WIN_SCRIPTS):
            with tempfile.TemporaryDirectory() as td:
                shutil.copyfile(os.path.join(src_dir, "fixip.template.sh"),
                                os.path.join(td, "fixip.template.sh"))
                _copy_keys(os.path.join(td, "ssh"))
                dst = make_fixip.render_fixip(td, ["192.168.50.2"], "aa:bb:cc:dd:ee:ff",
                                              key_dir=os.path.join(td, "ssh"), out_dir=td)
                with open(dst, encoding="utf-8") as f:
                    text = f.read()
                self.assertNotIn("__TESLA_AUTH_PUBKEY__", text)
                self.assertNotIn("__REV_PRIVATE_KEY__", text)
                self.assertNotIn("__PC_IPS__", text)
                self.assertNotIn("__PC_MAC__", text)
                self.assertIn("192.168.50.2", text)
                self.assertIn("aa:bb:cc:dd:ee:ff", text)
                tesla_pub = ssh_keys._pub_material(
                    Path(os.path.join(td, "ssh", "id_tesla.pub")).read_text(encoding="utf-8"))
                self.assertIn(tesla_pub, text)
                rev_priv = Path(os.path.join(td, "ssh", "id_rev")).read_text(encoding="utf-8").strip()
                self.assertIn(rev_priv, text)
                cp = subprocess.run(["sh", "-n", dst], capture_output=True, text=True)
                self.assertEqual(cp.returncode, 0, cp.stderr)

    def test_trigger_command_fixip_new_structure_length_and_syntax(self):
        cmd = make_usb.trigger_cmd(["192.168.0.22"])
        self.assertIn("/home/tesla/fixip.new", cmd)
        self.assertIn("mv /home/tesla/fixip.new /home/tesla/fixip.sh", cmd)
        self.assertIn("sh /home/tesla/fixip.sh && exit; done", cmd)
        self.assertNotIn("&& break;", cmd)
        self.assertNotIn("done; chmod", cmd)
        self.assertLessEqual(len(cmd.encode("utf-8")), 474)
        cp = subprocess.run(["sh", "-n", "-c", cmd], capture_output=True, text=True)
        self.assertEqual(cp.returncode, 0, cp.stderr)
        # 474 字节上限校验
        many = ["192.168.%d.%d" % (i // 250, i % 250 + 1) for i in range(30)]
        with self.assertRaises(ValueError):
            make_usb.trigger_cmd(many)

    def test_mac_win_trigger_tunnel_static_contracts(self):
        with open(os.path.join(MAC, "app", "RootSSH", "main.swift"), encoding="utf-8") as f:
            swift = f.read()
        for token in ("/home/tesla/fixip.new",
                      "mv /home/tesla/fixip.new /home/tesla/fixip.sh",
                      "sh /home/tesla/fixip.sh && exit; done",
                      "474", "--tunnel-status", "tunnelError"):
            self.assertIn(token, swift, token)
        with open(os.path.join(ROOT, "win", "PageHome.cs"), encoding="utf-8") as f:
            page = f.read()
        for token in ("/home/tesla/fixip.new",
                      "mv /home/tesla/fixip.new /home/tesla/fixip.sh",
                      "sh /home/tesla/fixip.sh && exit; done",
                      "474", "TunnelStatus", "tErr"):
            self.assertIn(token, page, token)
        with open(os.path.join(ROOT, "win", "Backend.cs"), encoding="utf-8") as f:
            backend = f.read()
        for token in ("TunnelStatus", "car_config.py", "--tunnel-status", "up", "error"):
            self.assertIn(token, backend, token)
        with open(os.path.join(ROOT, "win", "ServiceMgr.cs"), encoding="utf-8") as f:
            svc = f.read()
        for token in ("make_fixip.py", "--nics", "--mac", "LocalMac"):
            self.assertIn(token, svc, token)
        # Windows 脚本目录需与 mac 同步包含生成/密钥校验所需脚本
        for f in ("make_fixip.py", "netinfo.py", "ssh_keys.py"):
            self.assertTrue(os.path.exists(os.path.join(WIN_SCRIPTS, f)), f)
        with open(os.path.join(MAC, "ssh_keys.py"), encoding="utf-8") as f1, \
             open(os.path.join(WIN_SCRIPTS, "ssh_keys.py"), encoding="utf-8") as f2:
            self.assertEqual(f1.read(), f2.read())


class TunnelProbeTests(unittest.TestCase):
    def test_tunnel_probe_not_listening(self):
        car_config._tunnel_probe["error"] = ""
        with mock.patch.object(car_config, "port_open", return_value=False):
            st = car_config.tunnel_status()
        self.assertFalse(st["up"])
        self.assertEqual(st["port"], 2200)
        self.assertIn("2200", st["error"])
        self.assertIn("未监听", st["error"])

    def test_tunnel_probe_permission_denied_message(self):
        car_config._tunnel_probe["error"] = ""
        with mock.patch.object(car_config, "port_open", return_value=True), \
             mock.patch.object(car_config, "ssh_run",
                               return_value=(255, "", "debug1: ...\r\nPermission denied (publickey).\r\n")):
            st = car_config.tunnel_status()
        self.assertFalse(st["up"])
        self.assertIn("拒绝 root 公钥", st["error"])
        self.assertIn("重新制作 U 盘", st["error"])
        self.assertIn("id_tesla", st["error"])

    def test_tunnel_probe_other_error_last_line_and_success(self):
        car_config._tunnel_probe["error"] = ""
        with mock.patch.object(car_config, "port_open", return_value=True), \
             mock.patch.object(car_config, "ssh_run",
                               return_value=(255, "", "line1\nssh: connect to host 127.0.0.1 port 2200: Connection refused\r\n")):
            st = car_config.tunnel_status()
        self.assertFalse(st["up"])
        self.assertEqual(st["error"], "ssh: connect to host 127.0.0.1 port 2200: Connection refused")
        with mock.patch.object(car_config, "port_open", return_value=True), \
             mock.patch.object(car_config, "ssh_run", return_value=(0, "__OK__\n", "")):
            st2 = car_config.tunnel_status()
        self.assertTrue(st2["up"])
        self.assertEqual(st2["error"], "")


class KeyNotInRepoTests(unittest.TestCase):
    """上游 issue #44 / e03c40a：仓库不再携带车机私钥，改本机首次运行生成（app 私有目录）。"""

    def test_repo_has_no_key_material(self):
        # 仓库里 git 跟踪的密钥文件应已删除；模板里只剩占位符
        import subprocess
        out = subprocess.run(["git", "-C", ROOT, "ls-files"], capture_output=True, text=True).stdout
        for bad in ("mac/ssh/id_tesla", "mac/ssh/id_rev", "mac/ssh/host_rev_key",
                    "win/scripts/ssh/id_tesla", "win/scripts/ssh/id_rev",
                    "win/scripts/ssh/host_rev_key"):
            self.assertNotIn(bad, out)
        for rel in ("mac/fixip.template.sh", "win/scripts/fixip.template.sh",
                    "mac/lvm/ssh_agent.sh", "win/scripts/lvm/ssh_agent.sh"):
            with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
                txt = f.read()
            self.assertNotIn("AAAAC3NzaC1lZDI1NTE5AAAAIItNlI1mXEKNMuc9B4U1QkN7GiRM4Oardt+uYHjFeo0z", txt, rel)
            self.assertNotIn("-----BEGIN OPENSSH PRIVATE KEY-----", txt, rel)
            self.assertIn("__TESLA_AUTH_PUBKEY__", txt, rel)
            self.assertIn("__REV_PRIVATE_KEY__", txt, rel)

    def test_gitignore_covers_key_dirs(self):
        with open(os.path.join(ROOT, ".gitignore"), encoding="utf-8") as f:
            g = f.read()
        self.assertIn("mac/ssh/", g)
        self.assertIn("win/scripts/ssh/", g)

    def test_default_key_dir_is_app_private(self):
        d = ssh_keys.default_dir()
        self.assertNotIn(ROOT, os.path.abspath(d))
        if os.name == "nt":
            self.assertTrue(d.replace("\\", "/").endswith("TeslaRootSSH/ssh"))
        else:
            self.assertTrue(d.endswith("Library/Application Support/TeslaRootSSH/ssh"))
        paths = ssh_keys.key_paths()
        self.assertEqual(paths["tesla"], Path(d) / "id_tesla")
        self.assertEqual(paths["rev"], Path(d) / "id_rev")
        self.assertEqual(paths["host_rev"], Path(d) / "host_rev_key")

    @unittest.skipUnless(HAS_KEYGEN, "需要 ssh-keygen")
    def test_ensure_key_creates_missing_and_returns_path(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "Library" / "TeslaRootSSH" / "ssh"
            with mock.patch.object(ssh_keys, "default_dir", return_value=str(base)):
                p = ssh_keys.ensure_key("tesla")
                self.assertEqual(p, str(base / "id_tesla"))
                self.assertTrue(Path(p).exists())
                self.assertTrue((base / "id_rev").exists())
                self.assertTrue((base / "host_rev_key").exists())
                # 缺失时创建在 app 私有目录（base 本身还不存在也能建）
                self.assertTrue(base.is_dir())

    @unittest.skipUnless(HAS_KEYGEN, "需要 ssh-keygen")
    def test_agent_render_injects_generated_keys_within_limit(self):
        spec = importlib.util.spec_from_file_location("lvm_usb_sec", os.path.join(MAC, "lvm_usb.py"))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "ssh"
            base.mkdir()
            with mock.patch.object(mod.ssh_keys, "default_dir", return_value=str(base)):
                ag = mod.render_agent("192.168.1.10 10.0.0.2", 2222)
            a = ag.decode("ascii")
            self.assertLessEqual(len(ag), mod.AGENT_BYTES)
            self.assertIn('REV_HOSTS="192.168.1.10 10.0.0.2"', a)
            self.assertNotIn("__TESLA_AUTH_PUBKEY__", a)
            self.assertNotIn("__REV_PRIVATE_KEY__", a)
            self.assertIn("ssh-ed25519 ", a)
            self.assertIn("-----BEGIN OPENSSH PRIVATE KEY-----", a)
            # 是当前 temp 目录生成的公钥
            pub = ssh_keys.pub_material(
                (base / "id_tesla.pub").read_text(encoding="utf-8")).strip()
            self.assertIn(pub, a)

    def test_swift_and_cs_key_paths_use_app_private_dir(self):
        with open(os.path.join(MAC, "app", "RootSSH", "main.swift"), encoding="utf-8") as f:
            sw = f.read()
        self.assertIn('NSHomeDirectory() + "/Library/Application Support/TeslaRootSSH/ssh/id_tesla"', sw)
        self.assertNotIn('scriptsDir + "/ssh/id_tesla"', sw)
        self.assertNotIn('ssh -i ssh/id_tesla', sw)
        with open(os.path.join(ROOT, "win", "Backend.cs"), encoding="utf-8") as f:
            cs = f.read()
        self.assertIn('"TeslaRootSSH", "ssh", "id_tesla"', cs)
        self.assertIn('RunPython("ssh_keys.py"', cs)
        self.assertNotIn('Path.Combine(ScriptsDir, "ssh", "id_tesla")', cs)
        with open(os.path.join(ROOT, "win", "PageHome.cs"), encoding="utf-8") as f:
            ph = f.read()
        self.assertIn("Backend.TeslaKey", ph)
        self.assertNotIn('Path.Combine(Backend.ScriptsDir, "ssh", "id_tesla")', ph)

    @unittest.skipUnless(HAS_KEYGEN, "需要 ssh-keygen")
    def test_upgrade_does_not_adopt_public_legacy_scripts_ssh_keys(self):
        """旧版本随包 scripts/ssh 的密钥是公开过的：绝不沿用/迁移，而是生成新的本机密钥并提示轮换。"""
        import importlib.util
        with tempfile.TemporaryDirectory() as td:
            scripts = os.path.join(td, "scripts")
            os.makedirs(scripts)
            legacy = os.path.join(scripts, "ssh")
            os.makedirs(legacy)
            ssh_keys.ensure_keys(legacy)          # 旧版本随包的密钥（公开过的）
            old_priv = Path(legacy, "id_tesla").read_bytes()
            old_pub = Path(legacy, "id_tesla.pub").read_bytes()
            shutil.copy(os.path.join(MAC, "ssh_keys.py"), os.path.join(scripts, "ssh_keys.py"))
            appdir = os.path.join(td, "app", "TeslaRootSSH")
            spec = importlib.util.spec_from_file_location("sk_pkg_legacy", os.path.join(scripts, "ssh_keys.py"))
            m = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(m)
            with mock.patch.object(m, "appdata_dir", return_value=appdir):
                self.assertTrue(m.has_legacy_keys())
                self.assertIn("公开", m.legacy_key_note())
                p = m.ensure_keys()
                self.assertEqual(Path(p["tesla"]).parent, Path(appdir) / "ssh")
                # 新密钥与旧的不同（未沿用公开密钥）；旧目录原样保留、未被使用
                self.assertNotEqual(Path(p["tesla"]).read_bytes(), old_priv)
                self.assertNotEqual(Path(str(p["tesla"]) + ".pub").read_bytes(), old_pub)
                self.assertEqual(Path(legacy, "id_tesla").read_bytes(), old_priv)
                self.assertEqual(Path(legacy, "id_tesla.pub").read_bytes(), old_pub)
                # 旧目录里没有任何新文件被写入
                self.assertEqual(Path(legacy, "id_tesla").read_bytes(), old_priv)
                self.assertFalse(Path(appdir, "ssh", "id_tesla").samefile(Path(legacy, "id_tesla")))

    @unittest.skipUnless(HAS_KEYGEN, "需要 ssh-keygen")
    def test_partial_legacy_pub_only_never_blocks_fresh_key_generation(self):
        """旧目录残缺（只有公钥）时也不影响本机新密钥生成：不复制旧件，不留错配文件。"""
        with tempfile.TemporaryDirectory() as td:
            legacy = os.path.join(td, "ssh")
            os.makedirs(legacy)
            Path(legacy, "id_tesla.pub").write_text("ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIDummy\n")
            appdir = os.path.join(td, "app")
            base = os.path.join(appdir, "ssh")
            with mock.patch.object(ssh_keys, "default_dir", return_value=base):
                p = ssh_keys.ensure_keys()
            self.assertEqual(Path(p["tesla"]).parent, Path(base))
            for n in ("id_tesla", "id_rev", "host_rev_key"):
                self.assertTrue(Path(base, n).exists(), n)
                self.assertTrue(Path(base, n + ".pub").exists(), n)
            # 旧目录没被写入
            self.assertEqual(sorted(os.listdir(legacy)), ["id_tesla.pub"])

    def test_csproj_excludes_sensitive_scripts_from_release(self):
        """Windows 发布包不能带旧密钥目录 / 生成的 fixip.sh（含 id_rev 私钥）/ 其它私钥材料。"""
        with open(os.path.join(ROOT, "win", "TeslaRootSSH.csproj"), encoding="utf-8") as f:
            cs = f.read()
        self.assertIn("None Remove=", cs)
        self.assertIn("scripts/ssh/**", cs)
        self.assertIn("scripts/**/fixip.sh", cs)
        self.assertIn("scripts/**/*.pub", cs)
        self.assertIn("id_tesla", cs)
        self.assertIn("id_rev", cs)
        self.assertIn("host_rev_key", cs)
        # 显式 Include 也必须 Exclude，避免通配把敏感文件又加回来
        inc = [l for l in cs.splitlines() if "scripts\\**\\*" in l]
        self.assertTrue(inc, "找不到 scripts 的显式 None Include")
        self.assertIn("Exclude=", inc[0])
        self.assertIn("ssh", inc[0])

    def test_generated_fixip_is_ignored_on_both_platforms(self):
        with open(os.path.join(ROOT, ".gitignore"), encoding="utf-8") as f:
            g = f.read()
        self.assertIn("mac/fixip.sh", g)
        self.assertIn("win/scripts/fixip.sh", g)

    def test_readme_describes_both_rendered_key_materials_and_rotation(self):
        with open(os.path.join(ROOT, "README.md"), encoding="utf-8") as f:
            md = f.read()
        self.assertIn("id_rev", md)
        self.assertIn("会出现在生成的 `fixip.sh` 里", md)
        self.assertNotIn("只有**公钥**会被渲染进", md)
        self.assertIn("必须轮换密钥", md)

    def test_render_fixip_does_not_prefer_legacy_here_ssh(self):
        import inspect
        src = inspect.getsource(make_fixip.render_fixip)
        self.assertNotIn("local_ssh", src)
        self.assertNotIn("os.path.isdir", src)
        self.assertIn("key_dir", src)

    def test_build_and_scripts_use_app_private_key_dir(self):
        with open(os.path.join(MAC, "build.sh"), encoding="utf-8") as f:
            b = f.read()
        self.assertNotIn('cp -R ssh "$SCRIPTS/"', b)
        for name in ("mcu_mod.py", "car_config.py", "rev_ssh_server.py", "make_fixip.py",
                     "lvm_usb.py"):
            with open(os.path.join(MAC, name), encoding="utf-8") as f:
                src = f.read()
            self.assertNotIn('os.path.join(ROOT, "ssh", "id_tesla")', src, name)
            self.assertNotIn('os.path.join(BASE, "ssh")', src, name)


class TailscaleConnectivityTests(unittest.TestCase):
    """Tailscale 直连/隧道：车机 tailscaled 是 userspace-networking（无 tailscale0 网卡），
    车机 ssh 到 100.x 内核路由出不去 → 必须走它的 SOCKS5 代理（127.0.0.1:1055）；
    电脑的 pc_ips() 也要把 Tailscale 地址段（100.64/10）算进候选，fixip.sh 才带得上。"""

    def test_netinfo_treats_tailscale_cgnat_as_private(self):
        import netinfo
        self.assertTrue(netinfo._private("100.64.0.1"))
        self.assertTrue(netinfo._private("100.113.222.78"))
        self.assertTrue(netinfo._private("100.127.255.254"))
        self.assertFalse(netinfo._private("100.63.255.255"))
        self.assertFalse(netinfo._private("100.128.0.1"))
        self.assertFalse(netinfo._private("8.8.8.8"))

    def test_pc_ips_includes_tailscale_addresses(self):
        import netinfo
        fake = [("en1", "192.168.1.50", "aa:bb:cc:dd:ee:ff"),
                ("utun14", "100.113.222.78", None),
                ("lo0", "127.0.0.1", None)]
        with mock.patch.object(netinfo, "get_interfaces", return_value=fake), \
                mock.patch.object(netinfo, "primary_ip", return_value="192.168.1.50"):
            ips = netinfo.pc_ips()
        self.assertIn("100.113.222.78", ips)
        self.assertIn("192.168.1.50", ips)

    def test_revwatch_template_uses_tailscale_socks5_proxy(self):
        with open(os.path.join(MAC, "fixip.template.sh"), encoding="utf-8") as f:
            tpl = f.read()
        self.assertIn("ts_proxy_opt()", tpl)
        self.assertIn("SOCKS5:127.0.0.1:1055", tpl)
        self.assertIn("tailscale-kit/run/tailscaled.sock", tpl)
        self.assertIn('${PROXY:+"$PROXY"}', tpl)
        with open(os.path.join(WIN_SCRIPTS, "fixip.template.sh"), encoding="utf-8") as f:
            self.assertEqual(f.read(), tpl)

    def test_ts_proxy_opt_runs_correctly(self):
        import re as _re, subprocess as _sp
        with open(os.path.join(MAC, "fixip.template.sh"), encoding="utf-8") as f:
            tpl = f.read()
        m = _re.search(r"ts_proxy_opt\(\) \{.*?\n\}", tpl, _re.S)
        self.assertIsNotNone(m)
        with tempfile.TemporaryDirectory() as td:
            import socket as _socket
            sockdir = os.path.join(td, "ts"); os.makedirs(sockdir)
            sock = os.path.join(sockdir, "tailscaled.sock")
            _srv = _socket.socket(_socket.AF_UNIX, _socket.SOCK_STREAM)
            _srv.bind(sock)
            self.addCleanup(_srv.close)
            body = m.group(0).replace("/tmp/tailscale-kit/run/tailscaled.sock", sock) \
                               .replace("/home/tailscale-kit/run/tailscaled.sock", sock)
            probe = os.path.join(td, "p.sh")
            script = (
                "#!/bin/sh\n"
                "command() { return 0; }\n"
                + body + "\n"
                + "for H in 100.113.222.78 1.2.3.4 192.168.1.9; do\n"
                + "  out=$(ts_proxy_opt \"$H\"); rc=$?\n"
                + "  echo \"$H rc=$rc out=$out\"\n"
                + "done\n"
            )
            with open(probe, "w", encoding="utf-8") as fh:
                fh.write(script)
            r = _sp.run(["/bin/sh", probe], capture_output=True, text=True)
            lines = r.stdout.splitlines()
        self.assertTrue(any("100.113.222.78 rc=0 out=-o ProxyCommand=socat - SOCKS5:127.0.0.1:1055:%h:%p" in l for l in lines), lines)
        self.assertTrue(any(l.startswith("1.2.3.4 rc=0 out=") and "ProxyCommand" not in l for l in lines), lines)
        self.assertTrue(any(l.startswith("192.168.1.9 rc=0 out=") and "ProxyCommand" not in l for l in lines), lines)


if __name__ == "__main__":
    unittest.main()

