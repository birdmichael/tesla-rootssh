#!/usr/bin/env python3
"""Unit tests covering B1-B5 and M2/M3/M6 merge fixes."""
import contextlib
import importlib.util
import os
import re
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MAC_DIR = os.path.join(ROOT, "mac")
WIN_DIR = os.path.join(ROOT, "win", "scripts")
if MAC_DIR not in sys.path:
    sys.path.insert(0, MAC_DIR)

import mcu_mod  # noqa: E402
import car_patch  # noqa: E402
import eap_mod  # noqa: E402
import car_config  # noqa: E402
import restore  # noqa: E402
import agent_server  # noqa: E402


def _load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestB1B2WebcamFull(unittest.TestCase):
    def test_apply_webcam_full_no_typeerror_no_xpin_and_abs_sdv(self):
        cmds = []

        def fake_ssh_ok(cmd, timeout=90):
            cmds.append(cmd)
            if "echo __NO_XPIN__" in cmd:
                return True, "__NO_XPIN__\n", ""
            if cmd.startswith("test -f "):
                return True, "ok\n", ""
            if "awk -v t=" in cmd and "{print 1}" in cmd:
                # _is_mounted -> BINPATH is mounted to trigger sv stop
                return True, ("1\n" if mcu_mod.BINPATH in cmd else ""), ""
            if "sv status " in cmd and "sv start" not in cmd and "sv restart" not in cmd:
                return True, "run: qtcar-carserver: (pid 123) 10s\n", ""
            if "sv stop " in cmd:
                return True, "stopped\n", ""
            if "mkdir -p /home/tesla/car-menu" in cmd:
                return True, "ok\n", ""
            if "awk -v t=" in cmd and '{print "m"}' in cmd:
                return True, "", ""
            if "mount --bind" in cmd:
                return True, "mounted\n", ""
            if "sv start " in cmd or "sv restart " in cmd:
                return True, "run: svc: (pid 200) 2s\n", ""
            if "remote_photobooth_enabled" in cmd:
                return True, "created\n", ""
            if "/usr/local/bin/sdv FEATURE_CamViewerServiceEnabled true" in cmd:
                return True, "sdv_ok\n", ""
            return True, "ok\n", ""

        patch_calls = []

        def fake_patch(copy, syms, skip_names=frozenset(), false_names=frozenset()):
            patch_calls.append((copy, len(cmds)))
            return {"ok": True, "written": [{"name": "x", "off": 0, "ok": True, "bytes": "b001c39090"}], "skipped": []}, None

        with mock.patch.object(mcu_mod, "tunnel_up", return_value=True), \
                mock.patch.object(mcu_mod, "ssh_ok", side_effect=fake_ssh_ok), \
                mock.patch.object(mcu_mod, "_patch_sym_entries", side_effect=fake_patch), \
                mock.patch.object(mcu_mod, "note_state"):
            res = mcu_mod.apply_webcam_full(do_restart=True)

        self.assertTrue(res["ok"], res)
        # B1: xpin tolerant（上游 xpin_off()：模块不存在时返回 __NO_XPIN__ 视为成功）
        self.assertTrue(any("else echo __NO_XPIN__" in c for c in cmds))
        # B1: absolute path /usr/local/bin/sdv with &&
        sdv_cmds = [c for c in cmds if "FEATURE_CamViewerServiceEnabled" in c]
        self.assertEqual(len(sdv_cmds), 1)
        self.assertIn("/usr/local/bin/sdv FEATURE_CamViewerServiceEnabled true && /usr/local/bin/sdv GUI_CamViewerServiceEnabled true && echo sdv_ok", sdv_cmds[0])
        # B2: QtCarServer chmod 755, shared libs chmod 644, and persistent copy synced to /home
        qcs_cp = [c for c in cmds if mcu_mod.BINPATH in c and mcu_mod.PATCHED in c and "chmod " in c]
        self.assertEqual(len(qcs_cp), 1)
        self.assertIn("chmod 755 " + mcu_mod.PATCHED, qcs_cp[0])
        qcs_persist = [c for c in cmds if mcu_mod.QCS_PERSIST in c and "chmod 755" in c]
        self.assertEqual(len(qcs_persist), 1)
        lib_cps = [c for c in cmds if (mcu_mod.GUI_COPY in c or mcu_mod.VAPI_COPY in c) and "chmod " in c]
        self.assertEqual(len(lib_cps), 2)
        for c in lib_cps:
            self.assertIn("chmod 644 ", c)
        # B2: sv stop qtcar-carserver happens BEFORE _patch_sym_entries(PATCHED)
        stop_idx = next(i for i, c in enumerate(cmds) if "sv stop qtcar-carserver" in c)
        qcs_patch_idx = next(idx for copy, idx in patch_calls if copy == mcu_mod.PATCHED)
        self.assertLess(stop_idx, qcs_patch_idx)
        # B2: sv start/restart runs after mount
        start_idx = next(i for i, c in enumerate(cmds) if "sv start qtcar-carserver" in c)
        self.assertGreater(start_idx, qcs_patch_idx)

    def test_apply_webcam_full_sdv_failure_reported(self):
        def fake_ssh_ok(cmd, timeout=90):
            if "echo __NO_XPIN__" in cmd:
                return True, "0\n", ""
            if cmd.startswith("test -f "):
                return False, "", "rc=1"
            if "remote_photobooth_enabled" in cmd:
                return True, "created\n", ""
            if "/usr/local/bin/sdv" in cmd:
                return False, "", "sdv not found"
            return True, "ok\n", ""

        with mock.patch.object(mcu_mod, "tunnel_up", return_value=True), \
                mock.patch.object(mcu_mod, "ssh_ok", side_effect=fake_ssh_ok), \
                mock.patch.object(mcu_mod, "note_state"):
            res = mcu_mod.apply_webcam_full(do_restart=True)
        self.assertFalse(res["ok"])
        sdv_step = [s for s in res["steps"] if "持久开关" in s["step"]][0]
        self.assertFalse(sdv_step["ok"])


class TestB3RevertMounts(unittest.TestCase):
    def test_revert_webcam_full_requires_tunnel(self):
        with mock.patch.object(mcu_mod, "tunnel_up", return_value=False):
            res = mcu_mod.revert_webcam_full()
        self.assertFalse(res["ok"])
        self.assertIn("隧道未连通", res["msg"])

    def test_revert_webcam_full_restarts_vapi_when_unused(self):
        cmds = []

        def fake_ssh_ok(cmd, timeout=90):
            cmds.append(cmd)
            return True, "ok\n", ""

        with mock.patch.object(mcu_mod, "tunnel_up", return_value=True), \
                mock.patch.object(mcu_mod, "_cv_patches_in_use", return_value=False), \
                mock.patch.object(mcu_mod, "_lib_in_use_by_groups", return_value=False), \
                mock.patch.object(mcu_mod, "_is_mounted", return_value=True), \
                mock.patch.object(mcu_mod, "_umount_all", return_value=(True, "left=0")), \
                mock.patch.object(mcu_mod, "ssh_ok", side_effect=fake_ssh_ok), \
                mock.patch.object(mcu_mod, "revert", return_value={"ok": True, "steps": []}), \
                mock.patch.object(mcu_mod, "note_state"):
            res = mcu_mod.revert_webcam_full()

        self.assertTrue(res["ok"], res)
        self.assertTrue(any("sv stop qtcar-vehicle" in c for c in cmds))
        self.assertTrue(any("rm -f " + mcu_mod.VAPI_COPY in c for c in cmds))
        self.assertTrue(any("sv start qtcar-vehicle" in c and "sv restart qtcar-vehicle" in c for c in cmds))

    def test_revert_webcam_full_preserves_vapi_when_b_uses_cv(self):
        cmds = []

        with mock.patch.object(mcu_mod, "tunnel_up", return_value=True), \
                mock.patch.object(mcu_mod, "_cv_patches_in_use", return_value=True), \
                mock.patch.object(mcu_mod, "_lib_in_use_by_groups", return_value=True), \
                mock.patch.object(mcu_mod, "_umount_all") as mock_umount, \
                mock.patch.object(mcu_mod, "ssh_ok", side_effect=lambda c, timeout=90: (cmds.append(c) or (True, "ok", ""))), \
                mock.patch.object(mcu_mod, "revert", return_value={"ok": True, "steps": []}), \
                mock.patch.object(mcu_mod, "note_state"):
            res = mcu_mod.revert_webcam_full()

        self.assertTrue(res["ok"], res)
        mock_umount.assert_not_called()
        self.assertFalse(any(mcu_mod.VAPI_COPY in c for c in cmds))
        self.assertTrue(any("保留 libQtCarVAPI 挂载" in s["step"] for s in res["steps"]))

    def test_car_patch_revert_lib_preserves_cg_cv_when_webcam_full_active(self):
        gid = "fsd"
        fake_d = {"bt": {f"{gid}_{i}": p["new"] for i, p in enumerate(car_patch.BY_ID[gid]["patches"])}}
        def fake_ssh(cmd, timeout=90):
            if "SERVICE_STABLE" in cmd:
                return True, "run: ok: (pid 1) 1s\nrun: ok: (pid 1) 2s\nSERVICE_STABLE\n", ""
            return True, "ok", ""

        with mock.patch.object(car_patch, "_probe", side_effect=[
                (fake_d, ""), ({"bt": {}}, ""), ({"bt": {}}, "")]), \
                mock.patch.object(car_patch, "ssh_ok", side_effect=fake_ssh), \
                mock.patch.object(car_patch, "_enabled_groups_state", return_value=set()), \
                mock.patch.object(car_patch.mcu_mod, "gui_guard_active", return_value=False), \
                mock.patch.object(car_patch.mcu_mod, "webcam_full_active", return_value=True), \
                mock.patch.object(car_patch.mcu_mod, "_umount_all") as mock_umount, \
                mock.patch.object(car_patch, "_note_group"):
            res = car_patch.revert_lib(gid)

        self.assertTrue(res["ok"], res)
        mock_umount.assert_not_called()
        kept = [s["step"] for s in res["steps"] if "保留" in s["step"]]
        self.assertTrue(any("CG" in k for k in kept))
        self.assertTrue(any("CV" in k for k in kept))

    def test_revert_gui_unmounts_residual_mount_without_guard_file(self):
        cmds = []

        def fake_ssh_ok(cmd, timeout=90):
            cmds.append(cmd)
            return True, "ok\n", ""

        with mock.patch.object(mcu_mod, "_gui_meta", return_value=None), \
                mock.patch.object(mcu_mod, "_is_mounted", return_value=True), \
                mock.patch.object(mcu_mod, "_cg_patches_in_use", return_value=False), \
                mock.patch.object(mcu_mod, "_umount_all", return_value=(True, "left=0")) as mock_umount, \
                mock.patch.object(mcu_mod, "ssh_ok", side_effect=fake_ssh_ok):
            steps = mcu_mod.revert_gui()

        mock_umount.assert_called_once_with(mcu_mod.GUI_LIB)
        self.assertTrue(any("sv stop qtcar" in c for c in cmds))
        self.assertTrue(any("rm -f " + mcu_mod.GUI_COPY in c for c in cmds))
        self.assertTrue(any("sv start qtcar" in c for c in cmds))
        self.assertTrue(all(s["ok"] for s in steps))


