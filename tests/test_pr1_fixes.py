#!/usr/bin/env python3
"""PR #1 审查修复回归测试（P0/P1/P2/P3 + 原测试盲区）。"""
import json
import os
import sys
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MAC_DIR = os.path.join(ROOT, "mac")
WIN_DIR = os.path.join(ROOT, "win", "scripts")
if MAC_DIR not in sys.path:
    sys.path.insert(0, MAC_DIR)

import mcu_mod  # noqa: E402
import car_patch  # noqa: E402
import restore  # noqa: E402
import model_manager  # noqa: E402
import sr_enhance as SR  # noqa: E402


def _legacy_ok(**kw):
    d = {"ok": True, "skipped": True, "mounts": [], "removed": False, "detail": ""}
    d.update(kw)
    return d


# 真实 Linux /proc/self/mountinfo 行（字段：id parent major:minor root mntopts ... - fstype source superopts）
MI_ROOT = (
    "36 35 98:0 / / rw,relatime shared:1 - ext4 /dev/mmcblk0p8 rw\n"
    "37 36 0:45 / /home rw,relatime shared:2 - tmpfs tmpfs rw\n"
)
MI_LEGACY_ROOT = MI_ROOT + (
    "41 36 98:0 /var/car-menu/libGUI.patch /usr/tesla/UI/lib/libQtCarGUI.so.1.0.0 "
    "rw,relatime shared:3 - ext4 /dev/mmcblk0p8 rw\n"
)
MI_LEGACY_VAR = (
    "36 35 98:0 / / rw,relatime shared:1 - ext4 /dev/mmcblk0p8 rw\n"
    "40 36 179:1 / /var rw,relatime shared:2 - ext4 /dev/mmcblk0p9 rw\n"
    "41 40 179:1 /car-menu/libGUI.patch /usr/tesla/UI/lib/libQtCarGUI.so.1.0.0 "
    "rw,relatime shared:3 - ext4 /dev/mmcblk0p9 rw\n"
)
MI_HOME_BIND = MI_ROOT + (
    "42 36 98:0 /home/tesla/car-menu/libGUI.patch /usr/tesla/UI/lib/libQtCarGUI.so.1.0.0 "
    "rw,relatime shared:3 - ext4 /dev/mmcblk0p8 rw\n"
)


def _mi_block(tag, mi):
    return "echo __%s__\n%s\necho __%sE__\n" % (tag, mi, tag)


