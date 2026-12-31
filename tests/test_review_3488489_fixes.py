#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""审查 3488489 的 4 项 P1 + 2 项 P2 回归测试。

P1-1 usb_mode_switch 设备身份校验（拒绝内置盘/分区/非唯一介质，拒绝未复核的格式化）
P1-2 dashcam 格式化后挂载失败 / 挂错盘不再报成功
P1-3 EAP 旧 original.properties（10 键）缺新键原值：keepalive 跳过该键、revert 报未恢复项
P1-4 revert_live 关闭失败时不算已回滚（不写状态、CLI 返回 ok=false）
P2-1 live keepalive kill 前核对 PID 身份（cmdline 含 live-keepalive）
P2-2 README / 双端 UI 的库补丁组数量与实际一致（10 组）
"""
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MAC = os.path.join(ROOT, "mac")
WIN = os.path.join(ROOT, "win")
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


class UsbModeSwitchSafetyTests(unittest.TestCase):
    def test_rejects_internal_and_partition_and_non_unique(self):
        for bad, why in (
            (dict(DISK, internal=True), "内置"),
            (dict(DISK, whole_disk=False), "分区"),
            (dict(DISK, writable_media=False), "只读"),
        ):
            with mock.patch.object(usbdisk, "disk_info", return_value=bad), \
                    mock.patch.object(ums, "run") as mrun:
                rc, out = _cap(lambda: ums.dashcam("/dev/disk9", True))
            self.assertEqual(rc, 1, out)
            self.assertIn(why, out)
            self.assertFalse(mrun.called, "拒绝的盘不应调用 diskutil")
        with mock.patch.object(usbdisk, "disk_info", return_value=DISK), \
                mock.patch.object(usbdisk, "_confirm_unique_identity",
                                  return_value=(False, "duplicate uuid")), \
                mock.patch.object(ums, "run") as mrun:
            rc, out = _cap(lambda: ums.dashcam("/dev/disk9", True))
        self.assertEqual(rc, 1)
        self.assertIn("duplicate uuid", out)
        self.assertFalse(mrun.called)

    def test_identity_changed_before_erase_is_rejected(self):
        # 校验时是 disk9/DISK，格式化前复核发现 UUID 变了（编号被复用）→ 拒绝
        later = dict(DISK, uuid="99999999-2222-3333-4444-555555555555")
        with mock.patch.object(usbdisk, "disk_info", side_effect=[DISK, later]), \
                mock.patch.object(usbdisk, "_confirm_unique_identity",
                                  return_value=(True, "")), \
                mock.patch.object(ums, "run") as mrun:
            rc, out = _cap(lambda: ums.dashcam("/dev/disk9", True))
        self.assertEqual(rc, 1)
        self.assertIn("不一致", out)
        self.assertFalse(any("eraseDisk" in str(c) for c in mrun.call_args_list))

    def test_mount_failure_is_not_success(self):
        def fake_run(cmd, timeout=60):
            if "eraseDisk" in cmd:
                return 0, "erased"
            if "mount" in cmd:
                return 1, "mount failed"
            return 0, ""
        with mock.patch.object(usbdisk, "disk_info", return_value=DISK), \
                mock.patch.object(usbdisk, "_confirm_unique_identity",
                                  return_value=(True, "")), \
                mock.patch.object(ums, "run", side_effect=fake_run), \
                mock.patch.object(ums, "_volume_info", return_value={}):
            rc, out = _cap(lambda: ums.dashcam("/dev/disk9", True))
        self.assertEqual(rc, 1, out)
        self.assertIn("挂载失败", out)

    def test_wrong_disk_mountpoint_is_not_used(self):
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.object(usbdisk, "disk_info", return_value=DISK), \
                    mock.patch.object(usbdisk, "_confirm_unique_identity",
                                      return_value=(True, "")), \
                    mock.patch.object(ums, "run",
                                      side_effect=lambda c, timeout=60: (0, "ok")), \
                    mock.patch.object(ums, "_volume_info",
                                      return_value={"mountpoint": td,
                                                    "device": "/dev/disk7s1",
                                                    "parent_device": "disk7"}):
                rc, out = _cap(lambda: ums.dashcam("/dev/disk9", True))
            self.assertEqual(rc, 1, out)
            self.assertIn("另一块磁盘", out)
            self.assertFalse(os.path.exists(os.path.join(td, "TeslaCam")))

    def test_success_creates_teslacam_on_mounted_target(self):
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.object(usbdisk, "disk_info", return_value=DISK), \
                    mock.patch.object(usbdisk, "_confirm_unique_identity",
                                      return_value=(True, "")), \
                    mock.patch.object(ums, "run",
                                      side_effect=lambda c, timeout=60: (0, "ok")), \
                    mock.patch.object(ums, "_volume_info",
                                      return_value={"mountpoint": td,
                                                    "device": "/dev/disk9s1",
                                                    "parent_device": "disk9"}):
                rc, out = _cap(lambda: ums.dashcam("/dev/disk9", True))
            self.assertEqual(rc, 0, out)
            self.assertTrue(os.path.isdir(os.path.join(td, "TeslaCam")))
            data = json.loads(out)
            self.assertTrue(data["ok"])
            self.assertEqual(data["teslacam"], os.path.join(td, "TeslaCam"))

    def test_root_mode_also_validates(self):
        with mock.patch.object(usbdisk, "disk_info", return_value=dict(DISK, internal=True)), \
                mock.patch.object(ums, "run") as mrun:
            rc, out = _cap(lambda: ums.root("/dev/disk9", "", 2222, True))
        self.assertEqual(rc, 1)
        self.assertIn("内置", out)
        self.assertFalse(mrun.called)


class EapOldBackupCompatTests(unittest.TestCase):
    def _render(self, td):
        ka = eap_mod._keepalive_rendered()
        os.makedirs(td, exist_ok=True)
        ldvs = os.path.join(td, "ldvs")
        sdv = os.path.join(td, "sdv")
        with open(ldvs, "w", encoding="utf-8") as f:
            f.write('#!/bin/sh\ncat "%s/ldvs.data"\n' % td)
        with open(sdv, "w", encoding="utf-8") as f:
            f.write('#!/bin/sh\necho "$1=$2" >> "%s/sdv.calls"\n' % td)
        os.chmod(ldvs, 0o755)
        os.chmod(sdv, 0o755)
        src = (ka.replace(eap_mod.EAP_DIR, td)
                 .replace(eap_mod.EAP_PID, os.path.join(td, "ka.pid"))
                 .replace(eap_mod.LDVS, ldvs)
                 .replace(eap_mod.SDV, sdv)
                 .replace("/tmp/eap.snap.", os.path.join(td, "eap.snap."))
                 .replace("/tmp/eap.orig.", os.path.join(td, "eap.orig.")))
        script = os.path.join(td, "eap-keepalive.sh")
        with open(script, "w", encoding="utf-8") as f:
            f.write(src)
        os.chmod(script, 0o755)
        return script

    def test_old_backup_missing_key_is_skipped_not_written(self):
        """旧 10 键备份里没有 VAPI_autopilotBase：keepalive 不得写它（没有原值可还原）。"""
        import subprocess
        with tempfile.TemporaryDirectory() as td:
            script = self._render(td)
            with open(os.path.join(td, "ldvs.data"), "w", encoding="utf-8") as f:
                f.write("\n".join([
                    "VAPI_autopilot,Enhanced",
                    "FEATURE_dasDriveOnNavEnabled,false",
                    "FEATURE_teslaAutoparkDisabled,true",
                    "VAPI_autopilotBase,Basic",
                ]) + "\n")
            # 旧版备份：只有 10 个键，缺 VAPI_autopilotBase
            with open(os.path.join(td, "original.properties"), "w", encoding="utf-8") as f:
                f.write("\n".join([
                    "VAPI_autopilot=Enhanced",
                    "FEATURE_dasLaneSupportSystemEnabled=true",
                    "FEATURE_dasDriveOnNavEnabled=true",
                    "FEATURE_dasDriveOnNavMapsOkay=true",
                    "FEATURE_enableTeslaLanePositionAlgo=true",
                    "FEATURE_useWayLaneProb=true",
                    "FEATURE_actuallySmartSummonEnabled=true",
                    "FEATURE_teslaAutoparkDisabled=false",
                ]) + "\n")
            p = subprocess.run(["/bin/sh", script, "--once"], capture_output=True,
                               text=True)
            self.assertEqual(p.returncode, 0, p.stderr)
            with open(os.path.join(td, "sdv.calls"), encoding="utf-8") as f:
                calls = f.read()
            self.assertNotIn("VAPI_autopilotBase", calls)
            self.assertIn("FEATURE_dasDriveOnNavEnabled=true", calls)
            with open(os.path.join(td, "eap.log"), encoding="utf-8") as f:
                self.assertIn("skip VAPI_autopilotBase", f.read())

    def test_revert_reports_missing_keys_explicitly(self):
        def fake_ssh(cmd, timeout=90):
            if "echo stopped" in cmd:
                return True, "stopped\n", ""
            if "echo restored" in cmd:
                return True, "RESTORED VAPI_autopilot\nMISSING VAPI_autopilotBase\nrestored\n", ""
            if "echo done" in cmd:
                return True, "done\n", ""
            return True, "ok\n", ""
        with mock.patch.object(eap_mod, "tunnel_up", return_value=True), \
                mock.patch.object(eap_mod, "ssh_ok", side_effect=fake_ssh), \
                mock.patch.object(eap_mod, "_remove_autostart_hook",
                                  return_value=(True, "removed")), \
                mock.patch("trs_state.set_flag"):
            r = eap_mod.revert()
        self.assertIn("VAPI_autopilotBase", r["msg"])
        step = [s for s in r["steps"] if "还原 original" in s["step"]][0]
        self.assertIn("未恢复项", step["detail"])
        self.assertIn("VAPI_autopilotBase", step["detail"])

    def test_revert_without_missing_keys_keeps_original_msg(self):
        def fake_ssh(cmd, timeout=90):
            if "echo stopped" in cmd:
                return True, "stopped\n", ""
            if "echo restored" in cmd:
                return True, "RESTORED VAPI_autopilot\nRESTORED FEATURE_dasLaneSupportSystemEnabled\nrestored\n", ""
            if "echo done" in cmd:
                return True, "done\n", ""
            return True, "ok\n", ""
        with mock.patch.object(eap_mod, "tunnel_up", return_value=True), \
                mock.patch.object(eap_mod, "ssh_ok", side_effect=fake_ssh), \
                mock.patch.object(eap_mod, "_remove_autostart_hook",
                                  return_value=(True, "removed")), \
                mock.patch("trs_state.set_flag"):
            r = eap_mod.revert()
        self.assertEqual(r["msg"], "EAP keepalive 已停用并还原原值")


class RevertLiveFailureTests(unittest.TestCase):
    def test_close_failure_does_not_mark_state_or_pass(self):
        def fake(cmd, timeout=90):
            if "GUI_mobileCameraAccessEnabled false" in cmd:
                return True, "cam=true\n", ""
            return True, "done\n", ""
        with mock.patch.object(mcu_mod, "ssh_ok", side_effect=fake), \
                mock.patch.object(mcu_mod, "_is_mounted", return_value=False), \
                mock.patch.object(mcu_mod, "note_state") as ns:
            steps = mcu_mod.revert_live()
        close = [s for s in steps if "GUI_mobileCameraAccessEnabled" in s["step"]][0]
        self.assertFalse(close["ok"])
        ns.assert_not_called()

    def test_close_true_readback_marks_state(self):
        def fake(cmd, timeout=90):
            if "GUI_mobileCameraAccessEnabled false" in cmd:
                return True, "cam=false\n", ""
            return True, "done\n", ""
        with mock.patch.object(mcu_mod, "ssh_ok", side_effect=fake), \
                mock.patch.object(mcu_mod, "_is_mounted", return_value=False), \
                mock.patch.object(mcu_mod, "note_state") as ns:
            steps = mcu_mod.revert_live()
        close = [s for s in steps if "GUI_mobileCameraAccessEnabled" in s["step"]][0]
        self.assertTrue(close["ok"])
        ns.assert_called_once_with("live", False)

    def test_cli_live_revert_returns_false_on_failure(self):
        import io as _io
        from contextlib import redirect_stdout
        fake_argv = ["mcu_mod.py", "--live-revert"]
        buf = _io.StringIO()
        with mock.patch.object(sys, "argv", fake_argv), \
                mock.patch.object(mcu_mod, "ssh_ok",
                                  return_value=(True, "cam=true\n", "")), \
                mock.patch.object(mcu_mod, "_is_mounted", return_value=False), \
                mock.patch.object(mcu_mod, "note_state"):
            with redirect_stdout(buf):
                mcu_mod.main()
        j = json.loads(buf.getvalue().strip())
        self.assertFalse(j["ok"])
        self.assertIn("未完成", j["msg"])


class LiveKeepalivePidIdentityTests(unittest.TestCase):
    def test_setup_and_revert_check_pid_cmdline(self):
        setup = mcu_mod._live_keepalive_setup_cmd()
        self.assertIn("/proc/$old/cmdline", setup)
        self.assertIn("live-keepalive", setup)
        # revert 命令包含同样身份核对
        cmds = []

        def fake(cmd, timeout=90):
            cmds.append(cmd)
            return True, "cam=false\n", ""
        with mock.patch.object(mcu_mod, "ssh_ok", side_effect=fake), \
                mock.patch.object(mcu_mod, "_is_mounted", return_value=False), \
                mock.patch.object(mcu_mod, "note_state"):
            mcu_mod.revert_live()
        close = [c for c in cmds if "GUI_mobileCameraAccessEnabled false" in c][0]
        self.assertIn("/proc/$p/cmdline", close)
        self.assertIn("live-keepalive", close)
        self.assertIn("kill -0", close)


class GroupCountCopyTests(unittest.TestCase):
    def test_readme_and_ui_match_actual_group_count(self):
        import car_patch
        lib_groups = [g for g in car_patch.ALL_IDS
                      if car_patch.KINDS[g] == "lib"]
        self.assertEqual(len(lib_groups), 10)
        with open(os.path.join(ROOT, "README.md"), encoding="utf-8") as f:
            rd = f.read()
        self.assertIn("10 个库补丁组", rd)
        self.assertNotIn("7 个库补丁组", rd)
        for rel in (os.path.join("mac", "app", "RootSSH", "main.swift"),
                    os.path.join("win", "PageMcu.cs")):
            with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
                src = f.read()
            self.assertIn("十组共用", src, rel)
            self.assertNotIn("六组共用", src, rel)


if __name__ == "__main__":
    unittest.main()