class TestB4EapAndFixip(unittest.TestCase):
    def test_eap_mod_no_bare_ldvs_and_keepalive_record_orig_guard(self):
        self.assertEqual(eap_mod.LDVS, "/usr/local/bin/ldvs")
        ka = eap_mod._keepalive_rendered()
        self.assertIn('LDVS="/usr/local/bin/ldvs"', ka)
        # Ensure no bare `ldvs` command remains in executable lines of keepalive
        for line in ka.splitlines():
            s = line.strip()
            if not s or s.startswith("#") or s.startswith("log "):
                continue
            self.assertIsNone(re.search(r'(?<![/$"\w])ldvs\b', s), f"bare ldvs in line: {s}")
        self.assertIn('[ -s "$TMP" ]', ka)

    def test_install_autostart_hook_inserts_before_exit0_and_roundtrips(self):
        with tempfile.TemporaryDirectory() as td:
            fixip = os.path.join(td, "fixip.sh")
            orig_content = "#!/bin/sh\necho hi\nif true; then exit 0; fi\necho tail\nexit 0\n"
            with open(fixip, "w", encoding="utf-8") as f:
                f.write(orig_content)

            def run_local(cmd, timeout=30):
                # Redirect /tmp/eap.hook.tmp and /tmp/fixip.sh.tmp into temp dir
                c = cmd.replace("/tmp/eap.hook.tmp", os.path.join(td, "hook.tmp"))
                c = c.replace("/tmp/fixip.sh.tmp", os.path.join(td, "fixip.tmp"))
                p = subprocess.run(["/bin/sh", "-c", c], capture_output=True, text=True)
                return p.returncode == 0, p.stdout, p.stderr

            with mock.patch.object(eap_mod, "FIXIP", fixip), \
                    mock.patch.object(eap_mod, "ssh_ok", side_effect=run_local):
                ok1, out1 = eap_mod._install_autostart_hook()
                self.assertTrue(ok1, out1)
                self.assertEqual(out1, "inserted")
                with open(fixip, encoding="utf-8") as f:
                    after = f.read()
                self.assertIn(eap_mod.HOOK_BEGIN, after)
                self.assertIn(eap_mod.HOOK_END, after)
                self.assertLess(after.index(eap_mod.HOOK_END), after.rindex("exit 0"))
                self.assertTrue(after.rstrip().endswith("exit 0"))

                # Idempotent second install
                ok2, out2 = eap_mod._install_autostart_hook()
                self.assertTrue(ok2)
                self.assertEqual(out2, "already")

                # Remove restores original content
                okr, outr = eap_mod._remove_autostart_hook()
                self.assertTrue(okr, outr)
                with open(fixip, encoding="utf-8") as f:
                    restored = f.read()
                self.assertEqual(restored, orig_content)

    def test_install_autostart_hook_appends_when_no_exit0(self):
        with tempfile.TemporaryDirectory() as td:
            fixip = os.path.join(td, "fixip.sh")
            with open(fixip, "w", encoding="utf-8") as f:
                f.write("#!/bin/sh\necho no_exit\n")

            def run_local(cmd, timeout=30):
                c = cmd.replace("/tmp/eap.hook.tmp", os.path.join(td, "hook.tmp"))
                c = c.replace("/tmp/fixip.sh.tmp", os.path.join(td, "fixip.tmp"))
                p = subprocess.run(["/bin/sh", "-c", c], capture_output=True, text=True)
                return p.returncode == 0, p.stdout, p.stderr

            with mock.patch.object(eap_mod, "FIXIP", fixip), \
                    mock.patch.object(eap_mod, "ssh_ok", side_effect=run_local):
                ok, out = eap_mod._install_autostart_hook()
                self.assertTrue(ok, out)
                with open(fixip, encoding="utf-8") as f:
                    after = f.read()
                self.assertIn("echo no_exit", after)
                self.assertIn(eap_mod.HOOK_BEGIN, after)

    def test_fixip_templates_trailing_newline_and_minus_f(self):
        for p in (os.path.join(MAC_DIR, "fixip.template.sh"),
                  os.path.join(WIN_DIR, "fixip.template.sh")):
            with open(p, "rb") as f:
                raw = f.read()
            self.assertTrue(raw.endswith(b"\n"), p)
            txt = raw.decode("utf-8")
            self.assertIn("[ -f /home/tailscale-kit/bin/tailscaled ]", txt)
            self.assertNotIn("[ -x /home/tailscale-kit/bin/tailscaled ]", txt)


class TestB5ParityAndBoolSame(unittest.TestCase):
    def test_mac_win_scripts_parity(self):
        for fname in ("mcu_mod.py", "car_patch.py", "eap_mod.py", "tesla_groups.py",
                      "fixip.template.sh", "restore.py", "agent_server.py"):
            with open(os.path.join(MAC_DIR, fname), "rb") as fm, \
                    open(os.path.join(WIN_DIR, fname), "rb") as fw:
                self.assertEqual(fm.read(), fw.read(), f"mismatch in {fname}")

    def test_car_config_parse_ldvs_and_bool_same_both_platforms(self):
        win_cc = _load_module("win_car_config", os.path.join(WIN_DIR, "car_config.py"))
        sample = "Name,Value\nVAPI_autopilot,Enhanced\nFEATURE_foo,true\nLEGACY_key=42\n"
        for mod in (car_config, win_cc):
            parsed = mod.parse_ldvs(sample)
            self.assertEqual(parsed["VAPI_autopilot"], "Enhanced")
            self.assertEqual(parsed["FEATURE_foo"], "true")
            self.assertEqual(parsed["LEGACY_key"], "42")
            self.assertNotIn("Name", parsed)
            # Bool comparisons
            self.assertTrue(mod._bool_same("true", "1"))
            self.assertTrue(mod._bool_same("false", "0"))
            self.assertFalse(mod._bool_same("true", "false"))
            # Non-bool comparisons must NOT false-positive
            self.assertFalse(mod._bool_same("2", "3"))
            self.assertFalse(mod._bool_same("Basic", "Enhanced"))
            self.assertFalse(mod._bool_same("", "false"))
            self.assertFalse(mod._bool_same("1", "2"))
            self.assertTrue(mod._bool_same("Enhanced", "Enhanced"))
            self.assertTrue(mod._bool_same("2", "2"))