class TestStaleCopyValidation(unittest.TestCase):
    def test_stale_copies_rules(self):
        orig = "/usr/tesla/UI/lib/libQtCarGUI.so.1.0.0"
        copy = "/home/tesla/car-menu/libGUI.patch"
        meta = {orig: {"fp": "100:111"}}
        base = {"orig": orig, "copy": copy, "fp": "100:111", "exists": True, "mounted": False}
        # 指纹一致 → 不陈旧
        self.assertEqual(mcu_mod.stale_copies([base], meta), [])
        # 指纹不符 → 陈旧
        self.assertEqual(mcu_mod.stale_copies([base], {orig: {"fp": "90:100"}}),
                         [(orig, copy)])
        # 没有元数据记录（旧版本留下的副本）→ 无法确认同源，按陈旧处理
        self.assertEqual(mcu_mod.stale_copies([base], {}), [(orig, copy)])
        # 已挂载 → 正被使用，不动
        mounted = dict(base, mounted=True)
        self.assertEqual(mcu_mod.stale_copies([mounted], {orig: {"fp": "90:100"}}), [])
        # 副本不存在 → 不删
        self.assertEqual(mcu_mod.stale_copies([dict(base, exists=False)], {}), [])
        # 读不到原厂指纹 → 不删
        self.assertEqual(mcu_mod.stale_copies([dict(base, fp="")], {}), [])

    def _fake_probe_out(self, fp_cur, meta, exists=True, mounted=False):
        return "\n".join([
            "__CM__",
            "FP 0 %s" % fp_cur,
            "EX 0 %s" % ("1" if exists else "0"),
            "MT 0 %s" % ("1" if mounted else ""),
            "__MB__",
            json.dumps(meta),
            "__ME__",
            "__CE__",
        ]) + "\n"

    def test_sync_copies_rebuilds_stale_copy_and_updates_meta(self):
        orig, copy = mcu_mod.GUI_LIB, mcu_mod.GUI_COPY
        cmds = []

        def fake_ssh_ok(cmd, timeout=90):
            cmds.append(cmd)
            if "__CM__" in cmd:
                return True, self._fake_probe_out("200:222", {orig: {"fp": "100:111"}}), ""
            if "cleaned" in cmd:
                return True, "cleaned\n", ""
            return True, "ok\n", ""

        extra = (mcu_mod.CAR_MENU + "/layout.json", mcu_mod.GUI_GUARD, mcu_mod.NOFLASH_OFF)
        with mock.patch.object(mcu_mod, "ssh_ok", side_effect=fake_ssh_ok):
            res = mcu_mod.sync_copies([(orig, copy)], extra)
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["stale"], [copy])
        self.assertEqual(res["fp"][orig], "200:222")
        cleanup = [c for c in cmds if "cleaned" in c]
        self.assertEqual(len(cleanup), 1, cmds)
        c = cleanup[0]
        for want in ("rm -f %s" % copy, mcu_mod.CAR_MENU + "/layout.json",
                     mcu_mod.GUI_GUARD, mcu_mod.NOFLASH_OFF,
                     "cp -f %s %s" % (orig, copy), "chmod 644 %s" % copy,
                     mcu_mod.ORIG_META, "200:222"):
            self.assertIn(want, c)
        # mkdir 在 cp 之前；noflash.off 仅在 QtCarServer 未挂载时清理
        self.assertLess(c.index("mkdir -p " + mcu_mod.CAR_MENU), c.index("cp -f "))
        self.assertIn("if ! awk -v t=%s '$2==t' /proc/mounts 2>/dev/null | grep -q .; "
                      "then rm -f %s; fi" % (mcu_mod.BINPATH, mcu_mod.NOFLASH_OFF), c)
        # 新指纹写进 meta（不再写旧指纹 100:111）
        self.assertNotIn("100:111", c)

    def test_sync_copies_mounted_or_fresh_untouched(self):
        orig, copy = mcu_mod.VAPI_LIB, mcu_mod.VAPI_COPY
        for fp, meta, mounted in (("200:222", {orig: {"fp": "100:111"}}, True),
                                  ("100:111", {orig: {"fp": "100:111"}}, False)):
            cmds = []

            def fake_ssh_ok(cmd, timeout=90):
                cmds.append(cmd)
                return True, self._fake_probe_out(fp, meta, mounted=mounted), ""

            with mock.patch.object(mcu_mod, "ssh_ok", side_effect=fake_ssh_ok):
                res = mcu_mod.sync_copies([(orig, copy)], ("/x/layout.json",))
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["stale"], [])
            self.assertFalse(any("rm -f" in c for c in cmds), cmds)
            if mounted:
                # 已挂载库的 stat mtime 是补丁副本的，绝不能收集进待记录指纹
                self.assertEqual(res["mounted"], [orig])
                self.assertEqual(res["fp"], {})
            else:
                self.assertEqual(res["fp"].get(orig), fp)

    def test_sync_copies_unknown_output_noop(self):
        with mock.patch.object(mcu_mod, "ssh_ok", return_value=(True, "ok\n", "")):
            res = mcu_mod.sync_copies([(mcu_mod.GUI_LIB, mcu_mod.GUI_COPY)], ("/x/y",))
        self.assertTrue(res["ok"])
        self.assertEqual(res["stale"], [])

    def test_record_copy_meta_only_writes_when_changed(self):
        orig = mcu_mod.GUI_LIB
        cmds = []

        def fake_ssh_ok(cmd, timeout=90):
            cmds.append(cmd)
            return True, "ok\n", ""

        with mock.patch.object(mcu_mod, "ssh_ok", side_effect=fake_ssh_ok):
            # 已记录一致 → 不发 ssh
            self.assertTrue(mcu_mod.record_copy_meta(
                {"fp": {orig: "100:111"}, "meta": {orig: {"fp": "100:111"}}}))
            self.assertEqual(cmds, [])
            # 新副本记录指纹 → 写入 orig_meta.json
            self.assertTrue(mcu_mod.record_copy_meta({"fp": {orig: "100:111"}, "meta": {}}))
        self.assertEqual(len(cmds), 1)
        self.assertIn(mcu_mod.ORIG_META, cmds[0])
        self.assertIn("100:111", cmds[0])

    def test_mounted_library_never_poisons_orig_meta(self):
        """已挂载库的新 mtime 不得写进 orig_meta.json（否则正常重启误判 OTA）。"""
        orig, copy = mcu_mod.GUI_LIB, mcu_mod.GUI_COPY
        cmds = []

        def fake_ssh_ok(cmd, timeout=90):
            cmds.append(cmd)
            if "__CM__" in cmd:
                return True, self._fake_probe_out("999:999", {orig: {"fp": "100:111"}},
                                                  mounted=True), ""
            return True, "ok\n", ""

        with mock.patch.object(mcu_mod, "ssh_ok", side_effect=fake_ssh_ok):
            res = mcu_mod.sync_copies([(orig, copy)], ("/x/layout.json",))
            self.assertEqual(res["mounted"], [orig])
            self.assertEqual(res["fp"], {})
            # 即使调用方硬塞 fp，record_copy_meta 也要按 mounted 跳过
            poisoned = {"fp": {orig: "999:999"}, "mounted": [orig], "meta": {}}
            self.assertTrue(mcu_mod.record_copy_meta(poisoned))
        self.assertFalse(any(("> " + mcu_mod.ORIG_META) in c for c in cmds), cmds)
        self.assertNotIn("999:999", json.dumps(poisoned["meta"]))

    def test_mixed_mounted_and_unmounted_only_records_unmounted_fp(self):
        p0 = (mcu_mod.GUI_LIB, mcu_mod.GUI_COPY)
        p1 = (mcu_mod.VAPI_LIB, mcu_mod.VAPI_COPY)
        out = "\n".join([
            "__CM__",
            "FP 0 999:999", "EX 0 1", "MT 0 1",
            "FP 1 200:222", "EX 1 1", "MT 1 ",
            "__MB__", json.dumps({}), "__ME__", "__CE__",
        ]) + "\n"

        def fake_ssh_ok(cmd, timeout=90):
            if "__CM__" in cmd:
                return True, out, ""
            return True, "ok\n", ""

        with mock.patch.object(mcu_mod, "ssh_ok", side_effect=fake_ssh_ok):
            res = mcu_mod.sync_copies([p0, p1], ())
        self.assertEqual(res["mounted"], [mcu_mod.GUI_LIB])
        self.assertEqual(res["fp"], {mcu_mod.VAPI_LIB: "200:222"})
        self.assertNotIn(mcu_mod.GUI_LIB, res["fp"])

    def test_probe_detects_stale_copy_cleans_and_reprobes(self):
        gid = "otahide"
        vars_ = car_patch._group_vars(gid)
        self.assertIn("CG", vars_)
        cg = car_patch.FILES["CG"]
        eff = car_patch._eff_patches(gid, "default")
        cmds = []
        state = {"cleaned": False, "probes": 0}

        def fake_ssh(cmd, timeout=90):
            cmds.append(cmd)
            if "echo __B__" in cmd:
                state["probes"] += 1
                meta = {cg["path"]: {"fp": ("100:111" if state["cleaned"] else "90:100")}}
                body = ["echo __B__", "SZ CG 100", "OG CG 100", "OM CG 111", "MT CG ",
                        "XP NA"]
                for i, p in enumerate(eff):
                    body.append("BT %s %d %s" % (gid, i, p["old"].lower()))
                body += ["echo __MB__", json.dumps(meta), "echo __ME__", "echo __E__"]
                return True, "\n".join(body) + "\n", ""
            if "rm -f" in cmd and "cleaned" in cmd:
                state["cleaned"] = True
                return True, "cleaned\n", ""
            return True, "ok\n", ""

        car_patch._LAYOUT = {"stale": {"n": 99}}
        car_patch._PROFILE = "default"
        try:
            with mock.patch.object(car_patch, "ssh_ok", side_effect=fake_ssh), \
                    mock.patch.object(mcu_mod, "ssh_ok", side_effect=fake_ssh):
                d, err = car_patch._probe([gid])
        finally:
            car_patch._LAYOUT = None
        self.assertEqual(err, "")
        self.assertTrue(state["cleaned"])
        self.assertEqual(state["probes"], 2, cmds)
        cleanup = [c for c in cmds if "cleaned" in c and "rm -f" in c]
        self.assertEqual(len(cleanup), 1)
        for want in ("rm -f %s" % cg["copy"], car_patch.LAYOUT,
                     mcu_mod.GUI_GUARD, mcu_mod.NOFLASH_OFF,
                     "cp -f %s %s" % (cg["path"], cg["copy"])):
            self.assertIn(want, cleanup[0])
        self.assertEqual(d["bt"]["%s_0" % gid], eff[0]["old"].lower())
        self.assertEqual(car_patch._LAYOUT, None)

    def test_probe_detects_legacy_var_mount_and_reprobes(self):
        gid = "otahide"
        cmds = []
        state = {"probes": 0}

        def fake_ssh(cmd, timeout=90):
            cmds.append(cmd)
            if "echo __B__" in cmd:
                state["probes"] += 1
                mi = MI_LEGACY_ROOT if state["probes"] == 1 else MI_ROOT
                body = ["echo __B__", "OG CG 100", "OM CG 111", "XP NA"]
                body += ["echo __MI0__", mi + "echo __MI0E__",
                         "LD %s" % ("1" if state["probes"] == 1 else "0")]
                body += ["echo __MB__", "{}", "echo __ME__", "echo __E__"]
                return True, "\n".join(body) + "\n", ""
            if "__MI0__" in cmd:
                return True, "__MI0__\n" + MI_LEGACY_ROOT + "__MI0E__\nLD 1\n", ""
            if "__MI1__" in cmd:
                return True, "__MI1__\n" + MI_ROOT + "__MI1E__\nLD 1\n", ""
            if "AFTER rem=" in cmd:
                return True, "AFTER rem=1\n", ""
            return True, "ok\n", ""

        with mock.patch.object(car_patch, "ssh_ok", side_effect=fake_ssh), \
                mock.patch.object(mcu_mod, "ssh_ok", side_effect=fake_ssh):
            car_patch._PROFILE = "default"
            d, err = car_patch._probe([gid])
        self.assertEqual(err, "")
        self.assertEqual(state["probes"], 2, cmds)
        # 旧挂载检测必须用 /proc/self/mountinfo（真实 Linux 行），而非 /proc/mounts 第 1 列
        self.assertTrue(any("__MI0__" in c and "/proc/self/mountinfo" in c for c in cmds), cmds)
        self.assertFalse(any("awk 'index($1" in c and "/var/car-menu/" in c for c in cmds), cmds)
        unmount_cmds = [c for c in cmds if "for t in " in c and "umount" in c]
        self.assertEqual(len(unmount_cmds), 1)
        self.assertIn("/usr/tesla/UI/lib/libQtCarGUI.so.1.0.0", unmount_cmds[0])
        self.assertIn("umount -l", unmount_cmds[0])
        self.assertTrue(any("rm -rf /var/car-menu" in c for c in cmds), cmds)

    def test_probe_cleans_legacy_mount_then_stale_copy_in_two_rounds(self):
        gid = "otahide"
        cg = car_patch.FILES["CG"]
        eff = car_patch._eff_patches(gid, "default")
        cmds = []
        state = {"probes": 0, "legacy_cleaned": False, "stale_cleaned": False}

        def fake_ssh(cmd, timeout=90):
            cmds.append(cmd)
            if "echo __B__" in cmd:
                state["probes"] += 1
                mounted = not state["legacy_cleaned"]
                meta = {cg["path"]: {"fp": ("200:222" if state["stale_cleaned"] else "90:100")}}
                mi = MI_LEGACY_ROOT if mounted else MI_ROOT
                body = ["echo __B__", "SZ CG 100", "OG CG %s" % (100 if mounted else 200),
                        "OM CG %s" % (111 if mounted else 222),
                        "MT CG %s" % ("1" if mounted else ""), "XP NA"]
                body += ["echo __MI0__", mi + "echo __MI0E__",
                         "LD %s" % ("1" if mounted else "0")]
                for i, p in enumerate(eff):
                    body.append("BT %s %d %s" % (gid, i, p["old"].lower()))
                body += ["echo __MB__", json.dumps(meta), "echo __ME__", "echo __E__"]
                return True, "\n".join(body) + "\n", ""
            if "__MI0__" in cmd:
                return True, "__MI0__\n" + MI_LEGACY_ROOT + "__MI0E__\nLD 1\n", ""
            if "__MI1__" in cmd:
                state["legacy_cleaned"] = True
                return True, "__MI1__\n" + MI_ROOT + "__MI1E__\nLD 1\n", ""
            if "AFTER rem=" in cmd:
                return True, "AFTER rem=1\n", ""
            if "cleaned" in cmd and "rm -f" in cmd:
                state["stale_cleaned"] = True
                return True, "cleaned\n", ""
            return True, "ok\n", ""

        with mock.patch.object(car_patch, "ssh_ok", side_effect=fake_ssh), \
                mock.patch.object(mcu_mod, "ssh_ok", side_effect=fake_ssh):
            car_patch._PROFILE = "default"
            d, err = car_patch._probe([gid])
        self.assertEqual(err, "")
        self.assertTrue(state["legacy_cleaned"] and state["stale_cleaned"])
        self.assertEqual(state["probes"], 3, cmds)
        self.assertEqual(d["og"]["CG"], "200")
        car_patch._PROFILE = "default"

    def test_probe_after_cleanup_redetects_profile(self):
        """旧挂载让首轮按旧固件尺寸识别 profile 时，清理后重探要能重新识别构建。"""
        gid = "otahide"
        cmds = []
        state = {"legacy_cleaned": False}

        def fake_ssh(cmd, timeout=90):
            cmds.append(cmd)
            if "echo __B__" in cmd:
                if not state["legacy_cleaned"]:
                    body = ["echo __B__", "SZ CG 79864856", "OG CG 79864856",
                            "OM CG 111", "MT CG 1", "XP NA",
                            "echo __MI0__", MI_LEGACY_ROOT + "echo __MI0E__",
                            "LD 1",
                            "echo __MB__", "{}", "echo __ME__", "echo __E__"]
                else:
                    body = ["echo __B__", "SZ CG ", "OG CG 1234",
                            "OM CG 222", "MT CG ", "XP NA",
                            "echo __MI0__", MI_ROOT + "echo __MI0E__",
                            "LD 0",
                            "echo __MB__", "{}", "echo __ME__", "echo __E__"]
                return True, "\n".join(body) + "\n", ""
            if "__MI0__" in cmd:
                return True, "__MI0__\n" + MI_LEGACY_ROOT + "__MI0E__\nLD 1\n", ""
            if "__MI1__" in cmd:
                state["legacy_cleaned"] = True
                return True, "__MI1__\n" + MI_ROOT + "__MI1E__\nLD 1\n", ""
            if "AFTER rem=" in cmd:
                return True, "AFTER rem=1\n", ""
            return True, "ok\n", ""

        car_patch._LAYOUT = {}
        car_patch._PROFILE = "default"
        try:
            with mock.patch.object(car_patch, "ssh_ok", side_effect=fake_ssh), \
                    mock.patch.object(mcu_mod, "ssh_ok", side_effect=fake_ssh):
                _d, err = car_patch._probe([gid])
        finally:
            car_patch._LAYOUT = None
            car_patch._PROFILE = "default"
        self.assertEqual(err, "")
        self.assertTrue(state["legacy_cleaned"])
        self.assertEqual(car_patch._PROFILE, "default")
        probes = [c for c in cmds if "echo __B__" in c]
        # 最后一次重探按清理后重新识别出的 default 构建取 BT 偏移
        self.assertIn("40052272", probes[-1])

    def test_file_sizes_prefers_original_library(self):
        cmds = []

        def fake_ssh(cmd, timeout=90):
            cmds.append(cmd)
            return True, "CG 79864856\n", ""

        with mock.patch.object(car_patch, "ssh_ok", side_effect=fake_ssh):
            sz = car_patch._file_sizes(["CG"])
        self.assertEqual(sz, {"CG": "79864856"})
        c = cmds[0]
        self.assertLess(c.index(car_patch.FILES["CG"]["path"]),
                        c.index(car_patch.FILES["CG"]["copy"]))
        self.assertIn("||", c)


