#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""审查 e929aa5 的 5 项遗漏回归测试。

1. EAP orig_has_key：备份不存在/为空/键缺失/值为空 → 都拒绝写 sdv
2. EAP revert：完全没有原始备份时，还原步骤 ok=False 且不清启用记录
3. revert_live：异常回读（not_false）不算关闭；note_state 失败要报告
4. usb_mode_switch._volume_on_disk：父盘/设备节点矛盾时不算目标盘（AND 一致）
5. usb_mode_switch：整盘挂载用 diskutil mountDisk（mount 只针对单个卷）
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
import mcu_mod  # noqa: E402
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


class EapOrigHasKeyFuncTests(unittest.TestCase):
    """直接 extract orig_has_key 函数用 /bin/sh 验证 5 种备份状态。"""

    def _extract(self):
        src = eap_mod._keepalive_rendered()
        m = None
        import re
        m = re.search(r"orig_has_key\(\) \{.*?\n\}\n", src, re.S)
        self.assertIsNotNone(m)
        return m.group(0)

    def test_all_states(self):
        fn = self._extract()
        cases = [
            (None, "NO"),                 # 文件不存在
            ("", "NO"),                   # 空文件
            ("VAPI_autopilot=Enhanced\n", "NO"),   # 缺键
            ("FEATURE_dasDriveOnNavEnabled=\n", "NO"),  # 空值
            ("FEATURE_dasDriveOnNavEnabled=true\n", "YES"),
        ]
        for content, expect in cases:
            with tempfile.TemporaryDirectory() as td:
                orig = os.path.join(td, "original.properties")
                if content is not None:
                    with open(orig, "w", encoding="utf-8") as f:
                        f.write(content)
                script = "ORIG=%r\n%s" % (orig, fn) + \
                    "orig_has_key FEATURE_dasDriveOnNavEnabled && echo YES || echo NO\n"
                p = subprocess.run(["/bin/sh", "-c", script],
                                   capture_output=True, text=True)
                self.assertEqual(p.stdout.strip(), expect,
                                 (content, p.stdout, p.stderr))


class EapRevertNoBackupTests(unittest.TestCase):
    def _fake_revert(self, orig_present, orig_content=""):
        def fake_ssh(cmd, timeout=90):
            if "echo stopped" in cmd:
                return True, "stopped\n", ""
            if "orig" in cmd or "echo restored" in cmd:
                if not orig_present:
                    return True, "no_orig\n", ""
                if orig_content == "":
                    return True, "no_orig\n", ""
                return True, "RESTORED VAPI_autopilot\nRESTORED FEATURE_dasLaneSupportSystemEnabled\nRESTORED FEATURE_dasDriveOnNavEnabled\nRESTORED FEATURE_dasDriveOnNavMapsOkay\nRESTORED FEATURE_enableTeslaLanePositionAlgo\nRESTORED FEATURE_useWayLaneProb\nRESTORED FEATURE_actuallySmartSummonEnabled\nRESTORED FEATURE_teslaAutoparkDisabled\nRESTORED VAPI_autopilotBase\nrestored\n", ""
            return True, "ok\n", ""
        return fake_ssh

    def test_no_backup_marks_failure_and_keeps_record(self):
        def fake_ssh(cmd, timeout=90):
            if "echo stopped" in cmd:
                return True, "stopped\n", ""
            if "original.properties" in cmd:
                return True, "no_orig\n", ""
            return True, "ok\n", ""
        with mock.patch.object(eap_mod, "tunnel_up", return_value=True), \
                mock.patch.object(eap_mod, "ssh_ok", side_effect=fake_ssh), \
                mock.patch.object(eap_mod, "_remove_autostart_hook",
                                  return_value=(True, "removed")), \
                mock.patch("trs_state.set_flag") as sflag:
            r = eap_mod.revert()
        self.assertFalse(r["ok"])
        step = [s for s in r["steps"] if "还原 original.properties" in s["step"]][0]
        self.assertFalse(step["ok"])
        self.assertIn("没有原始备份", step["detail"])
        # 没有备份时不能清掉启用记录（后续追溯还要靠它）
        sflag.assert_not_called()

    def test_valid_backup_still_ok_and_clears_record(self):
        def fake_ssh(cmd, timeout=90):
            if "echo stopped" in cmd:
                return True, "stopped\n", ""
            if "original.properties" in cmd:
                return True, "RESTORED VAPI_autopilot\nRESTORED FEATURE_dasLaneSupportSystemEnabled\nRESTORED FEATURE_dasDriveOnNavEnabled\nRESTORED FEATURE_dasDriveOnNavMapsOkay\nRESTORED FEATURE_enableTeslaLanePositionAlgo\nRESTORED FEATURE_useWayLaneProb\nRESTORED FEATURE_actuallySmartSummonEnabled\nRESTORED FEATURE_teslaAutoparkDisabled\nRESTORED VAPI_autopilotBase\nrestored\n", ""
            return True, "ok\n", ""
        with mock.patch.object(eap_mod, "tunnel_up", return_value=True), \
                mock.patch.object(eap_mod, "ssh_ok", side_effect=fake_ssh), \
                mock.patch.object(eap_mod, "_remove_autostart_hook",
                                  return_value=(True, "removed")), \
                mock.patch("trs_state.set_flag") as sflag:
            r = eap_mod.revert()
        self.assertTrue(r["ok"], r)
        step = [s for s in r["steps"] if "还原 original.properties" in s["step"]][0]
        self.assertTrue(step["ok"])
        sflag.assert_called_once_with("eap", False)