class TestM2M3M6Fixes(unittest.TestCase):
    def test_restore_skips_duplicate_live_and_warns_noelon_conflict(self):
        called = []
        fake_state = {"mcu": 1, "live": 1, "groups": ["noelon"]}
        restarted = []
        with mock.patch.object(restore.trs_state, "get", return_value=fake_state), \
                mock.patch.object(restore.mcu_mod, "tunnel_up", return_value=True), \
                mock.patch.object(restore.mcu_mod, "legacy_cleanup",
                                  return_value={"ok": True, "skipped": True, "mounts": [],
                                                "removed": False, "detail": ""}), \
                mock.patch.object(restore, "_detect_custom", return_value={}), \
                mock.patch.object(restore.mcu_mod, "apply", side_effect=lambda **kw: (called.append("mcu") or {
                    "ok": True, "msg": "ok",
                    "services": ["qtcar-carserver", "qtcar", "hermes-livestream"]})), \
                mock.patch.object(restore, "_live", side_effect=lambda **kw: (called.append("live") or {"ok": True, "msg": "ok"})), \
                mock.patch.object(restore.car_patch, "apply_noelon", side_effect=lambda: (called.append("noelon") or {"ok": True, "msg": "ok"})), \
                mock.patch.object(restore, "_restart_services_once", side_effect=lambda svcs: (restarted.append(set(svcs)) or {"ok": True, "msg": "ok"})), \
                mock.patch.object(restore, "_restore_post_restart", return_value={"ok": True, "msg": "ok"}):
            res = restore.restore()

        # noelon 必须在 A 区（mcu/live）之后：先跑会污染 /tmp/hl_run.orig 备份
        self.assertEqual(called, ["mcu", "noelon"])
        self.assertEqual(restarted, [{"qtcar-carserver", "qtcar", "hermes-livestream"}])
        self.assertTrue(res["ok"])
        self.assertTrue(res.get("warnings"))
        self.assertIn("冲突提示", res["msg"])

    def _sym_lay(self):
        return {
            "segs": [(0x1000, 0x0, 0x2000)],
            "secs": {
                ".dynstr": {"off": 100, "size": 200},
                ".dynsym": {"off": 400, "size": 48},
            },
        }

    def test_sym_off_pulls_dynsym_base64_once_and_indexes_locally(self):
        import base64
        import struct
        mcu_mod._DYN_CACHE.clear()
        rec = struct.pack("<IBBHQQ", 5, 0, 0, 1, 0x1020, 16)
        blob = rec + b"\x00" * 24
        cmds = []

        def fake_ssh_ok(cmd, timeout=90):
            cmds.append(cmd)
            if "base64" in cmd:
                return True, base64.b64encode(blob).decode(), ""
            return True, "0\n", ""

        with mock.patch.object(mcu_mod, "_sym_stname", return_value=(5, None)), \
                mock.patch.object(mcu_mod, "ssh_ok", side_effect=fake_ssh_ok), \
                mock.patch.object(mcu_mod, "_rd", return_value=b"\x55\x48\x89\xe5\x90\x90"):
            r, err = mcu_mod._sym_off("/fake", self._sym_lay(), "_Z3foov")
            r2, err2 = mcu_mod._sym_off("/fake", self._sym_lay(), "_Z3foov")

        self.assertIsNone(err)
        self.assertEqual(r["off"], 0x20)
        self.assertIsNone(err2)
        self.assertEqual(r2["off"], 0x20)
        # .dynsym 只拉一次（base64），第二个符号走本地索引（_DYN_CACHE）
        pulls = [c for c in cmds if "base64" in c]
        self.assertEqual(len(pulls), 1, cmds)
        self.assertIn("tail -c +401 /fake", pulls[0])
        self.assertIn("head -c 48", pulls[0])
        self.assertFalse(any("dd if=" in c for c in cmds))
        mcu_mod._DYN_CACHE.clear()

    def test_sym_off_fallback_uses_tail_head_not_dd(self):
        import struct
        mcu_mod._DYN_CACHE.clear()
        rec = struct.pack("<IBBHQQ", 5, 0, 0, 1, 0x1020, 16)
        cmds = []

        def fake_ssh_ok(cmd, timeout=90):
            cmds.append(cmd)
            if "base64" in cmd:
                return False, "", "timeout"
            return True, "0\n", ""

        with mock.patch.object(mcu_mod, "_sym_stname", return_value=(5, None)), \
                mock.patch.object(mcu_mod, "ssh_ok", side_effect=fake_ssh_ok), \
                mock.patch.object(mcu_mod, "_rd", side_effect=[rec, b"\x55\x48\x89\xe5\x90\x90"]):
            r, err = mcu_mod._sym_off("/fake", self._sym_lay(), "_Z3foov")

        self.assertIsNone(err)
        self.assertEqual(r["off"], 0x20)
        self.assertFalse(any("dd if=" in c for c in cmds))
        self.assertTrue(any("tail -c +401 /fake" in c and "head -c 48" in c for c in cmds))
        mcu_mod._DYN_CACHE.clear()

    def test_xpin_off_skips_missing_module_and_noflash_helpers(self):
        cmds = []

        def fake_ssh_ok(cmd, timeout=90):
            cmds.append(cmd)
            if "else echo __NO_XPIN__" in cmd:
                return True, "__NO_XPIN__\n", ""
            return True, "ok\n", ""

        with mock.patch.object(mcu_mod, "ssh_ok", side_effect=fake_ssh_ok):
            ok, det, skipped = mcu_mod.xpin_off()
            ok2, det2 = mcu_mod.xpin_on()
        self.assertTrue(ok)
        self.assertTrue(skipped)
        self.assertIn("SKIP_NO_XPIN", det)
        self.assertTrue(ok2)
        self.assertIn("__NO_XPIN__", det2)
        self.assertEqual(mcu_mod.HEADLIGHT_OLD, "415741")
        self.assertEqual(mcu_mod.HEADLIGHT_NEW, "31c0c3")
        self.assertEqual(mcu_mod.SYM_HEADLIGHT, "_ZN20WebcamCommandHandler18headlightTimerTickEv")

    def test_tesla_groups_keep_fsd_cn_offsets_and_sym_names(self):
        import tesla_groups
        by_id = {g["id"]: g for g in tesla_groups.GROUPS}
        # 本地独有 fullscreen 组（静态全屏 UI）保留在列表末尾
        self.assertEqual(list(by_id), ["vent", "theater", "drivemodes",
                                       "drivemodes30012", "theater30012", "summon30012",
                                       "otahide", "summon", "fsd", "fullscreen"])
        fsd = by_id["fsd"]["patches"]
        # B2：基础 off/old 保持原版构建，fsd-cn 的实测偏移放 per_build（带符号名供换构建重定位）
        has = [p for p in fsd if p["var"] == "CG" and "hasFSDControl" in p["sub"]][0]
        self.assertEqual(has["off"], 63995552)
        self.assertEqual(has.get("sym"), "_ZN12VehicleUtils13hasFSDControlEv")
        self.assertEqual(has["per_build"]["fsd-cn"]["off"], 57967088)
        self.assertEqual(car_patch._eff_patches("fsd", "default")[0]["off"], 63995552)
        self.assertEqual(car_patch._eff_patches("fsd", "fsd-cn")[0]["off"], 57967088)
        for g in ("vent", "theater", "otahide", "fsd"):
            for p in by_id[g]["patches"]:
                if "sym" in p:
                    self.assertTrue(p["sym"].startswith("_Z"))

class TestAgyReviewFixes(unittest.TestCase):
    """回归：agy 复核 f71f0f1 发现的 4 项阻塞 + 2 项顺手小修。"""

    def test_usbdisk_failed_does_not_misblock_empty_disk(self):
        with open(os.path.join(ROOT, "win", "UsbDisk.cs"), encoding="utf-8") as f:
            src = f.read()
        self.assertIn("public bool Failed => Err.Length > 0 || Handles.Count < CountOnDisk;", src)
        self.assertNotIn("Math.Max(CountOnDisk, 1)", src)
        # 两处调用点都简化为只用 vl.Failed（含 FindFirstVolumeW 失败与部分卷卸载失败）
        self.assertEqual(src.count("if (vl.Failed)"), 2)
        self.assertNotIn("vl.Handles.Count < vl.CountOnDisk", src)

    def test_tesla_groups_sym_unique_and_theater_second_entry(self):
        import tesla_groups
        by_id = {g["id"]: g for g in tesla_groups.GROUPS}
        for g in tesla_groups.GROUPS:
            seen = {}
            for p in g["patches"]:
                sym = p.get("sym")
                if not sym:
                    continue
                key = (p["var"], sym)
                self.assertNotIn(key, seen, "duplicate (var, sym) in %s @off %s" % (g["id"], p["off"]))
                seen[key] = p
        self.assertEqual(by_id["theater"]["patches"][1]["sym"],
                         "_ZN12VideoManager28allowVideoPlaybackInAllGearsEv")
        self.assertEqual(by_id["theater"]["patches"][1]["off"], 53530928)
        with open(os.path.join(MAC_DIR, "tesla_groups.py"), "rb") as fm, \
                open(os.path.join(WIN_DIR, "tesla_groups.py"), "rb") as fw:
            self.assertEqual(fm.read(), fw.read())

    def test_apply_4b_writes_noflash_offset_when_reapplied(self):
        cmds = []
        loc = {"off": 4660, "old3": mcu_mod.HEADLIGHT_OLD, "size": 64}

        def fake_ssh_ok(cmd, timeout=90):
            cmds.append(cmd)
            if "od -An -v -tx1 -j 4660 -N 3" in cmd:
                return True, mcu_mod.HEADLIGHT_NEW, ""
            if cmd.startswith("dd if="):
                return True, "b001c39090\n", ""
            if "mount --bind" in cmd:
                return True, "mounted\n", ""
            if "FEATURE_CamViewerServiceEnabled" in cmd:
                return True, "sdv_ok\n", ""
            if "created" in cmd:
                return True, "created\n", ""
            if "SERVICE_STABLE" in cmd:
                return True, "run: ok: (pid 1) 1s\nrun: ok: (pid 1) 2s\nSERVICE_STABLE\n", ""
            return True, "ok\n", ""

        patches = [{"id": 1, "offset": 16, "new": "b001c39090"}]
        with mock.patch.object(mcu_mod, "tunnel_up", return_value=True), \
                mock.patch.object(mcu_mod, "xpin_off", return_value=(True, "ok", False)), \
                mock.patch.object(mcu_mod, "_state_flag", side_effect=lambda k: k == "noflash"), \
                mock.patch.object(mcu_mod, "_hl_locate", return_value=(loc, None)), \
                mock.patch.object(mcu_mod, "_is_mounted", return_value=False), \
                mock.patch.object(mcu_mod, "apply_gui", return_value=([], [], True)), \
                mock.patch.object(mcu_mod, "apply_live", return_value=([], True)), \
                mock.patch.object(mcu_mod, "ssh_ok", side_effect=fake_ssh_ok), \
                mock.patch.object(mcu_mod, "note_state"):
            res = mcu_mod.apply(patches=patches)

        self.assertTrue(res["ok"], res)
        want = "mkdir -p /home/tesla/car-menu && printf '%%s' '4660' > %s" % mcu_mod.NOFLASH_OFF
        self.assertTrue(any(want in c for c in cmds), cmds)

    def test_reloc_if_unknown_skips_missing_copy_and_hits_cache(self):
        # 缺副本（d["sz"] 里缺某个库）→ 不调用 _ensure_layout，也不落空缓存
        d_missing = {"sz": {"CG": "100"}, "bt": {}, "og": {}, "mt": {}, "no": {}}
        with mock.patch.object(car_patch, "_layout", return_value={}), \
                mock.patch.object(car_patch, "_classify", return_value="unknown"), \
                mock.patch.object(car_patch, "_ensure_layout") as mock_ens, \
                mock.patch.object(car_patch, "_save_layout") as mock_save, \
                mock.patch.object(car_patch, "_probe", return_value=(d_missing, "")) as mock_probe:
            d2, notes = car_patch._reloc_if_unknown(["fsd"], d_missing)
        self.assertIs(d2, d_missing)
        self.assertEqual(notes, [])
        mock_ens.assert_not_called()
        mock_save.assert_not_called()
        mock_probe.assert_not_called()

        # 单库组(vent=CG)与多库组(fsd=CG+CV)共存：缓存命中，不重复拉 .dynsym
        lay = {
            "vent": {"sz": {"CG": "100"}, "n": 2, "map": {}},
            "fsd": {"sz": {"CG": "100", "CV": "200"}, "n": 4, "map": {}},
        }
        d_both = {"sz": {"CG": "100", "CV": "200"}, "bt": {}, "og": {}, "mt": {}, "no": {}}
        with mock.patch.object(car_patch, "_layout", return_value=lay), \
                mock.patch.object(car_patch, "_classify", return_value="unknown"), \
                mock.patch.object(car_patch, "_ensure_layout") as mock_ens, \
                mock.patch.object(car_patch, "_probe", return_value=(d_both, "")) as mock_probe:
            d3, notes3 = car_patch._reloc_if_unknown(["vent", "fsd"], d_both)
        self.assertIs(d3, d_both)
        self.assertEqual(notes3, [])
        mock_ens.assert_not_called()
        mock_probe.assert_not_called()

        # 尺寸对不上（换了构建）才触发重算
        d_changed = {"sz": {"CG": "999", "CV": "200"}, "bt": {}, "og": {}, "mt": {}, "no": {}}
        with mock.patch.object(car_patch, "_layout", return_value=lay), \
                mock.patch.object(car_patch, "_classify", return_value="unknown"), \
                mock.patch.object(car_patch, "_ensure_layout", return_value=(1, [])) as mock_ens, \
                mock.patch.object(car_patch, "_probe", return_value=(d_changed, "")):
            d4, notes4 = car_patch._reloc_if_unknown(["vent"], d_changed)
        mock_ens.assert_called_once()
        self.assertEqual(len(notes4), 1)

    def test_swift_noflash_methods_preserve_result_and_servicemgr_checks_exe(self):
        with open(os.path.join(MAC_DIR, "app", "RootSSH", "main.swift"), encoding="utf-8") as f:
            sw = f.read()
        for script in ("--noflash", "--noflash-revert"):
            call = 'pyScript("mcu_mod.py", ["%s"])' % script
            i = sw.index(call)
            tail = sw[i:i + 260]
            self.assertIn("let result = Backend.mcuFriendly(o)", tail, script)
            self.assertLess(tail.index("await mcuRefresh()"), tail.index("mcuMsg = result"), script)
        with open(os.path.join(ROOT, "win", "ServiceMgr.cs"), encoding="utf-8") as f:
            cs = f.read()
        self.assertIn("p.MainModule", cs)
        self.assertIn("Backend.PythonExe", cs)
        self.assertIn("StringComparison.OrdinalIgnoreCase", cs)


    def test_agent_server_log_swallows_errors(self):
        with mock.patch.object(agent_server, "LOG", mock.Mock(open=mock.Mock(side_effect=OSError("disk full")))):
            # Should not raise
            agent_server.log("test line")