class TestLegacyCleanup(unittest.TestCase):
    def test_legacy_mount_targets_parses_real_mountinfo(self):
        # /var 在根分区：root 是 /var/car-menu/...，设备号 = / 的设备号
        self.assertEqual(
            mcu_mod.legacy_mount_targets(MI_LEGACY_ROOT),
            [("/var/car-menu/libGUI.patch", "/usr/tesla/UI/lib/libQtCarGUI.so.1.0.0")])
        # /var 独立分区：root 是 /car-menu/...，设备号 = /var 的设备号
        self.assertEqual(
            mcu_mod.legacy_mount_targets(MI_LEGACY_VAR),
            [("/car-menu/libGUI.patch", "/usr/tesla/UI/lib/libQtCarGUI.so.1.0.0")])
        # 新路径 /home/tesla/car-menu 的 bind 挂载不是旧路径残留
        self.assertEqual(mcu_mod.legacy_mount_targets(MI_HOME_BIND), [])
        self.assertEqual(mcu_mod.legacy_mount_targets(MI_ROOT), [])
        # 挂载点本身是 /var/car-menu 的条目跳过
        mi = MI_ROOT + (
            "50 36 98:0 /car-menu /var/car-menu rw,relatime shared:4 - ext4 /dev/mmcblk0p8 rw\n")
        self.assertEqual(mcu_mod.legacy_mount_targets(mi), [])
        self.assertEqual(mcu_mod.legacy_mount_targets(""), [])

    def test_legacy_cleanup_unmounts_and_removes_dir(self):
        cmds = []

        def fake_ssh_ok(cmd, timeout=90):
            cmds.append(cmd)
            if "__MI0__" in cmd:
                return True, "__MI0__\n" + MI_LEGACY_ROOT + "__MI0E__\nLD 1\n", ""
            if "__MI1__" in cmd:
                return True, "__MI1__\n" + MI_ROOT + "__MI1E__\nLD 1\n", ""
            if "AFTER rem=" in cmd:
                return True, "AFTER rem=1\n", ""
            return True, "ok\n", ""

        with mock.patch.object(mcu_mod, "ssh_ok", side_effect=fake_ssh_ok):
            r = mcu_mod.legacy_cleanup()
        self.assertTrue(r["ok"], r)
        self.assertTrue(r["removed"])
        self.assertFalse(r["exists_after"])
        self.assertEqual(r["mounts"],
                         [("/var/car-menu/libGUI.patch",
                           "/usr/tesla/UI/lib/libQtCarGUI.so.1.0.0")])
        self.assertEqual(r["remaining"], [])
        self.assertEqual(len(cmds), 3)
        self.assertIn("/proc/self/mountinfo", cmds[0])
        self.assertNotIn("/proc/mounts", cmds[0])
        self.assertIn("umount", cmds[1])
        self.assertIn('for t in /usr/tesla/UI/lib/libQtCarGUI.so.1.0.0; do umount "$t"',
                      cmds[1])
        self.assertIn("umount -l", cmds[1])
        self.assertIn("rm -rf /var/car-menu", cmds[2])
        self.assertIn("AFTER rem=", cmds[2])

    def test_legacy_cleanup_reports_remaining_mounts(self):
        cmds = []

        def fake_ssh_ok(cmd, timeout=90):
            cmds.append(cmd)
            if "__MI0__" in cmd:
                return True, "__MI0__\n" + MI_LEGACY_ROOT + "__MI0E__\nLD 1\n", ""
            if "__MI1__" in cmd:
                return True, "__MI1__\n" + MI_LEGACY_ROOT + "__MI1E__\nLD 1\n", ""
            return True, "ok\n", ""

        with mock.patch.object(mcu_mod, "ssh_ok", side_effect=fake_ssh_ok):
            r = mcu_mod.legacy_cleanup()
        self.assertFalse(r["ok"])
        self.assertFalse(r["removed"])
        self.assertTrue(r["exists_after"])
        self.assertEqual(len(r["mounts"]), 1)
        self.assertEqual(len(r["remaining"]), 1)
        self.assertIn("未清干净", r["detail"])
        # 旧挂载没清干净时绝不能删目录
        self.assertFalse(any("rm -rf /var/car-menu" in c for c in cmds), cmds)

    def test_legacy_cleanup_reports_rm_failure(self):
        def fake_ssh_ok(cmd, timeout=90):
            if "__MI0__" in cmd:
                return True, "__MI0__\n" + MI_LEGACY_ROOT + "__MI0E__\nLD 1\n", ""
            if "__MI1__" in cmd:
                return True, "__MI1__\n" + MI_ROOT + "__MI1E__\nLD 1\n", ""
            if "AFTER rem=" in cmd:
                return True, "AFTER rem=0\n", ""
            return True, "ok\n", ""

        with mock.patch.object(mcu_mod, "ssh_ok", side_effect=fake_ssh_ok):
            r = mcu_mod.legacy_cleanup()
        self.assertFalse(r["ok"])
        self.assertFalse(r["removed"])
        self.assertTrue(r["exists_after"])
        self.assertIn("删除 /var/car-menu 失败", r["detail"])

    def test_legacy_cleanup_no_residual(self):
        cmds = []

        def fake_ssh_ok(cmd, timeout=90):
            cmds.append(cmd)
            return True, "__MI0__\n" + MI_ROOT + "__MI0E__\nLD 0\n", ""

        with mock.patch.object(mcu_mod, "ssh_ok", side_effect=fake_ssh_ok):
            r = mcu_mod.legacy_cleanup()
        self.assertTrue(r["ok"], r)
        self.assertFalse(r["removed"])
        self.assertEqual(r["mounts"], [])
        self.assertEqual(len(cmds), 1)

    def test_mount_copy_cmd_uses_dev_ino_identity_and_remount_rollback(self):
        orig, copy = mcu_mod.GUI_LIB, mcu_mod.GUI_COPY
        c = mcu_mod.mount_copy_cmd(orig, copy)
        # 同源判断用 stat -c '%d:%i'（bind mount 共享 inode），不再错误比较 /proc/mounts $1==源路径
        self.assertIn("stat -c '%%d:%%i' %s" % orig, c)
        self.assertIn("stat -c '%%d:%%i' %s" % copy, c)
        self.assertNotIn("$1==", c)
        self.assertIn("mount --bind %s %s" % (copy, orig), c)
        self.assertIn("umount -l %s" % orig, c)
        self.assertIn("else umount %s 2>/dev/null; echo remount_failed" % orig, c)

    def test_legacy_cleanup_unknown_output_noop(self):
        with mock.patch.object(mcu_mod, "ssh_ok", return_value=(True, "ok\n", "")):
            r = mcu_mod.legacy_cleanup()
        self.assertTrue(r["ok"])
        self.assertTrue(r.get("skipped"))

    def test_ensure_persist_copies_clears_dyn_cache_on_stale(self):
        with mock.patch.object(mcu_mod, "legacy_cleanup", return_value=_legacy_ok()), \
                mock.patch.object(mcu_mod, "sync_copies",
                                  return_value={"ok": True, "stale": [mcu_mod.GUI_COPY],
                                                "fp": {}, "meta": {}, "detail": "rebuilt"}):
            lg, sc = mcu_mod.ensure_persist_copies()
        self.assertTrue(lg["ok"])
        self.assertEqual(sc["stale"], [mcu_mod.GUI_COPY])


