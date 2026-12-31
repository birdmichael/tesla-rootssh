#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Intel MCU2 2026.26.300.12 profile（origin PR #2 / c928e6a）回归测试。

- 按原厂三库尺寸识别 intel30012（CG 79866456 / CV 13735912 / CU 5391480），
  与 fsd-cn（200.11）区分；默认/未知构建仍是 default。
- 执行时（apply/status/revert）按设备实测尺寸刷新 profile，再按 per_build
  选择偏移：summon 组 3 处（CG 44353361 / 44353392、CU 4675737）。
- 其它构建仍用原偏移；识别失败不误用到 intel30012 的偏移上。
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
import tesla_groups  # noqa: E402

INTEL_SIZES = {"CG": "79866456", "CV": "13735912", "CU": "5391480"}
FSDCN_SIZES = {"CG": "79864856", "CV": "13733768", "CU": "5391480"}


class Intel30012ProfileTests(unittest.TestCase):
    def test_profile_constant_and_build_sizes(self):
        self.assertEqual(car_patch.PROFILE_INTEL_30012, "intel30012")
        self.assertEqual(car_patch.BUILD_SIZES["intel30012"],
                         {"CG": 79866456, "CV": 13735912, "CU": 5391480})
        self.assertEqual(car_patch.BUILD_SIZES["fsd-cn"],
                         {"CG": 79864856, "CV": 13733768, "CU": 5391480})

    def test_detect_profile_intel30012_and_distinct_from_fsd_cn(self):
        self.assertEqual(car_patch.detect_profile(INTEL_SIZES), "intel30012")
        self.assertEqual(car_patch.detect_profile(FSDCN_SIZES), "fsd-cn")
        self.assertEqual(car_patch.detect_profile({"CG": "100", "CV": "100"}), "default")
        self.assertEqual(car_patch.detect_profile({}), "default")
        # 混入一个不匹配的已知库 → 不能算命中 intel30012
        self.assertEqual(car_patch.detect_profile({"CG": "79866456", "CV": "1"}), "default")

    def test_summon_offsets_per_build(self):
        eff_i = car_patch._eff_patches("summon", "intel30012")
        eff_f = car_patch._eff_patches("summon", "fsd-cn")
        eff_d = car_patch._eff_patches("summon", "default")
        self.assertEqual([(p["var"], p["off"]) for p in eff_i],
                         [("CG", 44353361), ("CG", 44353392), ("CU", 4675737)])
        self.assertEqual([(p["var"], p["off"]) for p in eff_f],
                         [("CG", 44353809), ("CG", 44353840), ("CU", 4675737)])
        self.assertEqual([(p["var"], p["off"]) for p in eff_d],
                         [("CG", 47460321), ("CG", 47460353), ("CU", 4706215)])
        # intel30012 的三处 old/new 与 fsd-cn 一致（只是 CG 两处偏移不同）
        self.assertEqual([(p["old"], p["new"]) for p in eff_i],
                         [(p["old"], p["new"]) for p in eff_f])

    def test_other_groups_unchanged_under_intel30012(self):
        # PR #2 只给 summon 加了 intel30012 偏移；其它组的 default 偏移不变
        for gid in ("vent", "theater", "drivemodes", "otahide", "fsd", "fullscreen"):
            d = [(p["var"], p["off"]) for p in car_patch._eff_patches(gid, "default")]
            i = [(p["var"], p["off"]) for p in car_patch._eff_patches(gid, "intel30012")]
            self.assertEqual(d, i, gid)

    def test_refresh_profile_picks_intel30012_from_device_sizes(self):
        # 执行时：_refresh_profile 读取设备原厂库尺寸 → 识别 profile
        out = "".join("%s %s\n" % (k, v) for k, v in INTEL_SIZES.items())
        with mock.patch.object(car_patch, "ssh_ok", return_value=(True, out, "")):
            prof = car_patch._refresh_profile(["CG", "CV", "CU"])
        self.assertEqual(prof, "intel30012")
        self.assertEqual(car_patch._PROFILE, "intel30012")
        eff = car_patch._eff_patches("summon")
        self.assertEqual([p["off"] for p in eff], [44353361, 44353392, 4675737])
        # 恢复默认，避免污染其它测试
        car_patch._PROFILE = "default"

    def test_refresh_profile_picks_default_for_unknown_sizes(self):
        out = "CG 100\nCV 200\nCU 300\n"
        with mock.patch.object(car_patch, "ssh_ok", return_value=(True, out, "")):
            prof = car_patch._refresh_profile(["CG", "CV", "CU"])
        self.assertEqual(prof, "default")
        car_patch._PROFILE = "default"

    def test_apply_lib_refreshes_profile_before_choosing_offsets(self):
        # apply_lib 一开始就用 union 的 vars 刷新 profile，再取本构建条目
        imported = car_patch
        calls = []

        def fake_refresh(vars_):
            calls.append(list(vars_))
            imported._PROFILE = "intel30012"
            return "intel30012"

        # 让 apply_lib 在选完条目后安全返回（不打真实 SSH：mock 掉 xpin_off 使其失败退出）
        with mock.patch.object(car_patch, "_refresh_profile", side_effect=fake_refresh), \
                mock.patch.object(car_patch.mcu_mod, "xpin_off",
                                  return_value=(False, "no-ssh", [])), \
                mock.patch.object(car_patch, "_eff_patches", wraps=car_patch._eff_patches) as eff_m:
            car_patch.apply_lib("summon")
        self.assertTrue(calls, "apply_lib 必须先 _refresh_profile")
        # 刷新时传入的是 union vars（* → 覆盖 per_build 里出现的库）
        self.assertIn("CG", calls[0])
        self.assertIn("CU", calls[0])
        # 选择条目时用的是刷新后的 intel30012
        eff_args = [c.args for c in eff_m.call_args_list if c.args]
        self.assertTrue(any(a and a[0] == "summon" for a in eff_args), eff_args)
        car_patch._PROFILE = "default"


if __name__ == "__main__":
    unittest.main()