class TestSync5e2e086(unittest.TestCase):
    """回归：上游 5e2e086（issue #15 #16 #17 #18）与本地 fsd-cn 适配合并。"""

    def _run_vapi_guard(self, td, now, val):
        import pathlib
        script = os.path.join(td, "run.sh")
        src = (
            "#!/bin/sh\n"
            "D='%s'\n"
            "LOG=\"$D/eap.log\"\n"
            "SDV=\"$D/sdv\"\n"
            "VAPI_N=\"$D/.vapi.retry\"\n"
            "VAPI_NEXT=\"$D/.vapi.next\"\n"
            "VAPI_GAVEUP=\"$D/.vapi.gaveup\"\n"
            "log(){ echo \"$*\" >> \"$LOG\"; }\n"
            "date(){ echo \"$FAKE_NOW\"; }\n"
        ) % td
        src += self._guard_func
        src += '\nvapi_guard "$1"\n'
        pathlib.Path(script).write_text(src)
        env = dict(os.environ)
        env["FAKE_NOW"] = str(now)
        return subprocess.run(["/bin/sh", script, val], capture_output=True,
                              text=True, env=env)

    def test_eap_vapi_backoff_keepalive_and_status_flags(self):
        ka = eap_mod._keepalive_rendered()
        self.assertIn("vapi_guard()", ka)
        self.assertIn('VAPI_N="$D/.vapi.retry"', ka)
        self.assertIn('VAPI_NEXT="$D/.vapi.next"', ka)
        self.assertIn('VAPI_GAVEUP="$D/.vapi.gaveup"', ka)
        # 上游 PR40：首次写入仍被抹回就停手（不再自动重写，避免对未知固件反复触发重启）
        self.assertIn('if [ "$n" -ge 1 ]; then', ka)
        self.assertIn(': > "$VAPI_GAVEUP"', ka)
        self.assertIn("不再自动重写", ka)
        self.assertIn("1) dly=30;; 2) dly=60;; 3) dly=120;; *) dly=300;;", ka)
        self.assertIn('vapi_guard "$v"', ka)
        # 本地 %LDVS% 占位替换与 record_orig 空文件保护仍然生效
        self.assertNotIn("%LDVS%", ka)
        self.assertIn('LDVS="/usr/local/bin/ldvs"', ka)
        self.assertIn('[ -s "$ORIG" ] && return 0', ka)
        # L1：0 字节/非法状态文件兜底为 0，不会在 busybox sh 报 bad number
        self.assertIn('n=$(cat "$VAPI_N" 2>/dev/null); case "$n" in', ka)
        self.assertIn('next=$(cat "$VAPI_NEXT" 2>/dev/null); case "$next" in', ka)

        out = "__B__\neapdir=yes\nka=yes\nvapi=Basic\nvretry=5\nvgaveup=yes\n__E__\n"
        with mock.patch.object(eap_mod, "tunnel_up", return_value=True), \
                mock.patch.object(eap_mod, "ssh_ok", return_value=(True, out, "")):
            st = eap_mod.status()
        self.assertTrue(st["ok"])
        self.assertTrue(st["flags"]["eap_vapi_gaveup"])
        self.assertEqual(st["flags"]["eap_vapi_retry"], 5)
        self.assertIn("keepalive", st["msg"])

        # status 正常分支：无 gaveup 时默认 False/0 且不附带告警 msg
        out2 = "__B__\neapdir=yes\nka=yes\nvapi=Enhanced\nvretry=\nvgaveup=no\n__E__\n"
        with mock.patch.object(eap_mod, "tunnel_up", return_value=True), \
                mock.patch.object(eap_mod, "ssh_ok", return_value=(True, out2, "")):
            st2 = eap_mod.status()
        self.assertTrue(st2["ok"])
        self.assertFalse(st2["flags"]["eap_vapi_gaveup"])
        self.assertEqual(st2["flags"]["eap_vapi_retry"], 0)
        self.assertTrue(st2["flags"]["eap_enhanced"])
        self.assertNotIn("msg", st2)

        # apply 实际下发：重置退避标记；revert 实际下发：清理退避标记
        cmds = []

        once_out = ("VAPI_autopilot,Enhanced\nVAPI_autopilotBase,Enhanced\n"
                    "FEATURE_dasLaneSupportSystemEnabled,true\nFEATURE_dasDriveOnNavEnabled,true\n"
                    "FEATURE_dasDriveOnNavMapsOkay,true\nFEATURE_enableTeslaLanePositionAlgo,true\n"
                    "FEATURE_useWayLaneProb,true\nFEATURE_actuallySmartSummonEnabled,true\n"
                    "FEATURE_teslaAutoparkDisabled,false\n")
        guard = {"ok": True, "groups": {"summon": {"state": "on", "mounted": True}}}

        def fake_apply_ssh(cmd, timeout=90):
            cmds.append(cmd)
            if "--once" in cmd:
                return True, once_out, ""
            if "setsid" in cmd:
                return True, "launched\n", ""
            if "grep -E '^(VAPI_autopilot|GUI_" in cmd:
                return True, "VAPI_autopilot,Enhanced\nGUI_actuallySmartSummonAvailable,true\n", ""
            return True, "ok\n", ""

        with mock.patch.object(eap_mod, "tunnel_up", return_value=True), \
                mock.patch.object(eap_mod, "ssh_ok", side_effect=fake_apply_ssh), \
                mock.patch.object(eap_mod, "_amd30012_prepare", return_value=(False, "OTHER")), \
                mock.patch.object(car_patch, "status", return_value=guard), \
                mock.patch("trs_state.set_flag"):
            res = eap_mod.apply(do_autostart=False)
        self.assertTrue(res["ok"], res)
        self.assertTrue(any("rm -f %s %s/.vapi.retry %s/.vapi.next %s/.vapi.gaveup" % (
            eap_mod.EAP_DISABLED, eap_mod.EAP_DIR, eap_mod.EAP_DIR, eap_mod.EAP_DIR) in c
            for c in cmds), cmds)

        rcmds = []

        def fake_revert_ssh(cmd, timeout=90):
            rcmds.append(cmd)
            if "echo stopped" in cmd:
                return True, "stopped\n", ""
            if "echo restored" in cmd:
                return True, "RESTORED VAPI_autopilot\nRESTORED FEATURE_dasLaneSupportSystemEnabled\nRESTORED FEATURE_dasDriveOnNavEnabled\nRESTORED FEATURE_dasDriveOnNavMapsOkay\nRESTORED FEATURE_enableTeslaLanePositionAlgo\nRESTORED FEATURE_useWayLaneProb\nRESTORED FEATURE_actuallySmartSummonEnabled\nRESTORED FEATURE_teslaAutoparkDisabled\nRESTORED VAPI_autopilotBase\nrestored\n", ""
            if "echo done" in cmd:
                return True, "done\n", ""
            return True, "ok\n", ""

        with mock.patch.object(eap_mod, "tunnel_up", return_value=True), \
                mock.patch.object(eap_mod, "ssh_ok", side_effect=fake_revert_ssh), \
                mock.patch.object(eap_mod, "_remove_autostart_hook", return_value=(True, "removed")), \
                mock.patch("trs_state.set_flag"):
            rres = eap_mod.revert()
        self.assertTrue(rres["ok"], rres)
        self.assertTrue(any("rm -f %s/.vapi.retry %s/.vapi.next %s/.vapi.gaveup" % (
            eap_mod.EAP_DIR, eap_mod.EAP_DIR, eap_mod.EAP_DIR) in c for c in rcmds), rcmds)

        # 用 /bin/sh 实跑 vapi_guard 状态机：退避 30/60/120/300s、连续 4 次后停手
        m = re.search(r"vapi_guard\(\) \{.*?\n\}\n", eap_mod.KEEPALIVE, re.S)
        self.assertIsNotNone(m)
        self._guard_func = m.group(0)
        with tempfile.TemporaryDirectory() as td:
            sdv = os.path.join(td, "sdv")
            with open(sdv, "w", encoding="utf-8") as f:
                f.write('#!/bin/sh\necho x >> "%s/sdv.calls"\n' % td)
            os.chmod(sdv, 0o755)

            def calls():
                p = os.path.join(td, "sdv.calls")
                if not os.path.exists(p):
                    return 0
                with open(p, encoding="utf-8") as f:
                    return len(f.read().splitlines())

            def val(name):
                p = os.path.join(td, name)
                if not os.path.exists(p):
                    return None
                with open(p, encoding="utf-8") as f:
                    return f.read().strip()

            def step(now, v):
                r = self._run_vapi_guard(td, now, v)
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertNotIn("bad number", r.stderr.lower())
                self.assertNotIn("illegal number", r.stderr.lower())
                return r

            # 上游 PR40：写一次仍被抹回就停手（置 gaveup，不再重写，避免对未知固件反复触发重启）
            step(1000, "Basic")   # 第一次写
            self.assertEqual((val(".vapi.retry"), val(".vapi.next"), calls()), ("1", "1030", 1))
            step(1000, "Basic")   # 退避窗口内不写
            self.assertEqual((val(".vapi.retry"), val(".vapi.next"), calls()), ("1", "1030", 1))
            step(1030, "Basic")   # 首次写入后仍被抹回 → 停手并置 gaveup
            self.assertEqual((val(".vapi.retry"), calls()), ("1", 1))
            self.assertTrue(os.path.exists(os.path.join(td, ".vapi.gaveup")))
            step(9999, "Basic")   # gaveup 后不再写
            self.assertEqual(calls(), 1)

            # L1：0 字节状态文件不能报 bad number
            open(os.path.join(td, ".vapi.retry"), "w").close()
            open(os.path.join(td, ".vapi.next"), "w").close()
            os.remove(os.path.join(td, ".vapi.gaveup"))
            step(2000, "Basic")
            self.assertEqual((val(".vapi.retry"), val(".vapi.next"), calls()), ("1", "2030", 2))

            # 稳定保持 Enhanced 且过退避窗 → 清零重试计数与 gaveup
            with open(os.path.join(td, ".vapi.retry"), "w", encoding="utf-8") as f:
                f.write("1")
            with open(os.path.join(td, ".vapi.next"), "w", encoding="utf-8") as f:
                f.write("100")
            open(os.path.join(td, ".vapi.gaveup"), "w").close()
            step(150, "Enhanced")
            self.assertEqual(val(".vapi.retry"), "0")
            self.assertFalse(os.path.exists(os.path.join(td, ".vapi.next")))
            self.assertFalse(os.path.exists(os.path.join(td, ".vapi.gaveup")))
            self.assertEqual(calls(), 2)   # Enhanced 稳定保持：不再写 sdv

    def test_otahide_entry_new_and_reloc_merges_with_fsd_cn(self):
        otahide = car_patch.BY_ID["otahide"]["patches"]
        self.assertEqual(otahide[1]["sym"], "_ZN21ScheduleStatusBarItem22updateAvailableChangedEv")
        self.assertEqual(otahide[1]["entry_new"], "c3909090")
        self.assertEqual(otahide[2]["sym"], "_ZN24SoftwareUpdateStatusItem10updateIconEv")
        self.assertEqual(otahide[2]["entry_new"], "c3909090")
        self.assertEqual(otahide[3]["sym"], "_ZN21SoftwareUpdateManager11gearChangedEv")
        self.assertEqual(otahide[3]["new"], "c3909090")

        p = otahide[1]
        key = car_patch._pkey(p)
        lay = {"otahide": {"sz": {"CG": "1"}, "n": 1,
                           "map": {key: {"off": 12345, "old": "41574156", "new": "c3909090"}}}}
        with mock.patch.object(car_patch, "_layout", return_value=lay):
            eff = car_patch._eff_patches("otahide")
        hit = [x for x in eff if x["off"] == 12345][0]
        self.assertEqual(hit["old"], "41574156")
        self.assertEqual(hit["new"], "c3909090")
        self.assertTrue(hit.get("reloc"))

        # _ensure_layout entry_new 分支：内置偏移对不上 → 改用符号入口 ret；
        # 内置偏移本来就命中（本构建）→ 不改行为
        saved = {}

        def fake_save(lay_):
            saved.update(lay_)
            return True

        fake_group = {"id": "otahide", "patches": [p]}
        common = dict(
            _layout={},
            _file_sizes={"CG": "123"},
            _sym_off=({"off": 500, "old": "41574156aabb", "size": 10}, None),
            _elf_layout={},
        )
        with mock.patch.dict(car_patch.BY_ID, {"otahide": fake_group}), \
                mock.patch.object(car_patch, "_layout", return_value=common["_layout"]), \
                mock.patch.object(car_patch, "_file_sizes", return_value=common["_file_sizes"]), \
                mock.patch.object(car_patch.mcu_mod, "_elf_layout", return_value=common["_elf_layout"]), \
                mock.patch.object(car_patch.mcu_mod, "_sym_off", return_value=common["_sym_off"]), \
                mock.patch.object(car_patch.mcu_mod, "_rd", return_value=b"\x90\x90\x90"), \
                mock.patch.object(car_patch, "_save_layout", side_effect=fake_save):
            n, notes = car_patch._ensure_layout("otahide", ["CG"], force=True)
        self.assertEqual(n, 1)
        self.assertEqual(saved["otahide"]["map"][key],
                         {"off": 500, "old": "41574156", "new": "c3909090"})

        saved.clear()
        with mock.patch.dict(car_patch.BY_ID, {"otahide": fake_group}), \
                mock.patch.object(car_patch, "_layout", return_value={}), \
                mock.patch.object(car_patch, "_file_sizes", return_value={"CG": "123"}), \
                mock.patch.object(car_patch.mcu_mod, "_elf_layout", return_value={}), \
                mock.patch.object(car_patch.mcu_mod, "_sym_off", return_value=common["_sym_off"]), \
                mock.patch.object(car_patch.mcu_mod, "_rd", return_value=b"\x0f\x95\xc2"), \
                mock.patch.object(car_patch, "_save_layout", side_effect=fake_save):
            n2, notes2 = car_patch._ensure_layout("otahide", ["CG"], force=True)
        self.assertEqual(n2, 0)
        self.assertEqual(saved["otahide"]["map"], {})

        # 内置偏移命中 p["new"] 时也跳过重定位
        saved.clear()
        with mock.patch.dict(car_patch.BY_ID, {"otahide": fake_group}), \
                mock.patch.object(car_patch, "_layout", return_value={}), \
                mock.patch.object(car_patch, "_file_sizes", return_value={"CG": "123"}), \
                mock.patch.object(car_patch.mcu_mod, "_elf_layout", return_value={}), \
                mock.patch.object(car_patch.mcu_mod, "_sym_off", return_value=common["_sym_off"]), \
                mock.patch.object(car_patch.mcu_mod, "_rd", return_value=b"\x31\xd2\x90"), \
                mock.patch.object(car_patch, "_save_layout", side_effect=fake_save):
            n3, notes3 = car_patch._ensure_layout("otahide", ["CG"], force=True)
        self.assertEqual(n3, 0)
        self.assertEqual(saved["otahide"]["map"], {})

        # entry_new 入口字节不够长 → 记 note 并跳过
        saved.clear()
        short_sym = ({"off": 500, "old": "415741", "size": 10}, None)
        with mock.patch.dict(car_patch.BY_ID, {"otahide": fake_group}), \
                mock.patch.object(car_patch, "_layout", return_value={}), \
                mock.patch.object(car_patch, "_file_sizes", return_value={"CG": "123"}), \
                mock.patch.object(car_patch.mcu_mod, "_elf_layout", return_value={}), \
                mock.patch.object(car_patch.mcu_mod, "_sym_off", return_value=short_sym), \
                mock.patch.object(car_patch.mcu_mod, "_rd", return_value=b"\x90\x90\x90"), \
                mock.patch.object(car_patch, "_save_layout", side_effect=fake_save):
            n4, notes4 = car_patch._ensure_layout("otahide", ["CG"], force=True)
        self.assertEqual(n4, 0)
        self.assertEqual(saved["otahide"]["map"], {})
        self.assertTrue(any("入口字节不够长" in x for x in notes4), notes4)

    def _fsdcn_layout(self):
        ot = car_patch.BY_ID["otahide"]["patches"]
        hits = {
            car_patch._pkey(ot[0]): {"off": 37540960, "old": "41564155"},
            car_patch._pkey(ot[1]): {"off": 38158704, "old": "41574156", "new": "c3909090"},
            car_patch._pkey(ot[2]): {"off": 50403312, "old": "55534889", "new": "c3909090"},
            car_patch._pkey(ot[3]): {"off": 41744304, "old": "41554154"},
        }
        return {"otahide": {"sz": {"CG": "100"}, "n": 4, "map": hits}}

    @contextlib.contextmanager
    def _lib_env(self, layout, enabled=None):
        mem = {}
        enabled = set(enabled or [])
        calls = []
        layout = layout or {}

        def cur(p):
            return mem.get((p["var"], int(p["off"])), (p.get("old") or "").lower())

        def fake_probe(ids):
            bt = {}
            sz = {"CG": "100", "CV": "200", "CU": "300"}
            for gid in ids:
                if car_patch.KINDS.get(gid) != "lib":
                    continue
                for i, p in enumerate(car_patch._eff_patches(gid)):
                    bt["%s_%d" % (gid, i)] = cur(p)
            return {"sz": sz, "og": dict(sz), "mt": {"CG": "1", "CV": "1", "CU": "1"},
                    "bt": bt, "no": {}}, ""

        def fake_ssh(cmd, timeout=90):
            calls.append(cmd)
            for m in re.finditer(r"printf '((?:\\x[0-9a-fA-F]{2})*)' \| dd of=(\S+) bs=1 seek=(\d+)", cmd):
                esc, path, off = m.group(1), m.group(2), int(m.group(3))
                hx = "".join(re.findall(r"\\x([0-9a-fA-F]{2})", esc)).lower()
                var = next(v for v, f in car_patch.FILES.items() if f["copy"] == path)
                mem[(var, off)] = hx
            if "mount --bind" in cmd or ("awk -v t=" in cmd and "mounted" in cmd):
                return True, "mounted\n", ""
            if "sv stop " in cmd:
                return True, "stopped\n", ""
            if "sv restart " in cmd:
                # 上游 PR40：_service_health_command 需要两次同 PID + 明确 run: 状态
                return True, "run: ok: (pid 1) 1s\nrun: ok: (pid 1) 2s\nSERVICE_STABLE\n", ""
            if "echo cleaned" in cmd:
                return True, "cleaned\n", ""
            if "AUTOSHIFT_ENABLED" in cmd:
                return True, "AUTOSHIFT_ENABLED\n", ""
            if "AUTOSHIFT_RESTORED" in cmd:
                return True, "AUTOSHIFT_RESTORED\n", ""
            if "NO_AUTOSHIFT_BACKUP" in cmd:
                return True, "NO_AUTOSHIFT_BACKUP\n", ""
            return True, "ok\n", ""

        def note(gid, on):
            if on:
                enabled.add(gid)
            else:
                enabled.discard(gid)

        with mock.patch.object(car_patch, "_layout", return_value=layout), \
                mock.patch.object(car_patch, "_probe", side_effect=fake_probe), \
                mock.patch.object(car_patch, "ssh_ok", side_effect=fake_ssh), \
                mock.patch.object(car_patch.mcu_mod, "ssh_ok", side_effect=fake_ssh), \
                mock.patch.object(car_patch, "tunnel_up", return_value=True), \
                mock.patch.object(car_patch, "_note_group", side_effect=note), \
                mock.patch.object(car_patch, "_enabled_groups_state", side_effect=lambda: set(enabled)), \
                mock.patch.object(car_patch.mcu_mod, "xpin_off", return_value=(True, "ok", False)), \
                mock.patch.object(car_patch.mcu_mod, "gui_guard_active", return_value=False), \
                mock.patch.object(car_patch.mcu_mod, "webcam_full_active", return_value=False), \
                mock.patch.object(car_patch.mcu_mod, "_umount_all", return_value=(True, "left=0")):
            yield mem, enabled, calls

    def test_layout_old_new_poison_is_avoided_and_poisoned_cache_ignored(self):
        ot = car_patch.BY_ID["otahide"]["patches"]
        saved = {}

        def fake_save(lay_):
            saved.update(lay_)
            return True

        sym_map = {
            "_ZN20SoftwareInstallPopup9canUpdateEv": {"off": 37540960, "old": "41564155", "size": 10},
            "_ZN21ScheduleStatusBarItem22updateAvailableChangedEv": {"off": 38158704, "old": "c3909090", "size": 10},
            "_ZN24SoftwareUpdateStatusItem10updateIconEv": {"off": 50403312, "old": "c3909090", "size": 10},
            "_ZN21SoftwareUpdateManager11gearChangedEv": {"off": 41744304, "old": "c3909090", "size": 10},
        }

        def fake_sym(path, lay, sym, n=None):
            return sym_map[sym], None

        # 读到的 old 已是目标/入口补丁字节，且没有其它组可回查原厂 old → 宁可不落盘
        with mock.patch.object(car_patch, "_layout", return_value={}), \
                mock.patch.object(car_patch, "_file_sizes", return_value={"CG": "100"}), \
                mock.patch.object(car_patch.mcu_mod, "_elf_layout", return_value={}), \
                mock.patch.object(car_patch.mcu_mod, "_sym_off", side_effect=fake_sym), \
                mock.patch.object(car_patch.mcu_mod, "_rd", return_value=b"\x00\x00\x00"), \
                mock.patch.object(car_patch, "_save_layout", side_effect=fake_save):
            n, notes = car_patch._ensure_layout("otahide", ["CG"], force=True)
        self.assertEqual(n, 1, (n, notes))
        m = saved["otahide"]["map"]
        # 只有 canUpdate（old != target）能安全落盘；其余 3 处入口已被打过，不得写 old==new
        self.assertEqual(list(m.keys()), [car_patch._pkey(ot[0])])
        self.assertEqual(m[car_patch._pkey(ot[0])]["old"], "41564155")
        for key, hit in m.items():
            target = hit.get("new") or next(p["new"] for p in ot if car_patch._pkey(p) == key)
            self.assertNotEqual(hit["old"].lower(), target.lower(), key)
        self.assertTrue(any("未缓存" in x for x in notes), notes)
        # 同符号异长冲突目标（如 4B/5B/6B）同样不得被当成原厂 old 落盘
        saved.clear()
        fake_b = {"var": "CG", "off": 100, "old": "488d6424f8", "sym": "_Zfoo",
                  "new": "b001c39090"}
        fake_group2 = {"id": "otahide", "patches": [fake_b]}
        with mock.patch.dict(car_patch.BY_ID, {"otahide": fake_group2}), \
                mock.patch.object(car_patch, "GROUPS", [fake_group2]), \
                mock.patch.object(car_patch, "KINDS", {"otahide": "lib"}), \
                mock.patch.object(car_patch, "_layout", return_value={}), \
                mock.patch.object(car_patch, "_file_sizes", return_value={"CG": "100"}), \
                mock.patch.object(car_patch.mcu_mod, "_elf_layout", return_value={}), \
                mock.patch.object(car_patch.mcu_mod, "_sym_off",
                                  return_value=({"off": 500, "old": "b001c39090", "size": 10}, None)), \
                mock.patch.object(car_patch.mcu_mod, "_rd", return_value=b"\x00"), \
                mock.patch.object(car_patch, "_save_layout", side_effect=fake_save):
            nb, notesb = car_patch._ensure_layout("otahide", ["CG"], force=True)
        self.assertEqual(nb, 0)
        self.assertEqual(saved["otahide"]["map"], {})
        self.assertTrue(any("未缓存" in x for x in notesb), notesb)

        # 无其它组可回查时宁可不落盘（绝不写 old == new）
        saved.clear()
        fake_p = {"var": "CG", "off": 100, "old": "01020304", "sym": "_Zdead",
                  "entry_new": "deadbeef", "new": "01020304"}
        fake_group = {"id": "otahide", "patches": [fake_p]}
        with mock.patch.dict(car_patch.BY_ID, {"otahide": fake_group}), \
                mock.patch.object(car_patch, "_layout", return_value={}), \
                mock.patch.object(car_patch, "_file_sizes", return_value={"CG": "100"}), \
                mock.patch.object(car_patch.mcu_mod, "_elf_layout", return_value={}), \
                mock.patch.object(car_patch.mcu_mod, "_sym_off",
                                  return_value=({"off": 500, "old": "deadbeef", "size": 10}, None)), \
                mock.patch.object(car_patch.mcu_mod, "_rd", return_value=b"\x00\x00\x00\x00"), \
                mock.patch.object(car_patch, "_save_layout", side_effect=fake_save):
            n2, notes2 = car_patch._ensure_layout("otahide", ["CG"], force=True)
        self.assertEqual(n2, 0)
        self.assertEqual(saved["otahide"]["map"], {})
        self.assertTrue(any("未缓存" in x for x in notes2), notes2)

        # 已毒化的 layout.json：_eff_patches 忽略该命中，_reloc_if_unknown 触发重算
        p = ot[1]
        key = car_patch._pkey(p)
        poisoned = {"otahide": {"sz": {"CG": "100"}, "n": 4,
                                 "map": {key: {"off": 38158704, "old": "c3909090", "new": "c3909090"}}}}
        with mock.patch.object(car_patch, "_layout", return_value=poisoned):
            eff = car_patch._eff_patches("otahide")
        hit = [x for x in eff if x["off"] == p["off"]][0]
        self.assertEqual(hit["old"], p["old"])
        self.assertFalse(hit.get("reloc"))

        d = {"sz": {"CG": "100"}, "bt": {}, "og": {}, "mt": {}, "no": {}}
        with mock.patch.object(car_patch, "_layout", return_value=poisoned), \
                mock.patch.object(car_patch, "_classify", return_value="unknown"), \
                mock.patch.object(car_patch, "_ensure_layout", return_value=(1, [])) as ens, \
                mock.patch.object(car_patch, "_probe", return_value=(d, "")):
            car_patch._reloc_if_unknown(["otahide"], d)
        ens.assert_called_once()

    def test_base_build_states_unchanged_without_shared_offsets(self):
        with self._lib_env({}, []) as (mem, enabled, calls):
            r = car_patch.apply_lib("otahide")
            self.assertTrue(r["ok"], r)
            st = car_patch.status(["otahide"])
            self.assertEqual(st["groups"]["otahide"]["state"], "on")
            self.assertTrue(car_patch.revert_lib("otahide")["ok"])
            st2 = car_patch.status(["otahide"])
            self.assertEqual(st2["groups"]["otahide"]["state"], "off")

    def test_fixip_cgroup_migration_and_gaveup_ui(self):
        block = ('if [ -d /sys/fs/cgroup/memory/apps ]; then\n'
                 '  echo $$ > /sys/fs/cgroup/memory/apps/cgroup.procs 2>/dev/null || true\n'
                 '  log "cgroup=$(cat /proc/self/cgroup 2>/dev/null | grep memory: )"\n'
                 'fi')
        for p in (os.path.join(MAC_DIR, "fixip.template.sh"),
                  os.path.join(WIN_DIR, "fixip.template.sh")):
            with open(p, encoding="utf-8") as f:
                txt = f.read()
            self.assertIn(block, txt, p)
            self.assertLess(txt.index("memory/apps/cgroup.procs"),
                            txt.index("mkdir -p /home/tesla/.ssh /root/.ssh"), p)
        with open(os.path.join(MAC_DIR, "app", "RootSSH", "main.swift"), encoding="utf-8") as f:
            sw = f.read()
        self.assertIn('eflags["eap_vapi_gaveup"]', sw)
        self.assertIn("VAPI 被反复抹回", sw)
        with open(os.path.join(ROOT, "win", "PageMcu.cs"), encoding="utf-8") as f:
            cs = f.read()
        self.assertIn("eap_vapi_gaveup", cs)
        self.assertIn("VAPI 被抹回·已停写", cs)