class TestWebcamFullAndApplyDeferred(unittest.TestCase):
    def _webcam_fake(self, cmds):
        def fake_ssh_ok(cmd, timeout=90):
            cmds.append(cmd)
            if "echo __NO_XPIN__" in cmd:
                return True, "__NO_XPIN__\n", ""
            if cmd.startswith("test -f "):
                return True, "ok\n", ""
            if "awk -v t=" in cmd and "{print 1}" in cmd:
                return True, ("1\n" if mcu_mod.BINPATH in cmd else ""), ""
            if "sv status " in cmd and "sv start" not in cmd and "sv restart" not in cmd:
                return True, "run: qtcar-carserver: (pid 123) 10s\n", ""
            if "sv stop " in cmd:
                return True, "stopped\n", ""
            if "mkdir -p /home/tesla/car-menu" in cmd and "chmod " in cmd:
                return True, "ok\n", ""
            if "mount --bind" in cmd:
                return True, "mounted\n", ""
            if "remote_photobooth_enabled" in cmd:
                return True, "created\n", ""
            if "/usr/local/bin/sdv FEATURE_CamViewerServiceEnabled true" in cmd:
                return True, "sdv_ok\n", ""
            if "sv start " in cmd or "sv restart " in cmd:
                return True, "run: svc: (pid 200) 2s\n", ""
            return True, "ok\n", ""
        return fake_ssh_ok

    def _patch_ok(self, copy, syms, skip_names=frozenset(), false_names=frozenset()):
        return {"ok": True, "written": [{"name": "x", "off": 0, "ok": True,
                                         "bytes": "b001c39090"}],
                "skipped": [], "missing": []}, None

    def test_webcam_full_defer_restart_defers_sdv_and_leaves_restart_to_caller(self):
        cmds = []
        with mock.patch.object(mcu_mod, "tunnel_up", return_value=True), \
                mock.patch.object(mcu_mod, "ssh_ok", side_effect=self._webcam_fake(cmds)), \
                mock.patch.object(mcu_mod, "_patch_sym_entries", side_effect=self._patch_ok), \
                mock.patch.object(mcu_mod, "note_state"):
            res = mcu_mod.apply_webcam_full(do_restart=False, defer_restart=True)
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["services"], ["qtcar", "qtcar-carserver", "qtcar-vehicle"])
        self.assertTrue(any("stat -c '%d:%i'" in c and "mount --bind" in c for c in cmds), cmds)
        self.assertFalse(any("FEATURE_CamViewerServiceEnabled" in c for c in cmds), cmds)
        self.assertTrue(any("延后到统一重启后" in s["step"] for s in res["steps"]))
        # 服务保持停止（由 restore 统一重启），这里不能自己 start/restart
        self.assertFalse(any("sv start qtcar-carserver" in c or "sv restart qtcar-carserver" in c
                             for c in cmds), cmds)

    def test_webcam_full_no_restart_cli_resumes_stopped_service_and_writes_sdv(self):
        cmds = []
        with mock.patch.object(mcu_mod, "tunnel_up", return_value=True), \
                mock.patch.object(mcu_mod, "ssh_ok", side_effect=self._webcam_fake(cmds)), \
                mock.patch.object(mcu_mod, "_patch_sym_entries", side_effect=self._patch_ok), \
                mock.patch.object(mcu_mod, "note_state"):
            res = mcu_mod.apply_webcam_full(do_restart=False, defer_restart=False)
        self.assertTrue(res["ok"], res)
        self.assertTrue(any("sv start qtcar-carserver" in c for c in cmds), cmds)
        self.assertTrue(any("FEATURE_CamViewerServiceEnabled true" in c for c in cmds), cmds)

    def test_webcam_full_records_unmounted_orig_fp_only_after_copies(self):
        cmds = []

        def fake_ssh_ok(cmd, timeout=90):
            cmds.append(cmd)
            if "__MI0__" in cmd:
                return True, "__MI0__\n" + MI_ROOT + "__MI0E__\nLD 0\n", ""
            if "__CM__" in cmd:
                out = "\n".join([
                    "__CM__",
                    "FP 0 100:111", "EX 0 0", "MT 0 ",
                    "FP 1 200:222", "EX 1 0", "MT 1 ",
                    "__MB__", "{}", "__ME__", "__CE__",
                ]) + "\n"
                return True, out, ""
            if cmd.startswith("test -f "):
                return True, "ok\n", ""
            if "awk -v t=" in cmd and "{print 1}" in cmd:
                return True, "", ""
            if "sv status " in cmd and "sv start" not in cmd and "sv restart" not in cmd:
                return True, "run: qtcar-carserver: (pid 123) 10s\n", ""
            if "sv stop " in cmd:
                return True, "stopped\n", ""
            if "mkdir -p /home/tesla/car-menu" in cmd and "chmod " in cmd:
                return True, "ok\n", ""
            if "orig_meta.json" in cmd and "printf" in cmd:
                return True, "ok\n", ""
            if "mount --bind" in cmd:
                return True, "mounted\n", ""
            if "remote_photobooth_enabled" in cmd:
                return True, "created\n", ""
            if "/usr/local/bin/sdv FEATURE_CamViewerServiceEnabled true" in cmd:
                return True, "sdv_ok\n", ""
            if "sv start " in cmd or "sv restart " in cmd:
                return True, "run: svc: (pid 200) 2s\n", ""
            return True, "ok\n", ""

        with mock.patch.object(mcu_mod, "tunnel_up", return_value=True), \
                mock.patch.object(mcu_mod, "ssh_ok", side_effect=fake_ssh_ok), \
                mock.patch.object(mcu_mod, "_patch_sym_entries", side_effect=self._patch_ok), \
                mock.patch.object(mcu_mod, "note_state"):
            res = mcu_mod.apply_webcam_full(do_restart=True)
        self.assertTrue(res["ok"], res)
        meta_cmds = [i for i, c in enumerate(cmds)
                     if ("> " + mcu_mod.ORIG_META) in c and "printf" in c]
        self.assertEqual(len(meta_cmds), 1, cmds)
        mounts = [i for i, c in enumerate(cmds) if "mount --bind" in c]
        self.assertTrue(mounts)
        # 记录 orig_meta.json 必须在副本准备/挂载完成之后
        self.assertGreater(meta_cmds[0], max(mounts))
        mk = cmds[meta_cmds[0]]
        self.assertIn("100:111", mk)
        self.assertIn("200:222", mk)
        # 两条记录都来自未挂载的 /usr 原厂 stat，不含任何补丁副本 mtime
        self.assertNotIn(":999", mk)

    def _apply_fake(self, cmds):
        patches = [{"id": 1, "what": "x", "offset": 0, "old": "00", "new": "b001c39090"}]

        def fake_ssh_ok(cmd, timeout=90):
            cmds.append(cmd)
            if "awk -v t=" in cmd and "{print 1}" in cmd:
                return True, "", ""
            if "od -An -tx1" in cmd and "dd if=" in cmd:
                return True, "b001c39090\n", ""
            if "remote_dashcam_enabled" in cmd:
                return True, "created\n", ""
            if "/usr/local/bin/sdv" in cmd:
                return True, "sdv_ok\n", ""
            if "SERVICE_STABLE" in cmd:
                return True, "run: ok: (pid 1) 1s\nrun: ok: (pid 1) 2s\nSERVICE_STABLE\n", ""
            if "sv status" in cmd or "sv stop" in cmd:
                return True, "run: ok\n", ""
            if "mount --bind" in cmd:
                return True, "mounted\n", ""
            return True, "ok\n", ""
        return patches, fake_ssh_ok

    def test_apply_defer_restart_defers_sdv_and_cam_dv(self):
        cmds = []
        patches, fake = self._apply_fake(cmds)
        live_calls = []

        def fake_live(do_restart=True, defer_restart=False):
            live_calls.append((do_restart, defer_restart))
            return [{"step": "实时画面", "ok": True}], True

        with mock.patch.object(mcu_mod, "tunnel_up", return_value=True), \
                mock.patch.object(mcu_mod, "ssh_ok", side_effect=fake), \
                mock.patch.object(mcu_mod, "xpin_off", return_value=(True, "ok", False)), \
                mock.patch.object(mcu_mod, "apply_gui",
                                  return_value=([{"step": "GUI 守卫", "ok": True}], [], True)), \
                mock.patch.object(mcu_mod, "apply_live", side_effect=fake_live), \
                mock.patch.object(mcu_mod, "_state_flag", return_value=False), \
                mock.patch.object(mcu_mod, "note_state"):
            res = mcu_mod.apply(patches=patches, do_restart=False, defer_restart=True)
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["services"], ["hermes-livestream", "qtcar", "qtcar-carserver"])
        self.assertIn((False, True), live_calls)
        self.assertFalse(any("FEATURE_CamViewerServiceEnabled" in c for c in cmds), cmds)
        self.assertTrue(any("延后到统一重启后" in s["step"] for s in res["steps"]))
        self.assertFalse(any("sv start qtcar-carserver" in c or "sv restart qtcar-carserver" in c
                             for c in cmds), cmds)

    def test_apply_no_restart_cli_resumes_service_and_writes_sdv(self):
        cmds = []
        patches, fake = self._apply_fake(cmds)
        live_calls = []

        def fake_live(do_restart=True, defer_restart=False):
            live_calls.append((do_restart, defer_restart))
            return [{"step": "实时画面", "ok": True}], True

        with mock.patch.object(mcu_mod, "tunnel_up", return_value=True), \
                mock.patch.object(mcu_mod, "ssh_ok", side_effect=fake), \
                mock.patch.object(mcu_mod, "xpin_off", return_value=(True, "ok", False)), \
                mock.patch.object(mcu_mod, "apply_gui",
                                  return_value=([{"step": "GUI 守卫", "ok": True}], [], True)), \
                mock.patch.object(mcu_mod, "apply_live", side_effect=fake_live), \
                mock.patch.object(mcu_mod, "_state_flag", return_value=False), \
                mock.patch.object(mcu_mod, "note_state"):
            res = mcu_mod.apply(patches=patches, do_restart=False, defer_restart=False)
        self.assertTrue(res["ok"], res)
        self.assertIn((False, False), live_calls)
        self.assertTrue(any("sv start qtcar-carserver" in c for c in cmds), cmds)
        self.assertTrue(any("FEATURE_CamViewerServiceEnabled true" in c for c in cmds), cmds)

    def _noflash_fake(self, cmds):
        def fake_ssh_ok(cmd, timeout=90):
            cmds.append(cmd)
            if "echo copied" in cmd:
                return True, "copied\n", ""
            if "od -An -v -tx1" in cmd:
                return True, "31c0c3\n", ""
            if "mount --bind" in cmd:
                return True, "mounted\n", ""
            if "sv stop " in cmd:
                return True, "stopped\n", ""
            if "sv status" in cmd and ("sv start" in cmd or "sv restart" in cmd):
                return True, "run: ok\n", ""
            return True, "ok\n", ""
        return fake_ssh_ok

    def test_noflash_no_restart_resumes_but_defer_leaves_stopped(self):
        loc = ({"off": 16, "old3": mcu_mod.HEADLIGHT_OLD, "size": 10}, None)
        cmds = []
        with mock.patch.object(mcu_mod, "tunnel_up", return_value=True), \
                mock.patch.object(mcu_mod, "ssh_ok", side_effect=self._noflash_fake(cmds)), \
                mock.patch.object(mcu_mod, "xpin_off", return_value=(True, "ok", False)), \
                mock.patch.object(mcu_mod, "_hl_locate", return_value=loc), \
                mock.patch.object(mcu_mod, "note_state"):
            res = mcu_mod.apply_noflash(do_restart=False, defer_restart=False)
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["services"], ["qtcar-carserver"])
        self.assertTrue(any("sv start qtcar-carserver" in c for c in cmds), cmds)

        cmds2 = []
        with mock.patch.object(mcu_mod, "tunnel_up", return_value=True), \
                mock.patch.object(mcu_mod, "ssh_ok", side_effect=self._noflash_fake(cmds2)), \
                mock.patch.object(mcu_mod, "xpin_off", return_value=(True, "ok", False)), \
                mock.patch.object(mcu_mod, "_hl_locate", return_value=loc), \
                mock.patch.object(mcu_mod, "note_state"):
            res2 = mcu_mod.apply_noflash(do_restart=False, defer_restart=True)
        self.assertTrue(res2["ok"], res2)
        self.assertEqual(res2["services"], ["qtcar-carserver"])
        self.assertFalse(any("sv start qtcar-carserver" in c or "sv restart qtcar-carserver" in c
                             for c in cmds2), cmds2)


