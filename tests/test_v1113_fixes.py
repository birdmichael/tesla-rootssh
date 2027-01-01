#!/usr/bin/env python3
"""v1.1.13 回归：运行期文件不许写进 App 包（会破签名封条 → TCC 授权失效）+ 移除豆包控车页。"""
import os
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MAC_DIR = os.path.join(ROOT, "mac")
WIN_DIR = os.path.join(ROOT, "win", "scripts")
if MAC_DIR not in sys.path:
    sys.path.insert(0, MAC_DIR)

import ssh_keys  # noqa: E402


def _read(rel):
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return f.read()


class TestRunDirOutsideBundle(unittest.TestCase):
    def test_run_dir_is_appdata_run(self):
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.object(ssh_keys, "appdata_dir", return_value=td):
                d = ssh_keys.run_dir()
            self.assertEqual(d, os.path.join(td, "run"))
            self.assertTrue(os.path.isdir(d))

    def test_agent_server_writes_to_run_dir_not_bundle(self):
        for d in (MAC_DIR, WIN_DIR):
            src = _read(os.path.join(d, "agent_server.py"))
            self.assertIn("RUNDIR = Path(ssh_keys.run_dir())", src, d)
            self.assertIn("LOG = RUNDIR / 'agent_srv.log'", src, d)
            self.assertIn("JOB = RUNDIR / 'job.txt'", src, d)
            self.assertIn("RESD = RUNDIR / 'remote'", src, d)
            self.assertIn("fp = RUNDIR / 'fixip.sh'", src, d)
            # 旧的包内写法不许再回来
            self.assertNotIn("ROOT / 'agent_srv.log'", src, d)
            self.assertNotIn("ROOT / 'fixip.sh'", src, d)

    def test_rev_ssh_server_log_in_run_dir(self):
        for d in (MAC_DIR, WIN_DIR):
            src = _read(os.path.join(d, "rev_ssh_server.py"))
            self.assertIn('LOG = os.path.join(ssh_keys.run_dir(), "rev_ssh.log")', src, d)

    def test_make_fixip_dst_in_run_dir(self):
        for d in (MAC_DIR, WIN_DIR):
            src = _read(os.path.join(d, "make_fixip.py"))
            self.assertIn("ssh_keys.run_dir()", src, d)
            self.assertNotIn("dst = os.path.join(here, 'fixip.sh')", src, d)
            self.assertNotIn("dst = os.path.join(HERE, 'fixip.sh')", src, d)
            # 模板仍从包内只读读取
            self.assertIn("tpl_path = os.path.join(here, 'fixip.template.sh')", src, d)

    def test_render_fixip_defaults_to_run_dir_not_here(self):
        import make_fixip
        with tempfile.TemporaryDirectory() as td:
            here = os.path.join(td, "scripts")
            appdata = os.path.join(td, "appdata")
            os.makedirs(here)
            with open(os.path.join(here, "fixip.template.sh"), "w", encoding="utf-8") as f:
                f.write("#!/bin/sh\n__PC_IPS__\n__PC_MAC__\n__TESLA_AUTH_PUBKEY__\n__REV_PRIVATE_KEY__\n")
            kdir = os.path.join(td, "keys")
            os.makedirs(kdir)
            for name, content in (("id_tesla.pub", "ssh-ed25519 AAAATEST test\n"),
                                  ("id_rev", "FAKE_REV_PRIV\n")):
                with open(os.path.join(kdir, name), "w", encoding="utf-8") as f:
                    f.write(content)
            fake_keys = {"tesla": os.path.join(kdir, "id_tesla"),
                         "rev": os.path.join(kdir, "id_rev"),
                         "host_rev": os.path.join(kdir, "host_rev_key")}
            with mock.patch.object(ssh_keys, "appdata_dir", return_value=appdata), \
                    mock.patch.object(ssh_keys, "ensure_keys", return_value=fake_keys):
                dst = make_fixip.render_fixip(here, ["192.168.1.2"], "aa:bb:cc:dd:ee:ff")
            self.assertEqual(dst, os.path.join(appdata, "run", "fixip.sh"))
            self.assertTrue(os.path.isfile(dst))
            self.assertFalse(os.path.exists(os.path.join(here, "fixip.sh")))

    def test_make_usb_diag_log_in_run_dir(self):
        src = _read("mac/make_usb.py")
        self.assertIn("os.path.join(ssh_keys.run_dir(),", src)
        self.assertNotIn("os.path.dirname(os.path.abspath(__file__)),\n                         'usb_diag_%s_%s.log'", src)

    def test_swift_run_dir_outside_bundle(self):
        sw = _read("mac/app/RootSSH/main.swift")
        self.assertIn("static var runDir: String", sw)
        self.assertIn("/Library/Application Support/TeslaRootSSH/run", sw)
        # 服务输出日志写 runDir，不再写进 scriptsDir
        self.assertIn('let logPath = Paths.runDir + "/" + script + ".out"', sw)
        self.assertNotIn('let logPath = Paths.scriptsDir + "/" + script + ".out"', sw)
        # 日志 tail 也去 runDir
        self.assertIn('cd \\(Backend.q(Paths.runDir)) && tail -n 40', sw)

    def test_win_run_dir_outside_scripts(self):
        cs = _read("win/Backend.cs")
        self.assertIn('public static string RunDir', cs)
        self.assertIn('"TeslaRootSSH", "run"', cs)
        self.assertIn('public static string OutputPath => Path.Combine(Backend.RunDir, "fixip.sh");',
                      _read("win/Fixip.cs"))
        self.assertIn('var logPath = Path.Combine(Backend.RunDir, logName);', _read("win/ServiceMgr.cs"))
        dl = _read("win/DebugLog.cs")
        for name in ("rev_ssh.log", "agent_srv.log", "rev.out", "agent.out"):
            self.assertIn('Path.Combine(Backend.RunDir, "%s")' % name, dl)

    def test_scripts_parity_after_move(self):
        for fname in ("ssh_keys.py", "agent_server.py", "rev_ssh_server.py", "make_fixip.py"):
            with open(os.path.join(MAC_DIR, fname), "rb") as fm, \
                    open(os.path.join(WIN_DIR, fname), "rb") as fw:
                self.assertEqual(fm.read(), fw.read(), fname)


class TestDoubaoRemoved(unittest.TestCase):
    def test_files_gone(self):
        for rel in ("mac/assistant_mod.py", "win/scripts/assistant_mod.py",
                    "win/PageAssistant.cs", "tests/test_assistant_mod.py"):
            self.assertFalse(os.path.exists(os.path.join(ROOT, rel)), rel)

    def test_no_references_left(self):
        for rel in ("mac/app/RootSSH/main.swift", "win/MainForm.cs", "mac/build.sh",
                    "README.md"):
            src = _read(rel)
            for needle in ("assistant_mod", "豆包", "PageAssistant", "AssistantView", "assistantStatus"):
                self.assertNotIn(needle, src, "%s still mentions %s" % (rel, needle))

    def test_page_enum_seven_pages_with_allplay(self):
        sw = _read("mac/app/RootSSH/main.swift")
        self.assertIn("case home, config, cmd, files, ai, mcu, allplay", sw)
        cs = _read("win/MainForm.cs")
        self.assertIn('Wrap("⑥ 车机补丁", PageMcu.Build())', cs)
        self.assertIn('Wrap("⑦ AllPlay", PageAllPlay.Build())', cs)
        self.assertIn("TRS_PAGE=1..7", cs)
        rd = _read("README.md")
        self.assertIn("## 七个页面", rd)


if __name__ == "__main__":
    unittest.main()