class TestSyncF41d777(unittest.TestCase):
    """上游 f41d777：apply() 写入新 keepalive 脚本后必须杀掉旧常驻进程再拉起，
    否则升级后旧进程内存里仍是旧逻辑（没有 VAPI 退避），新退避永不生效。"""

    @staticmethod
    def _once_output():
        # apply() 的「立即应用一轮」回读校验要求所有 EAP 开关都在（上游 PR40）
        return ("VAPI_autopilot,Enhanced\n"
                "VAPI_autopilotBase,Enhanced\n"
                + "".join("%s,%s\n" % (k, v) for k, v in [
                    ("FEATURE_dasLaneSupportSystemEnabled", "true"),
                    ("FEATURE_dasDriveOnNavEnabled", "true"),
                    ("FEATURE_dasDriveOnNavMapsOkay", "true"),
                    ("FEATURE_enableTeslaLanePositionAlgo", "true"),
                    ("FEATURE_useWayLaneProb", "true"),
                    ("FEATURE_actuallySmartSummonEnabled", "true"),
                    ("FEATURE_teslaAutoparkDisabled", "false")]))

    def _apply_cmds(self, mod):
        cmds = []

        def fake_ssh(cmd, timeout=90):
            cmds.append(cmd)
            if "--once" in cmd:
                return True, self._once_output(), ""
            if "setsid" in cmd:
                return True, "launched\n", ""
            if "grep -E '^(VAPI_autopilot|GUI_" in cmd:
                return True, "VAPI_autopilot,Enhanced\nGUI_actuallySmartSummonAvailable,true\n", ""
            return True, "ok\n", ""

        guard = {"ok": True, "groups": {"summon": {"state": "on", "mounted": True}}}
        with mock.patch.object(mod, "tunnel_up", return_value=True), \
                mock.patch.object(mod, "ssh_ok", side_effect=fake_ssh), \
                mock.patch.object(mod, "_amd30012_prepare", return_value=(False, "OTHER")), \
                mock.patch.object(car_patch, "status", return_value=guard), \
                mock.patch("trs_state.set_flag"):
            res = mod.apply(do_autostart=False)
        self.assertTrue(res["ok"], res)
        return cmds, res

    def test_apply_restarts_keepalive_and_step_label(self):
        for path in (os.path.join(MAC_DIR, "eap_mod.py"),
                     os.path.join(WIN_DIR, "eap_mod.py")):
            mod = _load_module("eap_f41_" + ("mac" if "mac" in path else "win"), path)
            cmds, res = self._apply_cmds(mod)
            ka_cmds = [c for c in cmds if "setsid" in c]
            self.assertEqual(len(ka_cmds), 1, cmds)
            c = ka_cmds[0]
            # 不再保留「已经运行就跳过」的分支；旧进程活着也要 kill 后重启
            self.assertNotIn("already", c)
            self.assertIn('kill -0 "$P" 2>/dev/null; then kill "$P" 2>/dev/null; sleep 1; fi;', c)
            self.assertIn("rm -f %s;" % mod.EAP_PID, c)
            self.assertIn("setsid /bin/sh %s" % mod.EAP_SH, c)
            steps = {s["step"]: s for s in res["steps"]}
            self.assertIn("重启 eap-keepalive 常驻（加载新脚本）", steps)
            self.assertTrue(steps["重启 eap-keepalive 常驻（加载新脚本）"]["ok"])
            self.assertNotIn("启动 eap-keepalive 常驻", steps)

    def test_apply_step_rejects_legacy_already_output(self):
        cmds = []
        responses = []
        guard = {"ok": True, "groups": {"summon": {"state": "on", "mounted": True}}}

        def fake_ssh(cmd, timeout=90):
            cmds.append(cmd)
            if "--once" in cmd:
                return True, self._once_output(), ""
            if "setsid" in cmd:
                return True, responses[0], ""
            if "grep -E '^(VAPI_autopilot|GUI_" in cmd:
                return True, "VAPI_autopilot,Enhanced\n", ""
            return True, "ok\n", ""

        # 上游 PR40：启动命令要求实际回显 launched（旧 already / disabled 都不算成功）
        for out, want_ok in (("already\n", False), ("launched\n", True), ("disabled\n", False)):
            responses[:] = [out]
            with mock.patch.object(eap_mod, "tunnel_up", return_value=True), \
                    mock.patch.object(eap_mod, "ssh_ok", side_effect=fake_ssh), \
                    mock.patch.object(eap_mod, "_amd30012_prepare", return_value=(False, "OTHER")), \
                    mock.patch.object(car_patch, "status", return_value=guard), \
                    mock.patch("trs_state.set_flag"):
                res = eap_mod.apply(do_autostart=False)
            step = [s for s in res["steps"] if s["step"].startswith("重启 eap-keepalive")][0]
            self.assertEqual(step["ok"], want_ok, (out, res))

    def test_restart_command_kills_old_pid_and_relaunches_new_script(self):
        cmds, _ = self._apply_cmds(eap_mod)
        tmpl = [c for c in cmds if "setsid" in c][0]
        with tempfile.TemporaryDirectory() as td:
            disabled = os.path.join(td, "disabled")
            pidf = os.path.join(td, "eap.pid")
            sh = os.path.join(td, "eap-keepalive.sh")
            log = os.path.join(td, "eap.log")
            marker = os.path.join(td, "new.pid")
            with open(sh, "w", encoding="utf-8") as f:
                # 与真实 eap-keepalive.sh 一致：启动时写自己的 pid 到 pid 文件
                f.write('#!/bin/sh\necho $$ > "%s"\necho $$ > "%s"\nsleep 30\n' % (pidf, marker))
            os.chmod(sh, 0o755)

            old = subprocess.Popen(["/bin/sh", "-c", "sleep 60"])
            self.addCleanup(lambda: old.poll() is None and old.kill())
            with open(pidf, "w", encoding="utf-8") as f:
                f.write(str(old.pid))

            # macOS 没有 setsid，提供等价的 sh 包装让命令原样执行
            fakebin = os.path.join(td, "bin")
            os.makedirs(fakebin)
            with open(os.path.join(fakebin, "setsid"), "w", encoding="utf-8") as f:
                f.write('#!/bin/sh\nexec "$@"\n')
            os.chmod(os.path.join(fakebin, "setsid"), 0o755)
            env = dict(os.environ)
            env["PATH"] = fakebin + os.pathsep + env.get("PATH", "")

            cmd = (tmpl.replace(eap_mod.EAP_DISABLED, disabled)
                       .replace(eap_mod.EAP_PID, pidf)
                       .replace(eap_mod.EAP_SH, sh)
                       .replace(eap_mod.EAP_LOG, log))
            r = subprocess.run(["/bin/sh", "-c", cmd], capture_output=True,
                               text=True, env=env, timeout=30)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(r.stdout.strip(), "launched")

            def cleanup_new():
                try:
                    with open(pidf, encoding="utf-8") as f:
                        p = int(f.read().strip())
                    os.kill(p, 9)
                except Exception:
                    pass
            self.addCleanup(cleanup_new)

            # 旧常驻进程已退出，pid 文件换成新进程，新脚本真的跑起来了
            old.wait(timeout=10)
            with open(pidf, encoding="utf-8") as f:
                newpid = int(f.read().strip())
            self.assertNotEqual(newpid, old.pid)
            self.assertFalse(os.path.exists(disabled))
            deadline = time.time() + 5
            while time.time() < deadline:
                content = ""
                if os.path.exists(marker):
                    with open(marker, encoding="utf-8") as f:
                        content = f.read().strip()
                if content:
                    break
                time.sleep(0.05)
            self.assertTrue(os.path.exists(marker), "新 keepalive 脚本未执行")
            with open(marker, encoding="utf-8") as f:
                self.assertEqual(int(f.read().strip()), newpid)

            # disabled 哨兵存在时不杀不启，只回显 disabled
            open(disabled, "w").close()
            r2 = subprocess.run(["/bin/sh", "-c", cmd], capture_output=True,
                                text=True, env=env, timeout=30)
            self.assertEqual(r2.stdout.strip(), "disabled")