class TestRestartAndPostRestart(unittest.TestCase):
    def test_restart_services_once_orders_and_parses(self):
        cmds = []

        def fake_ssh(cmd, timeout=120):
            cmds.append(cmd)
            return 0, ("SR qtcar-carserver run: qtcar-carserver: (pid 1) 0s\n"
                       "SR qtcar run: qtcar: (pid 2) 0s\n"
                       "SR hermes-livestream run: hermes-livestream: (pid 3) 0s\n"), ""

        with mock.patch.object(restore.mcu_mod, "ssh", side_effect=fake_ssh), \
                mock.patch.object(restore, "_wait_qtcar_ready", return_value=(True, "QTCAR_READY")) as mw:
            r = restore._restart_services_once({"hermes-livestream", "qtcar", "qtcar-carserver"})
        self.assertTrue(r["ok"], r)
        self.assertIn("for s in qtcar-carserver qtcar hermes-livestream; do",
                      cmds[0])
        self.assertTrue(mw.called)
        self.assertEqual(r["steps"][0]["step"], "统一重启 QtCar 服务（仅一次）")
        self.assertEqual(r["steps"][1]["step"], "等待 QtCar 显示就绪")
        self.assertTrue(r["steps"][1]["ok"])

    def test_restart_services_once_reports_failure_and_skips_wait(self):
        def fake_ssh(cmd, timeout=120):
            return 0, ("SR qtcar-carserver run: qtcar-carserver: (pid 1) 0s\n"
                       "SR qtcar down: qtcar: (pid 0) 0s\n"), ""

        with mock.patch.object(restore.mcu_mod, "ssh", side_effect=fake_ssh), \
                mock.patch.object(restore, "_wait_qtcar_ready") as mw:
            r = restore._restart_services_once({"qtcar", "qtcar-carserver"})
        self.assertFalse(r["ok"])
        self.assertIn("服务状态异常", r["msg"])
        self.assertFalse(mw.called)
        self.assertIn("qtcar=down", r["steps"][0]["detail"])

    def test_restart_services_once_no_services(self):
        with mock.patch.object(restore.mcu_mod, "ssh") as ms:
            r = restore._restart_services_once(set())
        self.assertTrue(r["ok"])
        self.assertEqual(r["msg"], "无需重启")
        self.assertFalse(ms.called)

    def test_post_restart_full_command_retries_and_readback(self):
        cmds = []

        def fake_ssh_ok(cmd, timeout=150):
            cmds.append(cmd)
            return True, "FLAGS_OK\nMSG=1\nCAM=1\nPOST_OK\n", ""

        with mock.patch.object(restore.mcu_mod, "ssh_ok", side_effect=fake_ssh_ok):
            r = restore._restore_post_restart(True, True, True)
        self.assertTrue(r["ok"], r)
        c = cmds[0]
        self.assertIn(mcu_mod.FLAG, c)
        self.assertIn(mcu_mod.FLAG_PHOTO, c)
        self.assertIn("chown tesla:tesla", c)
        self.assertIn("chown tesla:tesla %s %s 2>/dev/null || true" % (mcu_mod.FLAG, mcu_mod.FLAG_PHOTO), c)
        self.assertIn("chmod 770", c)
        self.assertIn("|| true", c)
        self.assertIn("FEATURE_CamViewerServiceEnabled true", c)
        self.assertIn("GUI_CamViewerServiceEnabled true", c)
        self.assertIn("%s true" % mcu_mod.CAM_DV, c)
        self.assertIn("/usr/local/bin/ldvs", c)
        self.assertNotIn("/usr/local/bin/lv ", c)
        self.assertIn("-lt 5", c)
        self.assertIn("-lt 10", c)
        self.assertIn("CAM=$c", c)
        self.assertIn("echo POST_OK", c)
        self.assertEqual(r["steps"][0]["step"], "刷新摄像头标志/开关（含重试与回读）")

    def test_post_restart_reports_failed_readback(self):
        with mock.patch.object(restore.mcu_mod, "ssh_ok",
                               return_value=(True, "FLAGS_OK\nMSG=1\nCAM=0\nPOST_OK\n", "")):
            r = restore._restore_post_restart(True, True, False)
        self.assertFalse(r["ok"])
        self.assertIn("CAM_DV", r["msg"])
        self.assertIn("未通过", r["steps"][0]["detail"])

    def test_post_restart_flags_failure_reported(self):
        with mock.patch.object(restore.mcu_mod, "ssh_ok",
                               return_value=(True, "POST_OK\n", "")):
            r = restore._restore_post_restart(True, False, False)
        self.assertFalse(r["ok"])
        self.assertIn("标志文件", r["steps"][0]["detail"])

    def test_post_restart_noop(self):
        with mock.patch.object(restore.mcu_mod, "ssh_ok") as ms:
            r = restore._restore_post_restart(False, False, False)
        self.assertTrue(r["ok"])
        self.assertFalse(ms.called)


