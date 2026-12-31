#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""审查 32280e7 的 2 P1 + 2 P2 回归测试。

P1-1 EAP revert 还原逐项校验：空值不写、写入失败报 FAILED、末行无换行也要处理、
     写入全失败/全空 → 还原步骤 ok=False（不再假成功）。
P1-2 EAP revert 清记录（trs_state.set_flag）失败要报告，不能静默成功。
P2-1 usb_mode_switch._volume_on_disk 严格：ParentWholeDisk 与 DeviceNode 两个
     字段都必须存在且都指向目标盘（缺失也算不是目标盘）。
P2-2 格式化后挂载超时（TimeoutExpired）要被捕获并返回结构化失败（formatted=True）。
"""
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MAC = os.path.join(ROOT, "mac")
if MAC not in sys.path:
    sys.path.insert(0, MAC)

import eap_mod  # noqa: E402
import usb_mode_switch as ums  # noqa: E402
import usbdisk  # noqa: E402

DISK = {"node": "/dev/disk9", "raw": "/dev/rdisk9", "model": "USB Stick",
        "total_bytes": 32 * 1024 ** 3, "bps": 512, "sectors": 1,
        "media_name": "USB Stick",
        "uuid": "11111111-2222-3333-4444-555555555555",
        "id_source": "uuid", "internal": False, "os_internal": False,
        "whole_disk": True, "content": "", "removable": True,
        "readonly_media": False, "writable_media": True}


def _cap(fn):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = fn()
    return rc, buf.getvalue()


def _restore_inner():
    """从 eap_mod.revert 生成的 ssh 命令里抽出还原脚本内层（then ... fi）。"""
    cmds = []

    def fake_ssh(cmd, timeout=90):
        cmds.append(cmd)
        if "echo stopped" in cmd:
            return True, "stopped\n", ""
        if "original.properties" in cmd:
            return True, "restored\n", ""
        if "echo done" in cmd:
            return True, "done\n", ""
        return True, "ok\n", ""

    with mock.patch.object(eap_mod, "tunnel_up", return_value=True), \
            mock.patch.object(eap_mod, "ssh_ok", side_effect=fake_ssh), \
            mock.patch.object(eap_mod, "_remove_autostart_hook",
                              return_value=(True, "removed")), \
            mock.patch("trs_state.set_flag", return_value=True):
        eap_mod.revert()
    cmd = [c for c in cmds if "original.properties" in c][0]
    return cmd.split("then ", 1)[1].rsplit(" else echo no_orig; fi", 1)[0]


class EapRestoreVerifyTests(unittest.TestCase):
    def _run(self, orig_content, sdv_script="", td=None):
        inner = _restore_inner()
        orig = os.path.join(td, "original.properties")
        sdv = os.path.join(td, "sdv")
        with open(sdv, "w", encoding="utf-8") as f:
            f.write('#!/bin/sh\necho "$1=$2" >> "%s/sdv.calls"\n%s' % (td, sdv_script))
        os.chmod(sdv, 0o755)
        with open(orig, "w", encoding="utf-8") as f:
            f.write(orig_content)
        sh = inner.replace(eap_mod.EAP_ORIG, orig).replace(eap_mod.SDV, sdv)
        p = subprocess.run(["/bin/sh", "-c", sh], capture_output=True, text=True)
        calls = ""
        cp = os.path.join(td, "sdv.calls")
        if os.path.exists(cp):
            with open(cp, encoding="utf-8") as f:
                calls = f.read()
        return p, calls

    def test_empty_value_not_written(self):
        with tempfile.TemporaryDirectory() as td:
            p, calls = self._run("VAPI_autopilot=\nFEATURE_dasDriveOnNavEnabled=\n",
                                 td=td)
            self.assertIn("EMPTY VAPI_autopilot", p.stdout)
            self.assertIn("EMPTY FEATURE_dasDriveOnNavEnabled", p.stdout)
            self.assertEqual(calls, "")

    def test_write_failure_reported_failed(self):
        with tempfile.TemporaryDirectory() as td:
            p, calls = self._run(
                "VAPI_autopilot=Enhanced\nFEATURE_dasDriveOnNavEnabled=true\n",
                sdv_script='[ "$1" = "FEATURE_dasDriveOnNavEnabled" ] && exit 1\nexit 0\n',
                td=td)
            self.assertIn("FAILED FEATURE_dasDriveOnNavEnabled", p.stdout)
            self.assertIn("RESTORED VAPI_autopilot", p.stdout)

    def test_last_line_without_newline_is_processed(self):
        with tempfile.TemporaryDirectory() as td:
            # 末行没有换行符
            p, calls = self._run(
                "VAPI_autopilot=Enhanced\nFEATURE_teslaAutoparkDisabled=false",
                td=td)
            self.assertIn("RESTORED FEATURE_teslaAutoparkDisabled", p.stdout)
            self.assertIn("FEATURE_teslaAutoparkDisabled=false", calls)


class EapRevertResultTests(unittest.TestCase):
    def _revert(self, restore_out, set_flag_ret=True, set_flag_exc=None):
        def fake_ssh(cmd, timeout=90):
            if "echo stopped" in cmd:
                return True, "stopped\n", ""
            if "original.properties" in cmd:
                return True, restore_out, ""
            if "echo done" in cmd:
                return True, "done\n", ""
            return True, "ok\n", ""

        if set_flag_exc is not None:
            flag_patch = mock.patch("trs_state.set_flag", side_effect=set_flag_exc)
        else:
            flag_patch = mock.patch("trs_state.set_flag", return_value=set_flag_ret)
        with mock.patch.object(eap_mod, "tunnel_up", return_value=True), \
                mock.patch.object(eap_mod, "ssh_ok", side_effect=fake_ssh), \
                mock.patch.object(eap_mod, "_remove_autostart_hook",
                                  return_value=(True, "removed")), \
                flag_patch:
            return eap_mod.revert()

    def test_all_writes_failed_marks_failure(self):
        r = self._revert("FAILED VAPI_autopilot\nrestored\n")
        self.assertFalse(r["ok"])
        step = [s for s in r["steps"] if "还原 original.properties" in s["step"]][0]
        self.assertFalse(step["ok"])

    def test_all_empty_marks_failure(self):
        r = self._revert("EMPTY VAPI_autopilot\nEMPTY FEATURE_dasDriveOnNavEnabled\nrestored\n")
        self.assertFalse(r["ok"])
        step = [s for s in r["steps"] if "还原 original.properties" in s["step"]][0]
        self.assertFalse(step["ok"])
        self.assertIn("EMPTY", step["detail"])

    def test_partial_failed_marks_failure(self):
        r = self._revert("RESTORED VAPI_autopilot\nFAILED FEATURE_dasDriveOnNavEnabled\nrestored\n")
        self.assertFalse(r["ok"])
        step = [s for s in r["steps"] if "还原 original.properties" in s["step"]][0]
        self.assertIn("写入失败：FEATURE_dasDriveOnNavEnabled", step["detail"])

    def test_record_save_failure_reported(self):
        out = "RESTORED VAPI_autopilot\nrestored\n"
        r = self._revert(out, set_flag_ret=False)
        self.assertFalse(r["ok"])
        rec = [s for s in r["steps"] if "更新恢复记录" in s["step"]]
        self.assertTrue(rec, r["steps"])
        self.assertFalse(rec[0]["ok"])
        self.assertIn("更新恢复记录", r["msg"])

    def test_record_save_exception_reported(self):
        out = "RESTORED VAPI_autopilot\nrestored\n"
        r = self._revert(out, set_flag_exc=RuntimeError("disk full"))
        self.assertFalse(r["ok"])
        rec = [s for s in r["steps"] if "更新恢复记录" in s["step"]]
        self.assertTrue(rec)

    def test_success_case(self):
        out = ("RESTORED VAPI_autopilot\nRESTORED FEATURE_dasDriveOnNavEnabled\n"
               "MISSING VAPI_autopilotBase\nrestored\n")
        r = self._revert(out)
        self.assertTrue(r["ok"], r)
        self.assertIn("部分项目无原始备份未恢复", r["msg"])


class VolumeOnDiskStrictBothTests(unittest.TestCase):
    def test_requires_both_fields(self):
        cases = [
            ("disk9", "disk9s1", True),
            ("disk7", "disk9s1", False),
            ("disk9", "disk7s1", False),
            ("", "disk9s1", False),
            ("disk9", "", False),
            ("", "", False),
        ]
        for pd, dn, exp in cases:
            got = ums._volume_on_disk({"parent_device": pd, "device": dn},
                                      "/dev/disk9")
            self.assertEqual(got, exp, (pd, dn))


class MountTimeoutTests(unittest.TestCase):
    def test_mountdisk_timeout_returns_structured_failure(self):
        def fake_run(cmd, timeout=60):
            if "eraseDisk" in cmd:
                return 0, "erased"
            if "mountDisk" in cmd:
                raise subprocess.TimeoutExpired(cmd, timeout)
            raise subprocess.TimeoutExpired(cmd, timeout)

        with mock.patch.object(usbdisk, "disk_info", return_value=DISK), \
                mock.patch.object(usbdisk, "_confirm_unique_identity",
                                  return_value=(True, "")), \
                mock.patch.object(ums, "run", side_effect=fake_run), \
                mock.patch.object(ums, "_volume_info", return_value={}):
            rc, out = _cap(lambda: ums.dashcam("/dev/disk9", True))
        self.assertEqual(rc, 1, out)
        data = json.loads(out)
        self.assertFalse(data["ok"])
        self.assertIn("挂载失败", data["msg"])
        self.assertTrue(data.get("formatted"))

    def test_volume_info_timeout_is_swallowed(self):
        def fake_run(cmd, timeout=60):
            if "eraseDisk" in cmd:
                return 0, "erased"
            raise subprocess.TimeoutExpired(cmd, timeout)

        with mock.patch.object(usbdisk, "disk_info", return_value=DISK), \
                mock.patch.object(usbdisk, "_confirm_unique_identity",
                                  return_value=(True, "")), \
                mock.patch.object(ums, "run", side_effect=fake_run):
            rc, out = _cap(lambda: ums.dashcam("/dev/disk9", True))
        self.assertEqual(rc, 1, out)
        data = json.loads(out)
        self.assertFalse(data["ok"])


if __name__ == "__main__":
    unittest.main()