class TestEapAmd30012Path(unittest.TestCase):
    """PR#27 的 AMD30012 EAP 补丁副本必须落在 /home 持久路径，且不与 B 区共享副本同名。

    mcu_mod.legacy_cleanup() 每轮都会卸载 /var/car-menu 的挂载并 rm -rf 整个目录，
    放 /var 会被自己清掉（EAP 重启循环保护失效）。
    """

    def test_amd30012_uses_home_copy_and_not_legacy_dir(self):
        import eap_mod
        cmds = []

        def fake(cmd, timeout=60):
            cmds.append(cmd)
            return True, "AMD30012", ""

        with mock.patch.object(eap_mod, "ssh_ok", side_effect=fake):
            ok, det = eap_mod._amd30012_prepare()
        self.assertTrue(ok)
        self.assertEqual(len(cmds), 1)
        c = cmds[0]
        self.assertNotIn("/var/car-menu", c)
        self.assertIn(eap_mod.AMD30012_COPY, c)
        self.assertTrue(eap_mod.AMD30012_COPY.startswith("/home/tesla/car-menu/"))
        self.assertNotEqual(eap_mod.AMD30012_COPY,
                            car_patch.FILES["CU"]["copy"])  # 不与 summon 组共享副本同名
        self.assertIn("mkdir -p /home/tesla/car-menu", c)
        self.assertIn("mount --bind", c)

        cmds2 = []

        def fake2(cmd, timeout=60):
            cmds2.append(cmd)
            return True, "AMD30012", ""

        with mock.patch.object(eap_mod, "ssh_ok", side_effect=fake2):
            eap_mod._amd30012_restore()
        self.assertNotIn("/var/car-menu", cmds2[0])
        self.assertIn(eap_mod.AMD30012_COPY, cmds2[0])