class TestRestoreDynamicServices(unittest.TestCase):
    def _base(self, state, custom=None):
        return [
            mock.patch.object(restore.trs_state, "get", return_value=state),
            mock.patch.object(restore.mcu_mod, "tunnel_up", return_value=True),
            mock.patch.object(restore.mcu_mod, "legacy_cleanup", return_value=_legacy_ok()),
            mock.patch.object(restore, "_detect_custom", return_value=custom or {}),
        ]

    def _run(self, ctxs, fn):
        from contextlib import ExitStack
        with ExitStack() as st:
            for c in ctxs:
                st.enter_context(c)
            return fn()

    def test_noelon_runs_after_live_area(self):
        called = []
        ctxs = self._base({"live": 1, "groups": ["noelon"]}) + [
            mock.patch.object(restore, "_live", side_effect=lambda **kw: (
                called.append("live") or {"ok": True, "msg": "ok",
                                          "services": ["hermes-livestream"]})),
            mock.patch.object(restore.car_patch, "apply_noelon", side_effect=lambda: (
                called.append("noelon") or {"ok": True, "msg": "ok"})),
            mock.patch.object(restore, "_restart_services_once", return_value={"ok": True, "msg": "ok"}),
            mock.patch.object(restore, "_restore_post_restart", return_value={"ok": True, "msg": "ok"}),
        ]
        res = self._run(ctxs, restore.restore)
        self.assertTrue(res["ok"], res)
        self.assertEqual(called, ["live", "noelon"])

    def test_all_skipped_group_does_not_trigger_restart(self):
        def fake_apply(gid, **kw):
            return {"ok": False, "all_skipped": True, "msg": "全部安全跳过", "skipped": []}

        restarts = []
        ctxs = self._base({"groups": ["summon"]}) + [
            mock.patch.object(restore.car_patch, "apply_lib", side_effect=fake_apply),
            mock.patch.object(restore, "_restart_services_once",
                              side_effect=lambda svcs: (restarts.append(set(svcs))
                                                        or {"ok": True, "msg": "ok"})),
        ]
        res = self._run(ctxs, restore.restore)
        self.assertTrue(res["ok"], res)
        self.assertEqual(restarts, [])
        self.assertFalse(any("统一重启" in s["step"] for s in res["steps"]))

    def test_restart_services_collected_dynamically_from_successful_modules(self):
        restarts = []

        def fake_apply(gid, **kw):
            if gid == "vent":
                return {"ok": True, "msg": "ok", "services": ["qtcar"]}
            return {"ok": True, "msg": "ok", "services": []}

        ctxs = self._base({"groups": ["vent", "otahide"]}) + [
            mock.patch.object(restore.car_patch, "apply_lib", side_effect=fake_apply),
            mock.patch.object(restore, "_restart_services_once",
                              side_effect=lambda svcs: (restarts.append(set(svcs))
                                                        or {"ok": True, "msg": "restarted"})),
        ]
        res = self._run(ctxs, restore.restore)
        self.assertTrue(res["ok"], res)
        self.assertEqual(restarts, [{"qtcar"}])

    def test_live_only_restarts_hermes_and_refreshes_post(self):
        restarts = []
        posts = []
        ctxs = self._base({"live": 1}) + [
            mock.patch.object(restore, "_live", return_value={
                "ok": True, "msg": "ok", "services": ["hermes-livestream"]}),
            mock.patch.object(restore, "_restart_services_once",
                              side_effect=lambda svcs: (restarts.append(set(svcs))
                                                        or {"ok": True, "msg": "ok"})),
            mock.patch.object(restore, "_restore_post_restart",
                              side_effect=lambda *a: (posts.append(a)
                                                      or {"ok": True, "msg": "ok"})),
        ]
        res = self._run(ctxs, restore.restore)
        self.assertTrue(res["ok"], res)
        self.assertEqual(restarts, [{"hermes-livestream"}])
        self.assertEqual(posts, [(False, True, False)])

    def test_restore_reruns_post_restart_after_model_register_restart(self):
        events = []

        def fake_mcu(**kw):
            events.append(("mcu", kw))
            return {"ok": True, "msg": "ok",
                    "services": ["qtcar-carserver", "qtcar", "hermes-livestream"]}

        def fake_post(*a):
            events.append(("post", a))
            return {"ok": True, "msg": "ok"}

        def fake_model():
            events.append(("model",))
            return {"ok": True, "msg": "model ok", "warnings": ["warn-model"],
                    "qtcar_restarted": True}

        ctxs = self._base({"mcu": 1}, {"model": True}) + [
            mock.patch.object(restore.mcu_mod, "apply", side_effect=fake_mcu),
            mock.patch.object(restore.mcu_mod, "apply_gui",
                              return_value=([], [], True)),
            mock.patch.object(restore.mcu_mod, "apply_live", return_value=([], True)),
            mock.patch.object(restore.mcu_mod, "apply_webcam_full",
                              return_value={"ok": True, "msg": "ok", "services": []}),
            mock.patch.object(restore.mcu_mod, "apply_noflash",
                              return_value={"ok": True, "msg": "ok", "services": []}),
            mock.patch.object(restore, "_restart_services_once",
                              side_effect=lambda svcs: (events.append(("restart", sorted(svcs)))
                                                        or {"ok": True, "msg": "ok"})),
            mock.patch.object(restore, "_restore_post_restart", side_effect=fake_post),
            mock.patch.object(restore, "_restore_model", side_effect=fake_model),
        ]
        res = self._run(ctxs, restore.restore)
        self.assertTrue(res["ok"], res)
        post_steps = [s["step"] for s in res["steps"] if "刷新摄像头标志/开关" in s["step"]]
        self.assertEqual(len(post_steps), 2, post_steps)
        self.assertIn("模型注册重启 QtCar 后", post_steps[1])
        self.assertIn("warn-model", res["warnings"])
        kinds = [e[0] for e in events]
        self.assertLess(kinds.index("restart"), kinds.index("post"))
        self.assertLess(kinds.index("model"), len(kinds) - 1)
        self.assertEqual(kinds[-1], "post")

    def test_restore_cleans_legacy_dir_and_reports_failure(self):
        for ok in (True, False):
            ctxs = [
                mock.patch.object(restore.trs_state, "get", return_value={}),
                mock.patch.object(restore.mcu_mod, "tunnel_up", return_value=True),
                mock.patch.object(restore.mcu_mod, "legacy_cleanup", return_value={
                    "ok": ok, "skipped": False, "mounts": ([("a", "b")] if not ok else []),
                    "removed": ok, "detail": ("已删除" if ok else "旧路径挂载未清干净")}),
                mock.patch.object(restore, "_detect_custom", return_value={"tailscale": True}),
                mock.patch.object(restore, "_restore_tailscale",
                                  return_value={"ok": True, "msg": "ok"}),
            ]
            res = self._run(ctxs, restore.restore)
            steps = [s for s in res["steps"] if s["step"] == "清理旧路径 /var/car-menu"]
            self.assertEqual(len(steps), 1, res["steps"])
            self.assertEqual(steps[0]["ok"], ok)
            self.assertEqual(res["ok"], ok)


