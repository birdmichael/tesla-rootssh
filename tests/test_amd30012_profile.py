#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""AMD 2026.26.300.12 适配（上游 PR #36 选择性移植）回归测试。

移植内容：
- 按原厂三库尺寸识别 amd30012（CG 87850936 / CV 14616344 / CU 5438072）；
- 3 个 only_builds=['amd30012'] 组（drivemodes30012 / theater30012 / summon30012），
  仅在 amd30012 下生效，其它构建下全部安全跳过；
- EAP keepalive 开关新增 VAPI_autopilotBase=Enhanced；
- 实时画面 CAM_DV keepalive 脚本 + 读取改走 ldvs + 回滚时清理；
- SR 新增 amd30012 profile（lib 哈希 101d…，zip 沿用 c87b…），保留 200.11 orig；
- usb_mode_switch.py（U 盘 root / dashcam 模式切换）随包分发。
"""
import os
import sys
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MAC = os.path.join(ROOT, "mac")
if MAC not in sys.path:
    sys.path.insert(0, MAC)

import car_patch  # noqa: E402
import eap_mod  # noqa: E402
import mcu_mod  # noqa: E402
import sr_enhance as SR  # noqa: E402
import tesla_groups  # noqa: E402

AMD_SIZES = {"CG": "87850936", "CV": "14616344", "CU": "5438072"}
AMD_GROUPS = ("drivemodes30012", "theater30012", "summon30012")


class Amd30012ProfileTests(unittest.TestCase):
    def test_profile_constant_and_build_sizes(self):
        self.assertEqual(car_patch.PROFILE_AMD_30012, "amd30012")
        self.assertEqual(car_patch.BUILD_SIZES["amd30012"],
                         {"CG": 87850936, "CV": 14616344, "CU": 5438072})

    def test_detect_profile_amd30012_and_distinct_from_others(self):
        self.assertEqual(car_patch.detect_profile(AMD_SIZES), "amd30012")
        # 其它构建不被误认成 amd30012（反之亦然）
        self.assertEqual(car_patch.detect_profile(
            {"CG": "79864856", "CV": "13733768", "CU": "5391480"}), "fsd-cn")
        self.assertEqual(car_patch.detect_profile(
            {"CG": "79866456", "CV": "13735912", "CU": "5391480"}), "intel30012")
        self.assertEqual(car_patch.detect_profile({"CG": "100"}), "default")
        self.assertEqual(car_patch.detect_profile({}), "default")

    def test_amd_groups_present_and_gated(self):
        ids = [g["id"] for g in tesla_groups.GROUPS]
        for gid in AMD_GROUPS:
            self.assertIn(gid, ids)
        # 3 个新组在 amd30012 下条数完整、其它构建下 0 条
        exp = {"drivemodes30012": 26, "theater30012": 4, "summon30012": 2}
        for gid, n in exp.items():
            self.assertEqual(len(car_patch._eff_patches(gid, "amd30012")), n, gid)
            for prof in ("default", "fsd-cn", "intel30012"):
                self.assertEqual(car_patch._eff_patches(gid, prof), [], (gid, prof))
            # only_builds 全部带 amd30012
            for p in tesla_groups.BY_ID[gid]["patches"]:
                self.assertEqual(p.get("only_builds"), ["amd30012"], (gid, p["sub"]))

    def test_amd30012_offsets(self):
        dm = {(p["var"], p["off"]) for p in car_patch._eff_patches("drivemodes30012", "amd30012")}
        self.assertIn(("CG", 63938864), dm)   # hasTractionControlSlider
        self.assertIn(("CV", 7648816), dm)
        self.assertEqual(len(dm), 26)
        th = {(p["var"], p["off"]) for p in car_patch._eff_patches("theater30012", "amd30012")}
        self.assertIn(("CG", 47334192), th)
        self.assertEqual(len(th), 4)
        sm = [(p["var"], p["off"]) for p in car_patch._eff_patches("summon30012", "amd30012")]
        self.assertEqual(sm, [("CG", 47448929), ("CG", 47448961)])
        # 除 summon30012（两处 float 写站点，无导出符号）外都带 sym（换构建可重定位）
        for gid in ("drivemodes30012", "theater30012"):
            for p in car_patch._eff_patches(gid, "amd30012"):
                self.assertTrue(p.get("sym", "").startswith("_ZN"), (gid, p["sub"]))
        for gid in AMD_GROUPS:
            for p in car_patch._eff_patches(gid, "amd30012"):
                self.assertEqual(len(p["old"]) % 2, 0)
                self.assertEqual(len(p["new"]) % 2, 0)

    def test_runtime_detection_selects_amd30012_groups(self):
        out = "".join("%s %s\n" % (k, v) for k, v in AMD_SIZES.items())
        with mock.patch.object(car_patch, "ssh_ok", return_value=(True, out, "")):
            prof = car_patch._refresh_profile(["CG", "CV", "CU"])
        self.assertEqual(prof, "amd30012")
        self.assertEqual(len(car_patch._eff_patches("drivemodes30012")), 26)
        car_patch._PROFILE = "default"

    def test_apply_lib_refreshes_profile_before_choosing_group(self):
        calls = []
        def fake_refresh(vs):
            calls.append(list(vs))
            car_patch._PROFILE = "amd30012"
            return "amd30012"
        with mock.patch.object(car_patch, "_refresh_profile", side_effect=fake_refresh), \
                mock.patch.object(car_patch.mcu_mod, "xpin_off",
                                  return_value=(False, "no-ssh", [])), \
                mock.patch.object(car_patch, "_eff_patches",
                                  wraps=car_patch._eff_patches) as eff_m:
            car_patch.apply_lib("drivemodes30012")
        self.assertTrue(calls)
        self.assertIn("CG", calls[0])
        self.assertIn("CV", calls[0])
        args = [c.args for c in eff_m.call_args_list if c.args]
        self.assertTrue(any(a and a[0] == "drivemodes30012" for a in args), args)
        car_patch._PROFILE = "default"


class Amd30012EapTests(unittest.TestCase):
    def test_vapi_autopilot_base_in_features(self):
        # 上游 6b1914d：VAPI_autopilotBase 只在 AMD 300.12 路径写（200.11 写 Enhanced 会被
        # 网关抹回并触发重启循环，且回读校验会恒失败把整个 EAP 回滚掉）。
        self.assertNotIn("VAPI_autopilotBase", dict(eap_mod.EAP_FEATURES))
        amd = dict(eap_mod.EAP_FEATURES_AMD30012)
        self.assertEqual(amd.get("VAPI_autopilotBase"), "Enhanced")
        self.assertIn("VAPI_autopilotBase=Enhanced", eap_mod._features_str(True))
        self.assertNotIn("VAPI_autopilotBase", eap_mod._features_str(False))
        self.assertIn("VAPI_autopilotBase", eap_mod._all_eap_keys())


class Amd30012LiveTests(unittest.TestCase):
    def test_keepalive_constants_and_helper(self):
        self.assertEqual(mcu_mod.LIVE_KA, "/home/tesla/live-keepalive.sh")
        self.assertEqual(mcu_mod.LIVE_PID, "/home/tesla/.live-keepalive.pid")
        cmd = mcu_mod._live_keepalive_setup_cmd()
        self.assertIn(mcu_mod.LIVE_KA, cmd)
        self.assertIn(mcu_mod.CAM_DV, cmd)
        self.assertIn("live_keepalive_ready", cmd)
        self.assertIn("sleep 5", cmd)

    def _fake_live_ssh(self, cmds):
        def fake(cmd, timeout=90):
            cmds.append(cmd)
            if "grep -c 'is-factory-gated'" in cmd or ("is-factory-gated" in cmd and "grep -c" in cmd):
                return True, "0\n1\n", ""
            if "orig=$([ -f %s ]" % mcu_mod.HL_ORIG in cmd or "orig=$(" in cmd:
                return True, "orig=yes awk=0 left=0\n", ""
            if "mount --bind" in cmd or "mount_copy" in cmd or "remount" in cmd:
                return True, "mounted\n", ""
            if "echo \"cam=$ok\"" in cmd or "echo cam=$ok" in cmd:
                return True, "cam=1\nlive_keepalive_ready\n", ""
            if "live_keepalive_ready" in cmd:
                return True, "live_keepalive_ready\n", ""
            return True, "ok\n", ""
        return fake

    def test_apply_live_deferred_deploys_keepalive(self):
        cmds = []
        with mock.patch.object(mcu_mod, "ssh_ok", side_effect=self._fake_live_ssh(cmds)), \
                mock.patch.object(mcu_mod, "_is_mounted", return_value=False), \
                mock.patch.object(mcu_mod, "_sync_persist_copy"):
            steps, deferred = mcu_mod.apply_live(do_restart=False, defer_restart=True)
        self.assertTrue(deferred)
        self.assertTrue(any(mcu_mod.LIVE_KA in c for c in cmds))
        self.assertTrue(any("常驻保持脚本" in st["step"] for st in steps))

    def test_apply_live_reads_ldvs_instead_of_lv(self):
        cmds = []
        with mock.patch.object(mcu_mod, "ssh_ok", side_effect=self._fake_live_ssh(cmds)), \
                mock.patch.object(mcu_mod, "_is_mounted", return_value=False), \
                mock.patch.object(mcu_mod, "_sync_persist_copy"), \
                mock.patch.object(mcu_mod, "note_state"):
            steps, ok = mcu_mod.apply_live(do_restart=False, defer_restart=False)
        cam_cmds = [c for c in cmds if "cam=$ok" in c]
        self.assertTrue(cam_cmds, cmds)
        c = cam_cmds[0]
        self.assertIn("/usr/local/bin/ldvs", c)
        self.assertIn("GUI_mobileCameraAccessEnabled", c)
        self.assertIn("live_keepalive_ready", c)
        self.assertNotIn("/usr/local/bin/lv ", c)
        self.assertTrue(ok)

    def test_status_reads_camdv_via_ldvs(self):
        cmds = []
        def fake(cmd, timeout=40):
            cmds.append(cmd)
            return True, "__BEGIN__\ncamdv=true\n__END__\n", ""
        with mock.patch.object(mcu_mod, "ssh_ok", side_effect=fake), \
                mock.patch.object(mcu_mod, "tunnel_up", return_value=True), \
                mock.patch.object(mcu_mod, "gui_guard_active", return_value=False), \
                mock.patch.object(mcu_mod, "webcam_full_active", return_value=False), \
                mock.patch.object(mcu_mod, "_noflash_ready", return_value=False):
            r = mcu_mod.status()
        st = [c for c in cmds if "camdv=" in c]
        self.assertTrue(st)
        self.assertIn("/usr/local/bin/ldvs", st[0])
        self.assertIn("GUI_mobileCameraAccessEnabled", st[0])
        self.assertNotIn("/usr/local/bin/lv ", st[0])
        self.assertTrue(r["flags"]["live_cam_dv"])

    def test_revert_live_kills_keepalive_and_removes_pid(self):
        cmds = []
        def fake(cmd, timeout=90):
            cmds.append(cmd)
            return True, "done\n", ""
        with mock.patch.object(mcu_mod, "ssh_ok", side_effect=fake), \
                mock.patch.object(mcu_mod, "_is_mounted", return_value=False):
            mcu_mod.revert_live()
        kill = [c for c in cmds if "GUI_mobileCameraAccessEnabled false" in c]
        self.assertTrue(kill)
        self.assertIn(mcu_mod.LIVE_PID, kill[0])
        self.assertIn("kill", kill[0])
        self.assertIn("rm -f", kill[0])


class Amd30012SrTests(unittest.TestCase):
    """上游 9a6e79a：AMD 300.12 与 200.11 共用同一套偏移/代码页、同为 ORIG_ZIP，
    只有原版 lib 哈希不同 → 同一个 orig profile 认两个哈希（alt_libs），不再单列 amd30012 profile。"""

    def test_amd_profile_registered_with_shared_zip(self):
        self.assertEqual(SR.AMD30012_ORIG_LIB,
                         "101d587fafbb410ed6fbe924da815d72eff31f2a24378709fdb97d151fad4f0e")
        self.assertNotIn("amd30012", SR.PROFILES)          # 已并入 orig（alt_libs）
        self.assertIn(SR.AMD30012_ORIG_LIB, SR._lib_hash_of(SR.PROFILE_ORIG))
        self.assertEqual(SR.PROFILE_ORIG["orig_zip"], SR.ORIG_ZIP)
        # 200.11 orig 与 AMD 300.12 都识别为 orig
        self.assertIs(SR.detect_lib_profile(SR.ORIG_LIB), SR.PROFILE_ORIG)
        self.assertIs(SR.detect_lib_profile(SR.AMD30012_ORIG_LIB), SR.PROFILE_ORIG)
        info = SR.detect_build_info(SR.AMD30012_ORIG_LIB, SR.ORIG_ZIP, 2288504, 125466891)
        self.assertTrue(info["supported"])
        self.assertEqual(info["profile"]["id"], "orig")
        self.assertEqual(info["name"], "2026.26.200.11 / 2026.26.300.12（非 fsd-cn）")
        self.assertEqual((info["lib_state"], info["zip_state"]), ("orig", "orig"))
        # 200.11 orig 仍识别为 orig
        info = SR.detect_build_info(SR.ORIG_LIB, SR.ORIG_ZIP, 2288504, 125466891)
        self.assertTrue(info["supported"])
        self.assertEqual(info["profile"]["id"], "orig")
        # zip 属于 fsd-cn 而 lib 是 amd30012 → 仍判不同构建
        info = SR.detect_build_info(SR.AMD30012_ORIG_LIB, SR.FSD_CN_ORIG_ZIP,
                                    2288504, 125466891)
        self.assertFalse(info["supported"])
        self.assertIn("不同构建", info["reason"])

    def test_status_recognizes_amd30012_stock(self):
        st = {"SZ": "2288504", "SZ2": "125466891",
              "SH1": SR.AMD30012_ORIG_LIB, "SH2": SR.ORIG_ZIP,
              "MTA": "0", "MTB": "0", "SV": "run: apviz: (pid 1) 1s", "XP": "0"}
        with mock.patch.object(SR, "tunnel_up", return_value=True), \
                mock.patch.object(SR, "_stat_raw", return_value=(st, "")), \
                mock.patch.object(SR, "_junc_state", return_value=(0, "")):
            r = SR.status()
        self.assertTrue(r["build_supported"])
        self.assertEqual(r["build"], "2026.26.200.11 / 2026.26.300.12（非 fsd-cn）")
        self.assertTrue(r["flags"]["orig_lib_exposed"])
        self.assertTrue(r["flags"]["orig_zip_exposed"])


class Amd30012PackagingTests(unittest.TestCase):
    def test_usb_mode_switch_shipped(self):
        self.assertTrue(os.path.isfile(os.path.join(MAC, "usb_mode_switch.py")))
        self.assertTrue(os.path.isfile(os.path.join(ROOT, "win", "scripts",
                                                    "usb_mode_switch.py")))
        with open(os.path.join(MAC, "build.sh"), encoding="utf-8") as f:
            b = f.read()
        self.assertIn("usb_mode_switch.py", b)
        self.assertIn("capstone", b)
        self.assertIn("pyelftools", b)


if __name__ == "__main__":
    unittest.main()
