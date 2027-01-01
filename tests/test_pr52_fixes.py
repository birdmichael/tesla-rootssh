#!/usr/bin/env python3
"""PR #52 回归：macOS「LVM 盘检查」要走管理员提权；「进入 Root SSH」私钥路径要加引号。"""
import os
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SWIFT = os.path.join(ROOT, "mac", "app", "RootSSH", "main.swift")


def _src():
    with open(SWIFT, encoding="utf-8") as f:
        return f.read()


class TestPr52MacOsFixes(unittest.TestCase):
    def test_inspect_lvm_uses_admin_privileges(self):
        sw = _src()
        s = sw.index("func inspectLVM()")
        block = sw[s:sw.index("// MARK: Root SSH", s)]
        self.assertIn("with administrator privileges", block)
        self.assertIn("PYTHONPATH=", block)
        self.assertIn("--inspect", block)
        self.assertIn('o.contains("-128")', block)   # 用户取消

    def test_open_root_ssh_quotes_key_path(self):
        sw = _src()
        s = sw.index("func openRootSSH()")
        block = sw[s:sw.index("// MARK: 日志", s)]
        self.assertIn('ssh -i \\(Backend.q(Paths.sshKey)) -p 2200', block)
        self.assertNotIn('ssh -i \\(Paths.sshKey) ', block)


if __name__ == "__main__":
    unittest.main()