class TestRestoreModelBranches(unittest.TestCase):
    def _status(self, **kw):
        d = {"ok": True, "installed": True, "helper": True, "running": False,
             "registered": False, "fullscreen_state": True, "fullscreen_runtime": False,
             "fullscreen_kind": "opens", "msg": "status"}
        d.update(kw)
        return d

    def test_missing_helper_runs_register_start_and_skips_fullscreen_with_warning(self):
        st = {"registered": False, "running": False}
        calls = []

        def status():
            return self._status(registered=st["registered"], running=st["running"],
                                helper=False, fullscreen_state=True)

        def do_register():
            calls.append("register")
            st["registered"] = True
            return {"ok": True, "msg": "registered", "steps": []}

        def do_start():
            calls.append("start")
            st["running"] = True
            return {"ok": True, "msg": "started", "steps": []}

        with mock.patch.object(restore, "_wait_qtcar_ready", return_value=(True, "QTCAR_READY")), \
                mock.patch.object(model_manager, "_status_dict", side_effect=status), \
                mock.patch.object(model_manager, "action_register", side_effect=do_register), \
                mock.patch.object(model_manager, "action_start", side_effect=do_start), \
                mock.patch.object(model_manager, "action_fullscreen") as mfs:
            r = restore._restore_model()
        self.assertTrue(r["ok"], r)
        self.assertEqual(calls, ["register", "start"])
        self.assertFalse(mfs.called)
        self.assertTrue(r["qtcar_restarted"])
        self.assertTrue(any("mcu2ctl" in w for w in r["warnings"]), r["warnings"])
        self.assertIn("缺少 mcu2ctl", r["msg"])

    def test_missing_helper_without_fullscreen_flag_ok(self):
        with mock.patch.object(restore, "_wait_qtcar_ready", return_value=(True, "QTCAR_READY")), \
                mock.patch.object(model_manager, "_status_dict",
                                  return_value=self._status(helper=False, registered=True,
                                                            running=True, fullscreen_state=False,
                                                            fullscreen_kind="unknown")), \
                mock.patch.object(model_manager, "action_register") as mreg, \
                mock.patch.object(model_manager, "action_start") as mstart, \
                mock.patch.object(model_manager, "action_fullscreen") as mfs:
            r = restore._restore_model()
        self.assertTrue(r["ok"], r)
        self.assertFalse(mreg.called or mstart.called or mfs.called)
        self.assertFalse(r["qtcar_restarted"])
        self.assertFalse(r["warnings"])

    def test_unsupported_fullscreen_skipped_ok(self):
        with mock.patch.object(restore, "_wait_qtcar_ready", return_value=(True, "QTCAR_READY")), \
                mock.patch.object(model_manager, "_status_dict",
                                  return_value=self._status(registered=True, running=True,
                                                            fullscreen_state=True,
                                                            fullscreen_kind="unsupported")), \
                mock.patch.object(model_manager, "action_fullscreen") as mfs:
            r = restore._restore_model()
        self.assertTrue(r["ok"], r)
        self.assertFalse(mfs.called)
        self.assertIn("不支持全屏 UI", r["msg"])

    def test_register_failure_aborts(self):
        with mock.patch.object(restore, "_wait_qtcar_ready", return_value=(True, "QTCAR_READY")), \
                mock.patch.object(model_manager, "_status_dict",
                                  return_value=self._status()), \
                mock.patch.object(model_manager, "action_register",
                                  return_value={"ok": False, "msg": "boom", "steps": []}), \
                mock.patch.object(model_manager, "action_start") as mstart:
            r = restore._restore_model()
        self.assertFalse(r["ok"])
        self.assertIn("注册", r["msg"])
        self.assertFalse(mstart.called)
        self.assertFalse(r["qtcar_restarted"])

    def test_start_failure_aborts(self):
        with mock.patch.object(restore, "_wait_qtcar_ready", return_value=(True, "QTCAR_READY")), \
                mock.patch.object(model_manager, "_status_dict",
                                  return_value=self._status(registered=True, running=False)), \
                mock.patch.object(model_manager, "action_start",
                                  return_value={"ok": False, "msg": "start boom", "steps": []}), \
                mock.patch.object(model_manager, "action_fullscreen") as mfs:
            r = restore._restore_model()
        self.assertFalse(r["ok"])
        self.assertIn("启动", r["msg"])
        self.assertFalse(mfs.called)

    def test_fullscreen_failure_aborts(self):
        with mock.patch.object(restore, "_wait_qtcar_ready", return_value=(True, "QTCAR_READY")), \
                mock.patch.object(model_manager, "_status_dict",
                                  return_value=self._status(registered=True, running=True)), \
                mock.patch.object(model_manager, "action_fullscreen",
                                  return_value={"ok": False, "msg": "fs boom", "steps": []}):
            r = restore._restore_model()
        self.assertFalse(r["ok"])
        self.assertIn("全屏 UI 失败", r["msg"])

    def test_status_error_aborts(self):
        with mock.patch.object(restore, "_wait_qtcar_ready", return_value=(True, "QTCAR_READY")), \
                mock.patch.object(model_manager, "_status_dict",
                                  return_value={"ok": False, "msg": "tunnel down"}):
            r = restore._restore_model()
        self.assertFalse(r["ok"])
        self.assertIn("读取车辆模型状态失败", r["msg"])

    def test_not_installed_aborts(self):
        with mock.patch.object(restore, "_wait_qtcar_ready", return_value=(True, "QTCAR_READY")), \
                mock.patch.object(model_manager, "_status_dict",
                                  return_value=self._status(installed=False)):
            r = restore._restore_model()
        self.assertFalse(r["ok"])
        self.assertIn("未检测到已安装", r["msg"])


class TestRestoreTailscaleAndWait(unittest.TestCase):
    def test_tailscale_idempotent_and_checks_mount_errors(self):
        cmds = []

        def fake_ssh(cmd, timeout=80):
            cmds.append(cmd)
            return 0, "TK_OK pid=42 already=1 cgroup=2:memory:/system\n", ""

        with mock.patch.object(restore.mcu_mod, "ssh", side_effect=fake_ssh):
            r = restore._restore_tailscale()
        self.assertTrue(r["ok"], r)
        self.assertIn("已在运行", r["msg"])
        self.assertTrue(any(s["step"].startswith("关闭 xpin") for s in r["steps"]))
        self.assertEqual(len(cmds), 2)  # xpin_off + 主体
        body = cmds[1]
        self.assertIn("ALREADY=1", body)
        self.assertIn("TK_MOUNT_FAIL", body)
        self.assertIn("TK_REMOUNT_FAIL", body)
        self.assertNotIn('mount --bind "$TS" /tmp/tailscale-kit 2>/dev/null || true', body)
        # pid 存活检查在调用 start-tailscaled.sh 之前
        self.assertLess(body.index('kill -0 "$P"'), body.index("start-tailscaled.sh"))

    def test_tailscale_mount_failure_reported(self):
        with mock.patch.object(restore.mcu_mod, "ssh",
                               side_effect=[(0, "0\n", ""), (3, "TK_MOUNT_FAIL\n", "")]):
            r = restore._restore_tailscale()
        self.assertFalse(r["ok"])
        self.assertIn("bind-mount", r["msg"])

    def test_tailscale_remount_failure_reported(self):
        with mock.patch.object(restore.mcu_mod, "ssh",
                               side_effect=[(0, "0\n", ""), (3, "TK_REMOUNT_FAIL\n", "")]):
            r = restore._restore_tailscale()
        self.assertFalse(r["ok"])
        self.assertIn("remount", r["msg"])

    def test_tailscale_xpin_failure_reported(self):
        with mock.patch.object(restore.mcu_mod, "ssh", return_value=(1, "", "denied")):
            r = restore._restore_tailscale()
        self.assertFalse(r["ok"])
        self.assertIn("关闭 xpin 失败", r["msg"])

    def test_wait_qtcar_ready_command_has_fallbacks(self):
        cmds = []
        kwargs = []

        def fake_ssh(cmd, timeout=90):
            cmds.append(cmd)
            kwargs.append(timeout)
            return 0, "QTCAR_READY pid=123\n", ""

        with mock.patch.object(restore.mcu_mod, "ssh", side_effect=fake_ssh):
            ok, det = restore._wait_qtcar_ready(5)
        self.assertTrue(ok)
        self.assertIn("QTCAR_READY", det)
        c = cmds[0]
        self.assertIn("command -v xwininfo", c)
        self.assertIn("timeout -t 1", c)
        self.assertIn("HAVE_X", c)
        self.assertIn("/tmp/.X11-unix/X0", c)
        self.assertIn("date +%s", c)   # Python 格式串正确还原为 date +%s
        self.assertNotIn("%%", c)
        self.assertEqual(kwargs[0], 25)

    def test_wait_qtcar_ready_timeout(self):
        with mock.patch.object(restore.mcu_mod, "ssh", return_value=(1, "QTCAR_TIMEOUT\n", "")):
            ok, det = restore._wait_qtcar_ready(2)
        self.assertFalse(ok)
        self.assertIn("QTCAR_TIMEOUT", det)