class TestUpstreamV1111Pr40Selective(unittest.TestCase):
    """上游 v1.1.11（PR #40 / 6b1914d / 9a6e79a）选择性合并的回归：
    - 非 AMD 300.12 的 EAP 必须 summon「配置变化不自动重启」补丁已挂载（预检，不写 DataValue）
    - drivemodes 组同样要求 summon 已挂载（FEATURE_autoshiftDREnabled 会触发配置处理）
    - 服务健康检查（两次同 PID + 明确 run: 状态），不稳定则回滚
    - SR：200.11 / AMD 300.12 同一个 orig profile（alt_libs 认两个原版 lib 哈希）
    - restore 固定先 summon 再其它库组
    """

    @staticmethod
    def _guard(state="on", mounted=True):
        return {"ok": True, "groups": {"summon": {"state": state, "mounted": mounted},
                                       "noelon": {"state": "off"}}}

    def test_eap_apply_aborts_before_data_values_without_summon_guard(self):
        with mock.patch.object(eap_mod, "tunnel_up", return_value=True), \
                mock.patch.object(eap_mod, "_amd30012_prepare", return_value=(False, "OTHER")), \
                mock.patch.object(car_patch, "status", return_value=self._guard("off", False)), \
                mock.patch.object(eap_mod, "ssh_ok") as remote:
            result = eap_mod.apply()
        self.assertFalse(result["ok"])
        self.assertIn("必须先确认 summon", result["msg"])
        remote.assert_not_called()

    def test_eap_apply_amd30012_skips_summon_guard(self):
        # AMD 300.12 走精确 SHA 的 restartProcess 补丁，不要求 summon
        with mock.patch.object(eap_mod, "tunnel_up", return_value=True), \
                mock.patch.object(eap_mod, "_amd30012_prepare",
                                  return_value=(True, "AMD30012")), \
                mock.patch.object(car_patch, "status",
                                  return_value=self._guard("off", False)), \
                mock.patch.object(eap_mod, "ssh_ok", return_value=(True, "other", "")) as remote:
            result = eap_mod.apply()
        # 预检通过：已发出远端命令（后续步骤失败不是因为预检拦下）
        self.assertTrue(remote.called)
        steps = {s["step"]: s for s in result["steps"]}
        self.assertTrue(steps["AMD 300.12 重启补丁预检"]["ok"])

    def test_eap_keepalive_renders_autopilotbase_only_for_amd30012(self):
        self.assertIn("VAPI_autopilotBase=Enhanced", eap_mod._features_str(True))
        self.assertNotIn("VAPI_autopilotBase", eap_mod._features_str(False))
        kv_true = [l for l in eap_mod._keepalive_rendered(True).splitlines()
                   if "for kv in" in l][0]
        kv_false = [l for l in eap_mod._keepalive_rendered(False).splitlines()
                    if "for kv in" in l][0]
        self.assertIn("VAPI_autopilotBase=Enhanced", kv_true)
        self.assertNotIn("VAPI_autopilotBase", kv_false)

    def test_camera_apply_aborts_before_remote_writes_without_summon_guard(self):
        with mock.patch.object(mcu_mod, "tunnel_up", return_value=True), \
                mock.patch.object(car_patch, "status", return_value=self._guard("off", False)), \
                mock.patch.object(mcu_mod, "ssh_ok") as remote:
            result = mcu_mod.apply()
        self.assertFalse(result["ok"])
        self.assertIn("先启用", result["msg"])
        remote.assert_not_called()

    def test_camera_apply_noelon_conflict_follows_target_list(self):
        # 本地 noelon 的桩清单仍含 hermes-livestream → 它开着时 A 区按清单判冲突、拦下；
        # 若清单不含该服务则放行（不是按 noelon 状态一刀切）。
        self.assertIn(mcu_mod.HERMES_SVC, car_patch.NOELON_SVCS)
        guard = {"ok": True, "groups": {"summon": {"state": "on", "mounted": True},
                                        "noelon": {"state": "on"}}}
        with mock.patch.object(mcu_mod, "tunnel_up", return_value=True), \
                mock.patch.object(car_patch, "status", return_value=guard), \
                mock.patch.object(mcu_mod, "ssh_ok") as remote:
            res = mcu_mod.apply()
        self.assertFalse(res["ok"])
        self.assertIn("冲突", res["msg"])
        remote.assert_not_called()
        # 目标清单不含 hermes-livestream 时：noelon 开着也放行
        with mock.patch.object(mcu_mod, "tunnel_up", return_value=True), \
                mock.patch.object(car_patch, "status", return_value=guard), \
                mock.patch.object(car_patch, "NOELON_SVCS",
                                  [s for s in car_patch.NOELON_SVCS
                                   if s != mcu_mod.HERMES_SVC]), \
                mock.patch.object(mcu_mod, "ssh_ok", return_value=(True, "ok", "")) as remote2:
            mcu_mod.apply()
        self.assertTrue(remote2.called)

    def test_drivemodes_requires_summon_mounted(self):
        calls = []
        with mock.patch.object(car_patch, "status",
                               return_value=self._guard("off", False)), \
                mock.patch.object(car_patch.mcu_mod, "xpin_off",
                                  side_effect=lambda: calls.append("xpin") or (True, "ok", [])):
            res = car_patch.apply_lib("drivemodes")
        self.assertFalse(res["ok"])
        self.assertIn("自动换挡未启用", res["msg"])
        self.assertEqual(calls, [])   # 预检在关 xpin / 改副本之前

    def test_service_health_requires_same_pid_across_samples(self):
        self.assertTrue(mcu_mod._service_is_running(
            "run: q: (pid 7) 10s\nrun: q: (pid 7) 15s\nSERVICE_STABLE\n"))
        self.assertFalse(mcu_mod._service_is_running(
            "run: q: (pid 7) 10s\nrun: q: (pid 8) 1s\nSERVICE_UNSTABLE\n"))
        cmd = mcu_mod._service_health_command("qtcar-carserver")
        self.assertIn("P1=", cmd)
        self.assertIn("P2=", cmd)
        self.assertIn("SERVICE_UNSTABLE", cmd)

    def test_sr_amd30012_shares_orig_profile_with_20011(self):
        import sr_enhance as SR
        self.assertIs(SR.detect_lib_profile(SR.ORIG_LIB), SR.PROFILE_ORIG)
        self.assertIs(SR.detect_lib_profile(SR.AMD30012_ORIG_LIB), SR.PROFILE_ORIG)
        self.assertEqual(SR.detect_zip_profile(SR.ORIG_ZIP).get("id"), "orig")
        info = SR.detect_build_info(SR.AMD30012_ORIG_LIB, SR.ORIG_ZIP, 2288504, 125466891)
        self.assertTrue(info["supported"])
        self.assertEqual(info["profile"]["id"], "orig")

    def test_restore_orders_summon_before_drivemodes(self):
        import restore
        order = []
        fake_state = {"groups": ["drivemodes", "summon", "vent"]}
        with mock.patch.object(restore.trs_state, "get", return_value=fake_state), \
                mock.patch.object(restore.mcu_mod, "tunnel_up", return_value=True), \
                mock.patch.object(restore.mcu_mod, "legacy_cleanup",
                                  return_value={"ok": True, "mounts": [], "removed": False}), \
                mock.patch.object(restore, "_detect_custom", return_value={}), \
                mock.patch.object(restore.car_patch, "apply_lib",
                                  side_effect=lambda g, restart=False: (
                                      order.append(g) or {"ok": True, "msg": "ok",
                                                          "services": ["qtcar"]})), \
                mock.patch.object(restore, "_restart_services_once",
                                  return_value={"ok": True, "msg": "ok"}):
            restore.restore()
        self.assertEqual(order[0], "summon")
        self.assertLess(order.index("summon"), order.index("drivemodes"))

    def test_eap_revert_restore_keys_include_autopilotbase(self):
        seen = []

        def fake_revert_ssh(cmd, timeout=90):
            seen.append(cmd)
            if "echo stopped" in cmd:
                return True, "stopped\n", ""
            if "echo restored" in cmd:
                return True, "RESTORED VAPI_autopilot\nRESTORED VAPI_autopilotBase\nrestored\n", ""
            if "echo done" in cmd:
                return True, "done\n", ""
            return True, "ok\n", ""

        with mock.patch.object(eap_mod, "tunnel_up", return_value=True), \
                mock.patch.object(eap_mod, "ssh_ok", side_effect=fake_revert_ssh), \
                mock.patch.object(eap_mod, "_remove_autostart_hook", return_value=(True, "removed")), \
                mock.patch("trs_state.set_flag"):
            rres = eap_mod.revert()
        restore_cmd = [c for c in seen if "echo restored" in c][0]
        self.assertIn("VAPI_autopilotBase", restore_cmd)
        self.assertTrue(rres["ok"], rres)

    def test_mac_windows_scripts_stay_identical(self):
        for name in ("eap_mod.py", "mcu_mod.py", "car_patch.py", "restore.py",
                     "sr_enhance.py", "tesla_groups.py"):
            with open(os.path.join(MAC_DIR, name), "rb") as f1, \
                    open(os.path.join(WIN_DIR, name), "rb") as f2:
                self.assertEqual(f1.read(), f2.read(), name)


if __name__ == "__main__":
    unittest.main()