class RevertLiveStrictTests(unittest.TestCase):
    def _fake(self, cam_out, note_ok=True):
        def fake(cmd, timeout=90):
            if "GUI_mobileCameraAccessEnabled false" in cmd:
                return True, "cam=%s\n" % cam_out, ""
            return True, "done\n", ""
        return fake

    def test_not_false_is_not_closed(self):
        with mock.patch.object(mcu_mod, "ssh_ok",
                               side_effect=self._fake("not_false")), \
                mock.patch.object(mcu_mod, "_is_mounted", return_value=False), \
                mock.patch.object(mcu_mod, "note_state", return_value=True) as ns:
            steps = mcu_mod.revert_live()
        close = [s for s in steps if "GUI_mobileCameraAccessEnabled" in s["step"]][0]
        self.assertFalse(close["ok"])
        ns.assert_not_called()

    def test_note_state_failure_is_reported(self):
        with mock.patch.object(mcu_mod, "ssh_ok",
                               side_effect=self._fake("false")), \
                mock.patch.object(mcu_mod, "_is_mounted", return_value=False), \
                mock.patch.object(mcu_mod, "note_state", return_value=False):
            steps = mcu_mod.revert_live()
        close = [s for s in steps if "GUI_mobileCameraAccessEnabled" in s["step"]][0]
        self.assertTrue(close["ok"])
        rec = [s for s in steps if "恢复记录" in s["step"]]
        self.assertTrue(rec, steps)
        self.assertFalse(rec[0]["ok"])

    def test_note_state_success_no_extra_step(self):
        with mock.patch.object(mcu_mod, "ssh_ok",
                               side_effect=self._fake("false")), \
                mock.patch.object(mcu_mod, "_is_mounted", return_value=False), \
                mock.patch.object(mcu_mod, "note_state", return_value=True) as ns:
            steps = mcu_mod.revert_live()
        ns.assert_called_once_with("live", False)
        self.assertFalse(any("恢复记录" in s["step"] for s in steps))


class VolumeOnDiskStrictTests(unittest.TestCase):
    def test_contradictory_identity_is_rejected(self):
        cases = [
            ("disk9", "disk9s1", True),
            ("disk7", "disk7s1", False),
            ("disk7", "disk9s1", False),   # 父盘不对
            ("disk9", "disk7s1", False),   # 设备节点不对
            ("", "disk9s1", False),        # 缺父盘字段 → 不算目标盘
            ("disk9", "", False),          # 缺设备节点字段 → 不算目标盘
            ("", "", False),
        ]
        for pd, dn, exp in cases:
            got = ums._volume_on_disk({"parent_device": pd, "device": dn},
                                      "/dev/disk9")
            self.assertEqual(got, exp, (pd, dn))

    def test_dashcam_rejects_contradictory_volume(self):
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.object(usbdisk, "disk_info", return_value=DISK), \
                    mock.patch.object(usbdisk, "_confirm_unique_identity",
                                      return_value=(True, "")), \
                    mock.patch.object(ums, "run",
                                      side_effect=lambda c, timeout=60: (0, "ok")), \
                    mock.patch.object(ums, "_volume_info",
                                      return_value={"mountpoint": td,
                                                    "device": "/dev/disk9s1",
                                                    "parent_device": "disk7"}):
                rc, out = _cap(lambda: ums.dashcam("/dev/disk9", True))
            self.assertEqual(rc, 1, out)
            self.assertFalse(os.path.isdir(os.path.join(td, "TeslaCam")))


class MountDiskCommandTests(unittest.TestCase):
    def test_uses_mountdisk_for_whole_disk(self):
        calls = []

        def fake_run(cmd, timeout=60):
            calls.append(cmd)
            if "eraseDisk" in cmd:
                return 0, "erased"
            if "mountDisk" in cmd:
                return 0, "mounted"
            return 0, "ok"

        with tempfile.TemporaryDirectory() as td:
            with mock.patch.object(usbdisk, "disk_info", return_value=DISK), \
                    mock.patch.object(usbdisk, "_confirm_unique_identity",
                                      return_value=(True, "")), \
                    mock.patch.object(ums, "run", side_effect=fake_run), \
                    mock.patch.object(ums, "_volume_info",
                                      return_value={"mountpoint": td,
                                                    "device": "/dev/disk9s1",
                                                    "parent_device": "disk9"}):
                rc, out = _cap(lambda: ums.dashcam("/dev/disk9", True))
            self.assertEqual(rc, 0, out)
        self.assertTrue(any("mountDisk" in c for c in calls), calls)
        # 不应再用 diskutil mount <整盘>
        self.assertFalse(any(c[:2] == ["diskutil", "mount"] and "/dev/disk9" in c
                             for c in calls), calls)


if __name__ == "__main__":
    unittest.main()