class TestSrStep2b(unittest.TestCase):
    def _st(self, lib_sha, zip_sha, lib_size=2288504, zip_size=125466891):
        return {"SZ": str(lib_size), "SZ2": str(zip_size),
                "SH1": lib_sha, "SH2": zip_sha, "MTA": "0", "MTB": "0",
                "SV": "run: apviz: (pid 1) 1s", "XP": "0"}, ""

    def _apply_ctx(self, clear_ret, ssh_cmds, ssh_resp):
        prof = SR.PROFILE_ORIG
        st = self._st(prof["orig_lib"], prof["orig_zip"])

        def fake_ssh_ok(cmd, timeout=90):
            ssh_cmds.append(cmd)
            return ssh_resp(cmd)

        return [
            mock.patch.object(SR, "tunnel_up", return_value=True),
            mock.patch.object(SR, "_stat_raw", return_value=st),
            mock.patch.object(SR, "_clear_layers", return_value=clear_ret),
            mock.patch.object(SR, "_read", return_value=(b"\x7fELF" + b"\x00" * 8188, "")),
            mock.patch.object(SR, "_elf_writes", return_value=[]),
            mock.patch.object(SR, "_zip_plan", return_value=([], [], "")),
            mock.patch.object(SR, "ssh_ok", side_effect=fake_ssh_ok),
            mock.patch.object(SR.mcu_mod, "ssh_ok", side_effect=fake_ssh_ok),
        ]

    def _run(self, ctxs, fn):
        from contextlib import ExitStack
        with ExitStack() as st:
            for c in ctxs:
                st.enter_context(c)
            return fn()

    def test_step_2b_aborts_when_old_layers_remain(self):
        cmds = []
        prof = SR.PROFILE_ORIG
        ctxs = self._apply_ctx((2, prof["orig_lib"], prof["orig_zip"], ""),
                               cmds, lambda c: (True, "ok\n", ""))
        r = self._run(ctxs, lambda: SR.apply(do_restart=False, side=0))
        self.assertFalse(r["ok"])
        self.assertIn("仍有 2 层未清", r["msg"])
        self.assertFalse(any(("rm -f" in c and SR.CA in c) for c in cmds), cmds)

    def test_step_2b_cleans_old_copies_but_checks_cleaned_marker(self):
        cmds = []
        prof = SR.PROFILE_ORIG

        def resp(cmd):
            if "rm -f" in cmd and SR.CA in cmd:
                # ok=True 但没有 CLEANED 标记：必须按失败处理
                return True, "nope\n", ""
            return True, "ok\n", ""

        ctxs = self._apply_ctx((0, prof["orig_lib"], prof["orig_zip"], ""), cmds, resp)
        r = self._run(ctxs, lambda: SR.apply(do_restart=False, side=0))
        self.assertFalse(r["ok"])
        self.assertIn("清理旧 SR 副本失败", r["msg"])
        self.assertTrue(any(s["step"] == "清理旧副本" and not s["ok"] for s in r["steps"]))

    def test_step_2b_cleans_legacy_dir_before_old_copies(self):
        cmds = []
        prof = SR.PROFILE_ORIG

        def resp(cmd):
            if "__MI0__" in cmd:
                return True, "__MI0__\n" + MI_LEGACY_ROOT + "__MI0E__\nLD 1\n", ""
            if "__MI1__" in cmd:
                # 卸载失败：旧挂载仍在
                return True, "__MI1__\n" + MI_LEGACY_ROOT + "__MI1E__\nLD 1\n", ""
            return True, "ok\n", ""

        ctxs = self._apply_ctx((0, prof["orig_lib"], prof["orig_zip"], ""), cmds, resp)
        r = self._run(ctxs, lambda: SR.apply(do_restart=False, side=0))
        self.assertFalse(r["ok"])
        self.assertIn("旧路径 /var/car-menu 清理失败", r["msg"])
        self.assertFalse(any(("rm -f" in c and SR.CA in c) for c in cmds), cmds)

    def test_step_2b_succeeds_then_continues_to_clone(self):
        cmds = []
        prof = SR.PROFILE_ORIG

        def resp(cmd):
            if "rm -f" in cmd and SR.CA in cmd:
                return True, "CLEANED\n", ""
            if "__MI0__" in cmd:
                return True, "__MI0__\n" + MI_ROOT + "__MI0E__\nLD 0\n", ""
            if "echo COPIED" in cmd:
                return False, "", "clone stopped for test"
            return True, "ok\n", ""

        ctxs = self._apply_ctx((0, prof["orig_lib"], prof["orig_zip"], ""), cmds, resp)
        r = self._run(ctxs, lambda: SR.apply(do_restart=False, side=0))
        self.assertFalse(r["ok"])
        self.assertIn("在车机上复制副本失败", r["msg"])
        steps = {s["step"]: s for s in r["steps"]}
        self.assertTrue(steps["清理旧路径 /var/car-menu"]["ok"])
        self.assertTrue(steps["清理旧副本"]["ok"])
        rm_cmd = next(c for c in cmds if "rm -f" in c and SR.CA in c)
        for f in (SR.CA, SR.CZ, SR.NA, SR.NZ):
            self.assertIn(f, rm_cmd)
        leg_i = next(i for i, c in enumerate(cmds)
                     if "__MI0__" in c and "/proc/self/mountinfo" in c)
        rm_i = cmds.index(rm_cmd)
        clone_i = next(i for i, c in enumerate(cmds) if "echo COPIED" in c)
        self.assertLess(leg_i, rm_i)
        self.assertLess(rm_i, clone_i)

    def _mount_ctx(self, mount_resp, cmds, restart_calls):
        prof = SR.PROFILE_ORIG
        st = self._st(prof["orig_lib"], prof["orig_zip"])

        def fake_ssh_ok(cmd, timeout=90):
            cmds.append(cmd)
            if "__MI0__" in cmd:
                return True, "__MI0__\n" + MI_ROOT + "__MI0E__\nLD 0\n", ""
            if "rm -f" in cmd and SR.CA in cmd:
                return True, "CLEANED\n", ""
            if "echo COPIED" in cmd:
                return True, "COPIED\n", ""
            if "echo N " in cmd:
                return True, "N %d %d\n" % (prof["lib_new_size"], prof["zip_new_size"]), ""
            if "echo MOVED" in cmd:
                return True, "MOVED\n", ""
            if "echo MOUNTED" in cmd:
                return True, mount_resp, ""
            return True, "ok\n", ""

        def fake_svc_restart(wait=6):
            restart_calls.append(wait)
            return True, "run: apviz"

        return [
            mock.patch.object(SR, "tunnel_up", return_value=True),
            mock.patch.object(SR, "_stat_raw", return_value=st),
            mock.patch.object(SR, "_clear_layers",
                              return_value=(0, prof["orig_lib"], prof["orig_zip"], "")),
            mock.patch.object(SR, "_read", return_value=(b"\x7fELF" + b"\x00" * 8188, "")),
            mock.patch.object(SR, "_elf_writes", return_value=[]),
            mock.patch.object(SR, "_zip_plan", return_value=([], [], "")),
            mock.patch.object(SR, "_run_dd", return_value=(True, "ok")),
            mock.patch.object(SR, "_keycheck", return_value=(True, ["x"])),
            mock.patch.object(SR, "_svc_restart", side_effect=fake_svc_restart),
            mock.patch.object(SR, "ssh_ok", side_effect=fake_ssh_ok),
            mock.patch.object(SR.mcu_mod, "ssh_ok", side_effect=fake_ssh_ok),
        ]

    def test_mount_step_rolls_back_lib_on_zip_or_remount_failure(self):
        for resp in ("ZIP_MOUNT_FAIL\n", "REMOUNT_FAIL\n"):
            cmds, restart_calls = [], []
            ctxs = self._mount_ctx(resp, cmds, restart_calls)
            r = self._run(ctxs, lambda: SR.apply(do_restart=False, side=0))
            self.assertFalse(r["ok"], r)
            self.assertIn("bind-mount 失败", r["msg"])
            self.assertTrue(restart_calls, "失败后必须把 apviz 拉回来")
            mnt = next(c for c in cmds if "echo MOUNTED" in c)
            # ZIP 挂载失败时已挂上的是 LIB，必须回滚 umount LIB（不是 ZIP）
            self.assertIn("else umount %s 2>/dev/null; echo ZIP_MOUNT_FAIL" % SR.LIB, mnt)
            self.assertIn("else umount %s 2>/dev/null; echo REMOUNT_FAIL" % SR.LIB, mnt)
            self.assertNotIn("else umount %s 2>/dev/null; echo ZIP_MOUNT_FAIL" % SR.ZIP, mnt)
            self.assertNotIn("umount %s 2>/dev/null; echo REMOUNT_FAIL" % SR.ZIP, mnt)


class TestUiAndParity(unittest.TestCase):
    def test_shared_scripts_byte_identical(self):
        for fn in ("mcu_mod.py", "car_patch.py", "restore.py", "sr_enhance.py",
                   "tesla_groups.py"):
            with open(os.path.join(MAC_DIR, fn), "rb") as fm, \
                    open(os.path.join(WIN_DIR, fn), "rb") as fw:
                self.assertEqual(fm.read(), fw.read(), fn)

    def test_copy_paths_migrated_to_home_partition(self):
        self.assertEqual(mcu_mod.CAR_MENU, "/home/tesla/car-menu")
        self.assertTrue(mcu_mod.GUI_COPY.startswith("/home/tesla/car-menu/"))
        self.assertTrue(mcu_mod.VAPI_COPY.startswith("/home/tesla/car-menu/"))
        self.assertTrue(mcu_mod.NOFLASH_OFF.startswith("/home/tesla/car-menu/"))
        self.assertTrue(car_patch.LAYOUT.startswith("/home/tesla/car-menu/"))
        self.assertTrue(car_patch.ODIN_W.startswith("/home/tesla/car-menu/"))
        self.assertEqual(SR.CM, "/home/tesla/car-menu")
        from tesla_groups import FILES
        for f in FILES.values():
            self.assertTrue(f["copy"].startswith("/home/tesla/car-menu/"), f)

    def test_ui_copy_path_text_updated(self):
        with open(os.path.join(ROOT, "win", "PageMcu.cs"), encoding="utf-8") as f:
            cs = f.read()
        self.assertIn("/home/tesla/car-menu/libGUI.patch", cs)
        self.assertNotIn("十组共用 /var/car-menu/libGUI.patch", cs)
        with open(os.path.join(MAC_DIR, "app", "RootSSH", "main.swift"),
                  encoding="utf-8") as f:
            sw = f.read()
        self.assertIn("/home/tesla/car-menu/libGUI.patch", sw)
        self.assertNotIn("十组共用 /var/car-menu/libGUI.patch", sw)

    def test_win_page_mcu_aligns_restore_ui(self):
        with open(os.path.join(ROOT, "win", "PageMcu.cs"), encoding="utf-8") as f:
            cs = f.read()
        self.assertIn('TryGetProperty("custom"', cs)
        self.assertIn("Tailscale", cs)
        self.assertIn("1200000", cs)
        self.assertIn("恢复自定义组件", cs)
        self.assertNotIn("PageModelManager.RefreshHook", cs)
        self.assertIn("补丁副本保留在 /home/tesla/car-menu", cs)
        self.assertNotIn("补丁副本在车机重启后失效", cs)

    def test_win_allplay_replaces_model_tab(self):
        with open(os.path.join(ROOT, "win", "MainForm.cs"), encoding="utf-8") as f:
            cs = f.read()
        self.assertNotIn("PageModelManager", cs)
        self.assertIn('Wrap("⑦ AllPlay", PageAllPlay.Build())', cs)
        self.assertEqual(cs.count("tabs.TabPages.Add("), 7)

    def test_swift_note_text_updated(self):
        with open(os.path.join(MAC_DIR, "app", "RootSSH", "main.swift"),
                  encoding="utf-8") as f:
            sw = f.read()
        self.assertIn("补丁副本保留在 /home/tesla/car-menu", sw)
        self.assertNotIn("补丁副本在车机重启后失效", sw)
        self.assertNotIn("await mmRefresh()", sw)


if __name__ == "__main__":
    unittest.main()
