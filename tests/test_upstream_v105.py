#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Tests for upstream v1.0.5 sync: force LF for Windows-generated car scripts.

对应上游 c1b4c1b（v1.0.5）：
  1. render_fixip 在 Windows 上必须写出纯 LF 的 fixip.sh（不能使用会翻译 \n 的文本模式写）；
     CRLF 的模板也要先规范成 LF 再注入。对应上游 tests/test_rootssh_kit.py
     test_fixip_output_is_pure_lf_on_windows。
  2. 仓库里的 fixip.template.sh（mac 与 win/scripts 两份）本身是纯 LF。
     对应上游 test_repository_fixip_template_is_lf。
  3. .gitattributes 固定 *.sh / *.command 为 LF、*.bat 为 CRLF，防止 Windows autocrlf
     把车机脚本检成 CRLF。
  4. car/offline-bundle.sh 打包时把 install.sh / prepare-command.sh 规范成 LF，
     不依赖工作区换行；对应上游 car_kit._prepare_staging 的同样修复与
     tests/test_car_gui.py test_scripts_bundle_normalizes_crlf_for_windows_checkout。
"""
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MAC = os.path.join(ROOT, "mac")
WIN_SCRIPTS = os.path.join(ROOT, "win", "scripts")
CAR = os.path.join(ROOT, "car")
if MAC not in sys.path:
    sys.path.insert(0, MAC)

import make_fixip  # noqa: E402

HAS_KEYGEN = bool(shutil.which("ssh-keygen"))


def _copy_keys(dst):
    """在 dst 生成本机测试密钥（仓库不再携带私钥，issue #44）。"""
    import ssh_keys
    Path(dst).mkdir(parents=True, exist_ok=True)
    ssh_keys.ensure_keys(dst)
    return Path(dst)


class FixipLFTests(unittest.TestCase):
    def test_sources_are_identical_mac_and_win(self):
        with open(os.path.join(MAC, "make_fixip.py"), "rb") as f1, \
             open(os.path.join(WIN_SCRIPTS, "make_fixip.py"), "rb") as f2:
            self.assertEqual(f1.read(), f2.read())

    def test_repository_fixip_template_is_lf(self):
        for path in (os.path.join(MAC, "fixip.template.sh"),
                     os.path.join(WIN_SCRIPTS, "fixip.template.sh")):
            data = Path(path).read_bytes()
            self.assertNotIn(b"\r", data, path)
            self.assertTrue(data.startswith(b"#!/bin/sh\n"), path)

    @unittest.skipUnless(HAS_KEYGEN, "需要 ssh-keygen")
    def test_fixip_output_is_pure_lf_on_windows(self):
        # 模拟 Windows 工作区的 CRLF 模板，以及 Windows 上文本模式 open(..., 'w')
        # 把 \n 翻译成 \r\n 的行为；渲染结果必须是纯 LF，否则车机 /bin/sh 无法解析。
        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(MAC, "fixip.template.sh")
            raw = Path(src).read_text(encoding="utf-8").replace("\n", "\r\n")
            Path(os.path.join(td, "fixip.template.sh")).write_bytes(raw.encode("utf-8"))
            _copy_keys(os.path.join(td, "ssh"))
            original_open = open

            def windows_text_open(path, mode="r", *args, **kwargs):
                # 文本模式写入时模拟 Windows 的换行翻译（二进制模式不变）。
                if "w" in mode and "b" not in mode:
                    kwargs = dict(kwargs)
                    kwargs["newline"] = "\r\n"
                return original_open(path, mode, *args, **kwargs)

            with mock.patch("builtins.open", side_effect=windows_text_open):
                dst = make_fixip.render_fixip(td, ["192.168.50.2"], "AA:BB:CC:DD:EE:FF",
                                              key_dir=os.path.join(td, "ssh"), out_dir=td)
            data = Path(dst).read_bytes()
            self.assertNotIn(b"\r", data)
            self.assertNotIn(b"\r\n", data)
            self.assertGreater(data.count(b"\n"), 50)
            self.assertTrue(data.startswith(b"#!/bin/sh\n"))
            self.assertIn(b"ssh-ed25519 AAAA", data)
            self.assertEqual(subprocess.run(["sh", "-n", dst]).returncode, 0)

    @unittest.skipUnless(HAS_KEYGEN, "需要 ssh-keygen")
    def test_fixip_output_is_lf_on_every_platform(self):
        # macOS 上也必须是 LF（不能依赖平台默认的文本模式行为）。
        for src_dir in (MAC, WIN_SCRIPTS):
            with tempfile.TemporaryDirectory() as td:
                shutil.copyfile(os.path.join(src_dir, "fixip.template.sh"),
                                os.path.join(td, "fixip.template.sh"))
                _copy_keys(os.path.join(td, "ssh"))
                dst = make_fixip.render_fixip(td, ["192.168.50.2"], "aa:bb:cc:dd:ee:ff",
                                              key_dir=os.path.join(td, "ssh"), out_dir=td)
                self.assertNotIn(b"\r", Path(dst).read_bytes(), src_dir)
                self.assertEqual(subprocess.run(["sh", "-n", dst]).returncode, 0)


class GitAttributesTests(unittest.TestCase):
    def test_gitattributes_forces_lf_for_car_scripts(self):
        path = os.path.join(ROOT, ".gitattributes")
        self.assertTrue(os.path.isfile(path))
        text = Path(path).read_text(encoding="utf-8")
        rules = {}
        for line in text.splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            parts = line.split()
            rules[parts[0]] = " ".join(parts[1:])
        self.assertEqual(rules.get("*.sh"), "text eol=lf")
        self.assertEqual(rules.get("*.command"), "text eol=lf")
        self.assertEqual(rules.get("*.bat"), "text eol=crlf")


class OfflineBundleLFTests(unittest.TestCase):
    def test_scripts_bundle_normalizes_crlf_for_windows_checkout(self):
        # 把 car/ 拷到临时目录并把 .sh 改成 CRLF，模拟 Windows 工作区；
        # 打包结果里的脚本必须是纯 LF 且 sh -n 通过。
        with tempfile.TemporaryDirectory() as td:
            for name in ("install.sh", "prepare-command.sh", "offline-bundle.sh"):
                shutil.copyfile(os.path.join(CAR, name), os.path.join(td, name))
            for name in ("install.sh", "prepare-command.sh"):
                p = Path(td) / name
                p.write_bytes(p.read_bytes().replace(b"\n", b"\r\n"))
            cp = subprocess.run(["sh", os.path.join(td, "offline-bundle.sh"), "--scripts-only"],
                                cwd=td, capture_output=True, text=True)
            self.assertEqual(cp.returncode, 0, cp.stderr + cp.stdout)
            outs = list((Path(td) / "dist").glob("tailscale-kit-scripts-*.tar.gz"))
            self.assertEqual(len(outs), 1, outs)
            with tarfile.open(outs[0], "r:gz") as tf:
                for name in ("install.sh", "prepare-command.sh"):
                    data = tf.extractfile("tailscale-kit/" + name).read()
                    self.assertNotIn(b"\r", data, name)
                    self.assertIn(b"\n", data, name)
                extracted = Path(td) / "extracted"
                extracted.mkdir()
                tf.extractall(extracted)
            check = subprocess.run(["sh", "-n", str(extracted / "tailscale-kit" / "install.sh")],
                                   capture_output=True, text=True)
            self.assertEqual(check.returncode, 0, check.stderr)

    def test_offline_bundle_uses_lf_normalizer_not_raw_cp(self):
        with open(os.path.join(CAR, "offline-bundle.sh"), encoding="utf-8") as f:
            src = f.read()
        self.assertIn("copy_script_lf", src)
        self.assertIn("tr -d '\\r'", src)
        self.assertNotIn('cp "$SCRIPT_DIR/install.sh" "$_dst/install.sh"', src)
        self.assertNotIn('cp "$SCRIPT_DIR/prepare-command.sh" "$_dst/prepare-command.sh"', src)


if __name__ == "__main__":
    unittest.main()
