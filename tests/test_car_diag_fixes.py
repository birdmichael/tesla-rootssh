#!/usr/bin/env python3
"""实车诊断（2026.26.200.11 fsd-cn）发现问题的回归测试。

覆盖：
  1. sr_enhance.status() 在无 xpin 固件（XP=NA）下 xpin_off 应为 True；
  2. mcu_mod.status() 的 webcam_full_ready 区分 B 区挂载 VAPI 与真实开启能力全放开；
  3. model_manager 识别 C 区 SR 增强挂载的 ap_visualization.zip，不误报自定义模型且
     action_factory() 拒绝误卸 SR 资源包；
  4. fixip.template.sh 与 lvm/ssh_agent.sh 提高 sshd MaxStartups/MaxSessions 防止限流丢连接；
  5. car_config.py 放宽 Tailscale 高延迟隧道超时；
  6. reapply_all.sh 委托 restore.py --restore，不硬写冲突的 FEATURE_fullSelfDriving；
  7. mac/ 与 win/scripts/ 共享文件逐字节一致。
"""
import base64
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

# Narrow test selections may skip the early discovery module.
if __package__:
    from . import test_000_transport_guard
else:
    import test_000_transport_guard

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MAC_DIR = os.path.join(ROOT, "mac")
WIN_SCRIPTS = os.path.join(ROOT, "win", "scripts")
sys.path.insert(0, MAC_DIR)

import car_patch  # noqa: E402
import eap_mod  # noqa: E402
import mcu_mod  # noqa: E402
import model_manager as mm  # noqa: E402
import restore as RS  # noqa: E402
import sr_enhance as SR  # noqa: E402
import tesla_groups  # noqa: E402


class TestCarDiagFixes(unittest.TestCase):
    def test_sr_status_xpin_off_accepts_na_and_zero(self):
        base = {
            "SZ": str(SR.FSD_CN_LIB_NEW_SIZE),
            "SZ2": str(SR.FSD_CN_ZIP_NEW_SIZE),
            "SH1": SR.FSD_CN_NEW_LIB,
            "SH2": "bb" * 32,
            "MTA": "1",
            "MTB": "1",
            "SV": "run: apviz: (pid 1) 10s",
        }
        for xp, expect in (("NA", True), ("0", True), ("1", False), ("", False)):
            st = dict(base, XP=xp)
            with mock.patch.object(SR, "tunnel_up", return_value=True), \
                    mock.patch.object(SR, "_stat_raw", return_value=(st, "")), \
                    mock.patch.object(SR, "_probe_patched_lib", return_value=True), \
                    mock.patch.object(SR, "_junc_state", return_value=(0, "")):
                r = SR.status()
            self.assertTrue(r["ok"])
            self.assertEqual(r["flags"]["xpin_off"], expect, f"XP={xp!r}")

    def test_mcu_status_webcam_full_ready_requires_state_not_just_vapi_mount(self):
        # 模拟实车状态：A 区 mcu + B 区 extras/drivemodes（三库均挂载，但未开 webcam_full）
        probe = "\n".join([
            "__BEGIN__",
            "xpin=NA",
            "bin=20882064",
            "patched=20882064",
            "mounted=yes",
            "flag=yes",
            "svc=run: qtcar-carserver: (pid 1) 100s",
            "sv=10",
            "hlmount=yes",
            "hlrun=run: hermes-livestream: (pid 2) 100s",
            'camdv="true"',
            "vapim=yes",
            "__END__",
        ])

        def fake_ssh_ok(cmd, timeout=90):
            if "__BEGIN__" in cmd:
                return True, probe, ""
            if "libQtCarGUI" in cmd:
                return True, "1\n", ""
            return True, "", ""

        with mock.patch.object(mcu_mod, "tunnel_up", return_value=True), \
                mock.patch.object(mcu_mod, "ssh_ok", side_effect=fake_ssh_ok), \
                mock.patch.object(mcu_mod, "_gui_meta", return_value={}), \
                mock.patch.object(mcu_mod, "gui_guard_active", return_value=True), \
                mock.patch.object(mcu_mod, "_noflash_ready", return_value=True):
            with mock.patch.object(mcu_mod, "webcam_full_active", return_value=False):
                r_off = mcu_mod.status()
            with mock.patch.object(mcu_mod, "webcam_full_active", return_value=True):
                r_on = mcu_mod.status()

        self.assertTrue(r_off["ok"])
        self.assertTrue(r_off["flags"]["xpin_off"])
        self.assertFalse(r_off["flags"]["webcam_full_ready"])
        self.assertTrue(r_on["flags"]["webcam_full_ready"])

    def test_model_manager_distinguishes_sr_zip_mount(self):
        self.assertTrue(mm._is_sr_zip_mount("/tesla/car-menu/ap_visualization.patch"))
        self.assertTrue(mm._is_sr_zip_mount("/home/tesla/car-menu/ap_visualization.patch"))
        self.assertTrue(mm._is_sr_zip_mount("/car-menu/ap_visualization.patch"))
        self.assertTrue(mm._is_sr_zip_mount("/tesla/car-menu/ap_visualization.new"))
        self.assertFalse(mm._is_sr_zip_mount("/thirdparty/apviz-models/data/models/f1.zip"))
        self.assertFalse(mm._is_sr_zip_mount(""))

        state = {"active": "", "fullscreen_ui": True}
        b64 = base64.b64encode(json.dumps(state).encode()).decode()
        probe_sr = "\n".join([
            "ARCH=x86_64", "INSTALLED=1", "HELPER=1", "RUNNING=1",
            "REGISTERED=1", "MODEL_MOUNTED=1",
            "MODEL_MOUNT_SRC=/tesla/car-menu/ap_visualization.patch",
            "VERSION=0.2.0", "STATE_B64=" + b64,
            "APVIZ_SVC=run: apviz: (pid 1) 10s", "QTCAR_PID=791", "",
        ])
        helper_out = json.dumps({"ok": True, "kind": "opens", "expanded": True,
                                 "runtime": True, "state": True, "message": "ok"})

        def ssh_sr(cmd, timeout=90):
            return 0, (helper_out if "mcu2ctl fullscreen status" in cmd else probe_sr), ""

        with mock.patch.object(mm.mcu_mod, "tunnel_up", return_value=True), \
                mock.patch.object(mm.mcu_mod, "ssh", side_effect=ssh_sr):
            s = mm._status_dict()
        self.assertTrue(s["ok"])
        self.assertFalse(s["model_mounted"])
        self.assertTrue(s["sr_zip_mounted"])
        self.assertIn("原厂 3D 模型", s["msg"])
        self.assertIn("SR 增强", s["msg"])

        # 非 SR 源挂载时仍识别为自定义模型
        probe_custom = probe_sr.replace(
            "MODEL_MOUNT_SRC=/tesla/car-menu/ap_visualization.patch",
            "MODEL_MOUNT_SRC=/thirdparty/apviz-models/data/models/f1.zip",
        )

        def ssh_custom(cmd, timeout=90):
            return 0, (helper_out if "mcu2ctl fullscreen status" in cmd else probe_custom), ""

        with mock.patch.object(mm.mcu_mod, "tunnel_up", return_value=True), \
                mock.patch.object(mm.mcu_mod, "ssh", side_effect=ssh_custom):
            s2 = mm._status_dict()
        self.assertTrue(s2["model_mounted"])
        self.assertFalse(s2["sr_zip_mounted"])

    def test_model_manager_factory_refuses_to_unmount_sr_zip(self):
        st = {
            "ok": True, "installed": True, "helper": True, "running": True,
            "registered": True, "model_mounted": False, "sr_zip_mounted": True,
        }
        with mock.patch.object(mm.mcu_mod, "tunnel_up", return_value=True), \
                mock.patch.object(mm, "_status_dict", return_value=st), \
                mock.patch.object(mm.mcu_mod, "ssh") as mssh:
            r = mm.action_factory()
        self.assertFalse(r["ok"])
        self.assertIn("SR 增强", r["msg"])
        mssh.assert_not_called()

    def test_sshd_configs_raise_maxstartups_and_maxsessions(self):
        for rel in ("fixip.template.sh", os.path.join("lvm", "ssh_agent.sh")):
            for base in (MAC_DIR, WIN_SCRIPTS):
                path = os.path.join(base, rel)
                with open(path, encoding="utf-8") as f:
                    txt = f.read()
                self.assertIn("MaxStartups 30:30:100", txt, path)
                self.assertIn("MaxSessions 20", txt, path)

    def test_car_config_timeouts_relaxed_for_tailscale(self):
        for path in (os.path.join(MAC_DIR, "car_config.py"),
                     os.path.join(WIN_SCRIPTS, "car_config.py")):
            with open(path, encoding="utf-8") as f:
                txt = f.read()
            self.assertIn('"ConnectTimeout=10"', txt, path)
            self.assertIn('ssh_run("echo __OK__", timeout=12)', txt, path)
            self.assertIn("timeout=45)", txt, path)

    def test_reapply_all_delegates_to_restore_without_fsd_flags(self):
        path = os.path.join(ROOT, "reapply_all.sh")
        with open(path, encoding="utf-8") as f:
            txt = f.read()
        self.assertIn("restore.py --restore", txt)
        self.assertNotIn("car_config.py --write", txt)
        self.assertNotIn("--id fsd", txt)

    def test_webcam_full_includes_webcam_interior_only_mode_false(self):
        calls = []

        def fake_patch(copy, syms, skip_names=frozenset(), false_names=frozenset()):
            calls.append((copy, [n for n, _ in syms], set(skip_names), set(false_names)))
            return {"ok": True, "written": [{"name": "x", "off": 0, "ok": True, "bytes": "b001c39090"}],
                    "skipped": [], "missing": []}, None

        def fake_ssh_ok(cmd, timeout=90):
            if "__MI0__" in cmd:
                return True, "__MI0__\n1 1 0:1 / / rw - ext4 /dev/root rw\n__MI0E__\nLD 0\n", ""
            if "__CM__" in cmd:
                return True, "__CM__\n__MB__\n{}\n__ME__\n__CE__\n", ""
            if cmd.startswith("test -f "):
                return True, "ok\n", ""
            if "awk -v t=" in cmd and "{print 1}" in cmd:
                return True, "", ""
            if "sv status " in cmd and "sv start" not in cmd and "sv restart" not in cmd:
                return True, "down: svc\n", ""
            if "mkdir -p /home/tesla/car-menu" in cmd:
                return True, "ok\n", ""
            if "mount --bind" in cmd:
                return True, "mounted\n", ""
            if "remote_photobooth_enabled" in cmd:
                return True, "created\n", ""
            if "/usr/local/bin/sdv" in cmd:
                return True, "sdv_ok\n", ""
            return True, "ok\n", ""

        with mock.patch.object(mcu_mod, "tunnel_up", return_value=True), \
                mock.patch.object(mcu_mod, "xpin_off", return_value=(True, "ok", True)), \
                mock.patch.object(mcu_mod, "ssh_ok", side_effect=fake_ssh_ok), \
                mock.patch.object(mcu_mod, "_patch_sym_entries", side_effect=fake_patch), \
                mock.patch.object(mcu_mod, "note_state"):
            res = mcu_mod.apply_webcam_full(do_restart=False, defer_restart=True)

        self.assertTrue(res["ok"], res)
        self.assertEqual(len(calls), 3)
        for copy, names, _skip, falses in calls:
            self.assertIn("webcamInteriorOnlyMode", names, copy)
            self.assertIn("webcamInteriorOnlyMode", falses, copy)

    def test_patch_sym_entries_writes_false_and_skips_missing_optional_only(self):
        writes = []

        def fake_sym_off(_path, _lay, sym, n=32):
            if sym == "_ZN12VehicleUtils21hasWebcamCapabilitiesEv":
                return {"off": 0x100, "old": "5553488d6424", "size": 32}, None
            if sym == "_ZN12VehicleUtils22webcamInteriorOnlyModeEv":
                return {"off": 0x200, "old": "41545553488d", "size": 32}, None
            return None, "not found"

        def fake_ssh_ok(cmd, timeout=90):
            if "dd of=" in cmd:
                writes.append(cmd)
                return True, "", ""
            if "echo P0" in cmd:
                return True, "P0 b001c39090\nP1 b000c39090\n", ""
            return True, "", ""

        targets = [
            ("hasWebcamCapabilities", "_ZN12VehicleUtils21hasWebcamCapabilitiesEv"),
            ("webcamInteriorOnlyMode", "_ZN12VehicleUtils22webcamInteriorOnlyModeEv"),
        ]
        with mock.patch.object(mcu_mod, "_elf_layout", return_value={"segs": [], "secs": {}}), \
                mock.patch.object(mcu_mod, "_sym_off", side_effect=fake_sym_off), \
                mock.patch.object(mcu_mod, "ssh_ok", side_effect=fake_ssh_ok):
            pr, err = mcu_mod._patch_sym_entries("/tmp/bin", targets,
                                                 false_names=mcu_mod.WEBCAM_OPT_FALSE_NAMES)
        self.assertIsNone(err)
        self.assertTrue(pr["ok"], pr)
        self.assertIn("\\xb0\\x01\\xc3\\x90\\x90", writes[0])
        self.assertIn("\\xb0\\x00\\xc3\\x90\\x90", writes[0])

        # 可选符号 webcamInteriorOnlyMode 缺失时跳过不中止
        def fake_sym_missing_opt(_path, _lay, sym, n=32):
            if sym == "_ZN12VehicleUtils21hasWebcamCapabilitiesEv":
                return {"off": 0x100, "old": "5553488d6424", "size": 32}, None
            return None, "missing opt"

        def fake_ssh_opt(cmd, timeout=90):
            if "echo P0" in cmd:
                return True, "P0 b001c39090\n", ""
            return True, "", ""

        with mock.patch.object(mcu_mod, "_elf_layout", return_value={"segs": [], "secs": {}}), \
                mock.patch.object(mcu_mod, "_sym_off", side_effect=fake_sym_missing_opt), \
                mock.patch.object(mcu_mod, "ssh_ok", side_effect=fake_ssh_opt):
            pr2, err2 = mcu_mod._patch_sym_entries("/tmp/bin", targets,
                                                   false_names=mcu_mod.WEBCAM_OPT_FALSE_NAMES)
        self.assertIsNone(err2)
        self.assertTrue(pr2["ok"], pr2)
        self.assertEqual(pr2["missing"], [])
        self.assertEqual(pr2["skipped"], [{"name": "webcamInteriorOnlyMode", "status": "skip(optional)"}])

    def test_apply_restores_webcam_full_on_patched_qtcarserver(self):
        cmds = []
        patches = [{"id": 1, "what": "x", "offset": 0, "old": "00", "new": "b001c39090"}]
        patch_calls = []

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

        def fake_patch(path, targets, skip_names=frozenset(), false_names=frozenset()):
            patch_calls.append((path, [n for n, _ in targets], set(false_names)))
            return {"ok": True, "written": [{"name": "a", "off": 1, "ok": True, "bytes": "b001c39090"}],
                    "skipped": [], "missing": []}, None

        def fake_state_flag(k):
            return k == "webcam_full"

        with mock.patch.object(mcu_mod, "tunnel_up", return_value=True), \
                mock.patch.object(mcu_mod, "legacy_cleanup", return_value={"ok": True, "mounts": [], "removed": False}), \
                mock.patch.object(mcu_mod, "ssh_ok", side_effect=fake_ssh_ok), \
                mock.patch.object(mcu_mod, "xpin_off", return_value=(True, "ok", True)), \
                mock.patch.object(mcu_mod, "apply_gui", return_value=([{"step": "GUI", "ok": True}], [], True)), \
                mock.patch.object(mcu_mod, "apply_live", return_value=([{"step": "Live", "ok": True}], True)), \
                mock.patch.object(mcu_mod, "_state_flag", side_effect=fake_state_flag), \
                mock.patch.object(mcu_mod, "_patch_sym_entries", side_effect=fake_patch), \
                mock.patch.object(mcu_mod, "note_state"):
            res = mcu_mod.apply(patches=patches, do_restart=False, defer_restart=False)

        self.assertTrue(res["ok"], res)
        self.assertEqual(len(patch_calls), 1)
        self.assertEqual(patch_calls[0][0], mcu_mod.PATCHED)
        self.assertIn("hasWebcamCapabilities", patch_calls[0][1])
        self.assertIn("webcamSupportsSummon", patch_calls[0][1])
        self.assertIn("webcamInteriorOnlyMode", patch_calls[0][1])
        self.assertIn("webcamInteriorOnlyMode", patch_calls[0][2])
        self.assertTrue(any("remote_photobooth_enabled" in c for c in cmds), cmds)

    def test_eap_keepalive_single_ldvs_snapshot_and_empty_guard(self):
        ka = eap_mod._keepalive_rendered()
        with tempfile.TemporaryDirectory() as td:
            ldvs_bin = os.path.join(td, "ldvs")
            sdv_bin = os.path.join(td, "sdv")
            ldvs_calls = os.path.join(td, "ldvs.calls")
            sdv_calls = os.path.join(td, "sdv.calls")
            ldvs_data = os.path.join(td, "ldvs.data")
            snap_prefix = os.path.join(td, "eap.snap.")
            orig_prefix = os.path.join(td, "eap.orig.")

            with open(ldvs_bin, "w", encoding="utf-8") as f:
                f.write(f'#!/bin/sh\necho 1 >> "{ldvs_calls}"\ncat "{ldvs_data}"\n')
            with open(sdv_bin, "w", encoding="utf-8") as f:
                f.write(f'#!/bin/sh\necho "$1=$2" >> "{sdv_calls}"\n')
            os.chmod(ldvs_bin, 0o755)
            os.chmod(sdv_bin, 0o755)

            script = os.path.join(td, "eap-keepalive.sh")
            src = (ka.replace(eap_mod.EAP_DIR, td)
                     .replace(eap_mod.EAP_PID, os.path.join(td, "ka.pid"))
                     .replace(eap_mod.LDVS, ldvs_bin)
                     .replace(eap_mod.SDV, sdv_bin)
                     .replace("/tmp/eap.snap.", snap_prefix)
                     .replace("/tmp/eap.orig.", orig_prefix))
            with open(script, "w", encoding="utf-8") as f:
                f.write(src)
            os.chmod(script, 0o755)

            # 1) 正常快照：每轮只调用 1 次 ldvs，只写回不匹配的开关，并记录 original.properties
            with open(ldvs_data, "w", encoding="utf-8") as f:
                f.write("\n".join([
                    "VAPI_autopilot,Enhanced",
                    "FEATURE_dasLaneSupportSystemEnabled,true",
                    "FEATURE_dasDriveOnNavEnabled,false",
                    "FEATURE_dasDriveOnNavMapsOkay,true",
                    "FEATURE_enableTeslaLanePositionAlgo,true",
                    "FEATURE_useWayLaneProb,true",
                    "FEATURE_actuallySmartSummonEnabled,true",
                    "FEATURE_teslaAutoparkDisabled,true",
                    "GUI_actuallySmartSummonAvailable,true",
                    "VAPI_autopilotBase,Basic",
                ]) + "\n")
            p = subprocess.run(["/bin/sh", script, "--once"], capture_output=True, text=True)
            self.assertEqual(p.returncode, 0, p.stderr)
            with open(ldvs_calls, encoding="utf-8") as f:
                self.assertEqual(len(f.read().splitlines()), 1, "每轮应只调 1 次 ldvs")
            with open(sdv_calls, encoding="utf-8") as f:
                writes = f.read().splitlines()
            # AMD 300.12：keepalive 同时把 VAPI_autopilotBase 保持 Enhanced（EAP_FEATURES 新增项）
            self.assertEqual(writes, [
                "FEATURE_dasDriveOnNavEnabled=true",
                "FEATURE_teslaAutoparkDisabled=false",
                "VAPI_autopilotBase=Enhanced",
            ])
            self.assertTrue(os.path.getsize(os.path.join(td, "original.properties")) > 0)
            self.assertEqual([n for n in os.listdir(td) if n.startswith("eap.snap.")], [])

            # 2) QtCarDvServer 重启导致 ldvs 返回空：直接跳过，不写 sdv、不消耗 VAPI 退避次数
            open(ldvs_data, "w").close()
            open(sdv_calls, "w").close()
            p2 = subprocess.run(["/bin/sh", script, "--once"], capture_output=True, text=True)
            self.assertEqual(p2.returncode, 0, p2.stderr)
            with open(sdv_calls, encoding="utf-8") as f:
                self.assertEqual(f.read().strip(), "")
            self.assertFalse(os.path.exists(os.path.join(td, ".vapi.retry")))

    def test_revwatch_skips_private_ips_over_cellular_and_allows_wifi_or_wan(self):
        for rel in ("fixip.template.sh", os.path.join("lvm", "ssh_agent.sh")):
            for base in (MAC_DIR, WIN_SCRIPTS):
                with open(os.path.join(base, rel), encoding="utf-8") as f:
                    txt = f.read()
                self.assertIn("is_priv()", txt, rel)
                self.assertIn("route_dev()", txt, rel)
                self.assertIn("eth0.2|eth0.2:*|rmnet*|wwan*|ppp*", txt, rel)

        with open(os.path.join(MAC_DIR, "fixip.template.sh"), encoding="utf-8") as f:
            tpl = f.read()
        m_priv = re.search(r"is_priv\(\) \{.*?\n\}", tpl, re.S)
        m_rdev = re.search(r"route_dev\(\) \{.*?\n\}", tpl, re.S)
        self.assertIsNotNone(m_priv)
        self.assertIsNotNone(m_rdev)

        with tempfile.TemporaryDirectory() as td:
            fake_bin = os.path.join(td, "bin")
            os.makedirs(fake_bin)
            fake_ip = os.path.join(fake_bin, "ip")
            with open(fake_ip, "w", encoding="utf-8") as f:
                f.write("""#!/bin/sh
if [ "$1" = "route" ] && [ "$2" = "get" ]; then
  case "$3" in
    192.168.3.1|172.20.10.10|10.0.0.5)
      echo "$3 via 192.168.20.1 dev eth0.2 src 192.168.20.2" ;;
    192.168.1.99)
      echo "$3 dev wlan0 src 192.168.1.50" ;;
    1.2.3.4)
      echo "$3 via 192.168.20.1 dev eth0.2 src 192.168.20.2" ;;
    *)
      exit 2 ;;
  esac
fi
""")
            os.chmod(fake_ip, 0o755)
            probe = os.path.join(td, "probe.sh")
            with open(probe, "w", encoding="utf-8") as f:
                f.write("#!/bin/sh\n" + m_priv.group(0) + "\n" + m_rdev.group(0) + "\n" + """
for H in 192.168.3.1 172.20.10.10 10.0.0.5 192.168.8.8 192.168.1.99 1.2.3.4; do
  DEV=""
  if is_priv "$H"; then
    DEV=$(route_dev "$H")
    case "$DEV" in
      ""|eth0.2|eth0.2:*|rmnet*|wwan*|ppp*) continue ;;
    esac
  fi
  echo "DIAL:$H:${DEV:-wan}"
done
""")
            env = dict(os.environ, PATH=fake_bin + ":" + os.environ.get("PATH", ""))
            r = subprocess.run(["/bin/sh", probe], capture_output=True, text=True, env=env)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(r.stdout.splitlines(), [
                "DIAL:192.168.1.99:wlan0",
                "DIAL:1.2.3.4:wan",
            ])

    def test_fullscreen_group_body_pattern_relocation(self):
        fs = tesla_groups.BY_ID["fullscreen"]
        self.assertEqual(len(fs["patches"]), 2)
        p0, p1 = fs["patches"]
        self.assertEqual(p0["sym"], "_ZN12VehicleUtils28supportsExtendedAutopilotVizEv")
        self.assertEqual(p0["new"], "b001c39090")
        self.assertEqual(p1["sym"], "_ZN12VehicleUtils45allowExtendedAutopilotVizForCurrentShiftStateEv")
        self.assertEqual(p1.get("body_pattern"), "cached_bool_true")
        self.assertEqual(len(bytes.fromhex(p1["old"])), 16)
        self.assertEqual(len(bytes.fromhex(p1["new"])), 16)

        # 换构建时按 cached_bool_true 扫描函数体精确定位，不破坏前部挡位逻辑
        prefix = bytes([0x90] * 0x40)
        cached_seq = bytes.fromhex("803d112233440074280fb6055566778884c0")
        suffix = bytes([0x0f, 0x85, 0x10, 0x00, 0x00, 0x00, 0xc3])
        fake_body = prefix + cached_seq + suffix
        saved = {}

        def fake_sym_off(_copy, _lay, sym, n=32):
            if sym == p0["sym"]:
                return {"off": 0x1000, "old": "55534883ec" + "00" * 27, "size": 64}, None
            return {"off": 0x2000, "old": "4154555348" + "00" * 27, "size": len(fake_body)}, None

        def fake_rd(_copy, off, n):
            if off == p1["off"]:
                return bytes([0x00] * n)  # 模拟非 fsd-cn 构建：内置偏移不匹配
            if off == 0x2000:
                return fake_body[:n]
            return None

        with mock.patch.object(car_patch, "_layout", return_value={}), \
                mock.patch.object(car_patch, "_file_sizes", return_value={"CG": "99999999"}), \
                mock.patch.object(car_patch, "_save_layout", side_effect=lambda x: saved.update(x) or True), \
                mock.patch.object(car_patch.mcu_mod, "_elf_layout", return_value={"secs": {}, "segs": []}), \
                mock.patch.object(car_patch.mcu_mod, "_sym_off", side_effect=fake_sym_off), \
                mock.patch.object(car_patch.mcu_mod, "_rd", side_effect=fake_rd):
            n, notes = car_patch._ensure_layout("fullscreen", ["CG"], force=True)

        self.assertEqual(n, 2, notes)
        fmap = saved["fullscreen"]["map"]
        self.assertEqual(fmap[car_patch._pkey(p0)], {"off": 0x1000, "old": "55534883ec"})
        self.assertEqual(fmap[car_patch._pkey(p1)], {
            "off": 0x2000 + 0x40,
            "old": cached_seq[:16].hex(),
        })

        # 函数体内不含模板时安全跳过重定位，不写错位置
        saved2 = {}
        with mock.patch.object(car_patch, "_layout", return_value={}), \
                mock.patch.object(car_patch, "_file_sizes", return_value={"CG": "99999999"}), \
                mock.patch.object(car_patch, "_save_layout", side_effect=lambda x: saved2.update(x) or True), \
                mock.patch.object(car_patch.mcu_mod, "_elf_layout", return_value={"secs": {}, "segs": []}), \
                mock.patch.object(car_patch.mcu_mod, "_sym_off", side_effect=fake_sym_off), \
                mock.patch.object(car_patch.mcu_mod, "_rd", return_value=bytes([0x90] * 64)):
            n2, notes2 = car_patch._ensure_layout("fullscreen", ["CG"], force=True)
        self.assertEqual(n2, 1)
        self.assertNotIn(car_patch._pkey(p1), saved2["fullscreen"]["map"])
        self.assertTrue(any("未找到缓存布尔判定模板" in s for s in notes2), notes2)

    def test_fullscreen_apply_revert_and_restore_expand(self):
        # restore() 在 groups 含 fullscreen 时自动调用 _restore_fullscreen_expand
        events = []
        with mock.patch.object(RS.mcu_mod, "tunnel_up", return_value=True), \
                mock.patch.object(RS.trs_state, "get", return_value={"groups": ["fullscreen"]}), \
                mock.patch.object(RS, "_detect_custom", return_value={"tailscale": False, "model": False, "allplay": False}), \
                mock.patch.object(RS.mcu_mod, "legacy_cleanup", return_value={"ok": True, "mounts": [], "removed": False}), \
                mock.patch.object(RS.car_patch, "apply_lib", side_effect=lambda g, restart=True: (
                    events.append(("apply", g, restart)),
                    {"ok": True, "msg": "ok", "services": ["qtcar"]},
                )[1]), \
                mock.patch.object(RS, "_restart_services_once", side_effect=lambda s: (
                    events.append(("restart", sorted(s))),
                    {"ok": True, "msg": "ok", "steps": []},
                )[1]), \
                mock.patch.object(RS.car_patch, "set_fullscreen_cluster", side_effect=lambda exp=True: (
                    events.append(("expand", exp)),
                    (True, "FS_OK Expanded"),
                )[1]):
            res = RS.restore()
        self.assertTrue(res["ok"], res)
        self.assertEqual(events, [
            ("apply", "fullscreen", False),
            ("restart", ["qtcar"]),
            ("expand", True),
        ])

    def test_boot_restore_script_safety_and_hook(self):
        import boot_restore as BR

        hashes = {k: ("%02x" % (i + 1)) * 32 for i, (k, _o, _c) in enumerate(BR.TARGETS)}
        script = BR.render_boot_restore(hashes)
        # 1) busybox/POSIX sh 语法合法
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "boot_restore.sh")
            with open(p, "w", encoding="utf-8") as f:
                f.write(script)
            r = subprocess.run(["/bin/sh", "-n", p], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)

        # 2) 关键安全防线：原子锁 + PID 锁、CPU1 隔离、xpin 安全关闭、remount 失败回滚、SR 成对回滚、原厂哈希校验、按需重启、EAP 尊重 disabled 且先停后清、AllPlay 自启
        self.assertIn("PIDF=/tmp/boot_restore.pid", script)
        self.assertIn("LOCKD=/tmp/boot_restore.lock", script)
        self.assertIn("trap 'cleanup; exit 143' HUP INT TERM", script)
        self.assertIn("/sys/fs/cgroup/cpuset/low_prio_ui/cgroup.procs", script)
        self.assertIn("/sys/kernel/security/xpin/enforce", script)
        self.assertIn("REMOUNT_EXEC_FAIL", script)
        self.assertIn("STILL_NOEXEC_FAIL", script)
        self.assertIn("SR_PAIR_ROLLBACK", script)
        self.assertIn("STOCK_HASH_MISMATCH", script)
        self.assertIn("no new mounts, skip service restart", script)
        self.assertIn("eap disabled sentinel present, skip", script)
        self.assertIn("EAP_IGNORE_BOOT_LOCK=1", script)
        self.assertIn("eap retry reset & relaunched", script)
        self.assertIn("allplay autostart launched", script)
        self.assertEqual(BR._parse_stock_hashes(script), {k.lower(): v for k, v in hashes.items()})

        # 3) fixip 钩子异步拉起（setsid + 立刻写 PID 防 EAP 抢跑）、位于 EAP 钩子与 exit 0 之前、幂等、自动补齐 low_prio_ui
        base = (
            "#!/bin/sh\n"
            "if [ -d /sys/fs/cgroup/memory/apps ]; then\n"
            "  echo $$ > /sys/fs/cgroup/memory/apps/cgroup.procs 2>/dev/null || true\n"
            "fi\n"
            "echo hi\n"
            "exit 0\n"
        )
        h1 = BR.apply_hook(base)
        self.assertEqual(h1, BR.apply_hook(h1))
        self.assertIn(BR.HOOK_BEGIN, h1)
        self.assertIn("setsid /bin/sh /home/tesla/car-menu/boot_restore.sh", h1)
        self.assertIn("echo $! > /tmp/boot_restore.pid", h1)
        self.assertIn("/sys/fs/cgroup/cpuset/low_prio_ui/cgroup.procs", h1)
        self.assertLess(h1.index("echo hi"), h1.index(BR.HOOK_BEGIN))
        self.assertLess(h1.index(BR.HOOK_BEGIN), h1.rindex("exit 0"))

        with_eap = base.replace(
            "exit 0\n",
            "%s\necho eap\n# === end eap-keepalive autostart ===\nexit 0\n" % BR.EAP_HOOK_BEGIN,
        )
        h2 = BR.apply_hook(with_eap)
        self.assertLess(h2.index(BR.HOOK_BEGIN), h2.index(BR.EAP_HOOK_BEGIN))

    def test_eap_apply_stops_old_daemon_before_clearing_vapi_and_waits_for_boot_restore(self):
        # 1) apply() 第一条命令必须先 kill 旧 PID，再 rm .vapi.gaveup（消除 TOCTOU 竞态）
        cmds = []

        once_out = ("VAPI_autopilot,Enhanced\nVAPI_autopilotBase,Enhanced\n"
                    "FEATURE_dasLaneSupportSystemEnabled,true\nFEATURE_dasDriveOnNavEnabled,true\n"
                    "FEATURE_dasDriveOnNavMapsOkay,true\nFEATURE_enableTeslaLanePositionAlgo,true\n"
                    "FEATURE_useWayLaneProb,true\nFEATURE_actuallySmartSummonEnabled,true\n"
                    "FEATURE_teslaAutoparkDisabled,false\n")
        guard = {"ok": True, "groups": {"summon": {"state": "on", "mounted": True}}}

        def fake_ssh_ok(cmd, timeout=90):
            cmds.append(cmd)
            if "echo ok" in cmd:
                return True, "ok", ""
            if "--once" in cmd:
                return True, once_out, ""
            if "echo launched" in cmd:
                return True, "launched", ""
            return True, "VAPI_autopilot,Enhanced\n", ""

        with mock.patch.object(eap_mod, "tunnel_up", return_value=True), \
                mock.patch.object(eap_mod, "ssh_ok", side_effect=fake_ssh_ok), \
                mock.patch.object(eap_mod, "_amd30012_prepare", return_value=(False, "OTHER")), \
                mock.patch("trs_state.set_flag", return_value=True), \
                mock.patch.object(eap_mod, "_install_autostart_hook", return_value=(True, "already")), \
                mock.patch.object(car_patch, "status", return_value=guard):
            res = eap_mod.apply(do_autostart=True)
        self.assertTrue(res["ok"], res)
        first = cmds[0]
        self.assertIn('kill "$P"', first)
        self.assertIn(".vapi.gaveup", first)
        self.assertLess(first.index('kill "$P"'), first.index(".vapi.gaveup"))

        # 2) keepalive 检测到 boot_restore.pid 存活时跳过本轮，不调 ldvs/sdv
        ka = eap_mod._keepalive_rendered()
        self.assertIn("/sys/fs/cgroup/cpuset/low_prio_ui/cgroup.procs", ka)
        with tempfile.TemporaryDirectory() as td:
            br_pid = os.path.join(td, "br.pid")
            with open(br_pid, "w", encoding="utf-8") as f:
                f.write(str(os.getpid()))
            ldvs_bin = os.path.join(td, "ldvs")
            ldvs_calls = os.path.join(td, "ldvs.calls")
            with open(ldvs_bin, "w", encoding="utf-8") as f:
                f.write(f'#!/bin/sh\necho 1 >> "{ldvs_calls}"\n')
            os.chmod(ldvs_bin, 0o755)
            script = os.path.join(td, "eap-keepalive.sh")
            src = (ka.replace(eap_mod.EAP_DIR, td)
                     .replace(eap_mod.EAP_PID, os.path.join(td, "ka.pid"))
                     .replace(eap_mod.LDVS, ldvs_bin)
                     .replace("/tmp/boot_restore.pid", br_pid))
            with open(script, "w", encoding="utf-8") as f:
                f.write(src)
            p = subprocess.run(["/bin/sh", script, "--once"], capture_output=True, text=True)
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertFalse(os.path.exists(ldvs_calls))

    def test_p0_p1_p2_audit_regressions(self):
        import trs_state
        import car_config
        import sr_enhance as SR

        # 1) trs_state: 瞬时 SSH 失败时绝不覆盖清空 .trs_state.json；正常写用原子 .tmp && mv -f
        written = []
        with mock.patch.object(trs_state, "_ssh_ok", return_value=(False, "", "timeout")), \
                mock.patch.object(trs_state, "put", side_effect=lambda d: written.append(d) or True):
            self.assertFalse(trs_state.set_flag("eap", True))
            self.assertFalse(trs_state.group("summon", True))
            self.assertFalse(trs_state.set_sr(2))
        self.assertEqual(written, [])

        put_cmds = []
        with mock.patch.object(trs_state, "_ssh_ok", side_effect=lambda c, timeout=30: (put_cmds.append(c) or (True, "ok", ""))):
            self.assertTrue(trs_state.put({"eap": 1}))
        self.assertIn(".trs_state.json.tmp", put_cmds[0])
        self.assertIn("mv -f", put_cmds[0])

        # 2) car_config: ldvs 非零退出或空输出不能污染 initial_config.json；write_item 单次 SSH 完成
        with mock.patch.object(car_config, "ssh_run",
                               return_value=(0, "__TRS_BEGIN__\n__TRS_LDVS_RC=1\n__TRS_END__\n", "")):
            vals, err = car_config.read_live()
        self.assertIsNone(vals)
        self.assertIn("rc=1", err)

        with tempfile.TemporaryDirectory() as td:
            with mock.patch.object(car_config, "BACKUP", td):
                car_config.save_initial({})
                self.assertFalse(os.path.exists(car_config.initial_path()))
                car_config.save_initial({"K": "V"})
                self.assertEqual(car_config.load_initial(), {"K": "V"})

        w_calls = []
        with tempfile.TemporaryDirectory() as td, \
                mock.patch.object(car_config, "BACKUP", td), \
                mock.patch.object(car_config, "ssh_run", side_effect=lambda c, timeout=30: (
                    w_calls.append(c),
                    (0, '__TRS_OLD="false"\n__TRS_SDV_BEGIN__\n\n__TRS_RC=0\n__TRS_SDV_END__\n__TRS_NOW="true"\n', ""),
                )[1]):
            wr = car_config.write_item("TEST_KEY", "true")
        self.assertTrue(wr["ok"], wr)
        self.assertEqual(len(w_calls), 1)
        self.assertEqual(wr["old"], "false")
        self.assertEqual(wr["now"], "true")

        # 3) mcu_mod: _noflash_ready 直接回读 BINPATH（兼容 boot_restore.sh 挂载 /home 副本）
        nf_cmds = []

        def fake_nf_ssh(cmd, timeout=30):
            nf_cmds.append(cmd)
            if "cat " + mcu_mod.NOFLASH_OFF in cmd:
                return True, "1234\n", ""
            if mcu_mod.BINPATH in cmd and "od -An -v -tx1" in cmd:
                return True, mcu_mod.HEADLIGHT_NEW + "\n", ""
            return True, "", ""

        with mock.patch.object(mcu_mod, "_is_mounted", return_value=True), \
                mock.patch.object(mcu_mod, "ssh_ok", side_effect=fake_nf_ssh):
            self.assertTrue(mcu_mod._noflash_ready())
        self.assertFalse(any(mcu_mod.PATCHED in c for c in nf_cmds), nf_cmds)

        # 4) mcu_mod.cleanup_stale_copies: GUI_GUARD 与 layout.json 受挂载状态保护
        cl_cmds = []
        with mock.patch.object(mcu_mod, "ssh_ok", side_effect=lambda c, timeout=180: (cl_cmds.append(c) or (True, "cleaned", ""))):
            r_cl = mcu_mod.cleanup_stale_copies(
                [{"orig": mcu_mod.VAPI_LIB, "copy": mcu_mod.VAPI_COPY, "fp": "1:2"}],
                {},
                (mcu_mod.CAR_MENU + "/layout.json", mcu_mod.GUI_GUARD, mcu_mod.NOFLASH_OFF),
            )
        self.assertTrue(r_cl["ok"])
        self.assertIn("if ! awk -v t=%s" % mcu_mod.GUI_LIB, cl_cmds[0])
        self.assertIn("layout.json", cl_cmds[0])

        # 5) eap_mod: record_orig 仅记录 EAP 管理的键，不记录无关 FEATURE_*；status 单次 ldvs
        ka = eap_mod._keepalive_rendered()
        self.assertNotIn("FEATURE_[A-Za-z0-9_]+", ka)
        self.assertIn("EAP_IGNORE_BOOT_LOCK", ka)
        self.assertIn("trap 'rm -f \"$PIDF\" \"$SNAP\" \"$ORIGTMP\"; exit 143' HUP INT TERM", ka)
        st_cmds = []
        with mock.patch.object(eap_mod, "tunnel_up", return_value=True), \
                mock.patch.object(eap_mod, "ssh_ok", side_effect=lambda c, timeout=40: (
                    st_cmds.append(c),
                    (True, "__B__\neapdir=yes\nka=yes\ndis=no\nhook=1\npid=1\nrunning=yes\nvapi=Enhanced\nsummon=true\nautopark=true\nvbase=Basic\nvretry=0\nvgaveup=no\n__E__\n", ""),
                )[1]):
            st = eap_mod.status()
        self.assertTrue(st["ok"])
        self.assertEqual(st_cmds[0].count(eap_mod.LDVS), 1)

        # 6) sr_enhance: _run_dd 使用 && 连接而非 ; 吞错，_stat_raw(with_hash=False) 跳过 sha256sum
        dd_cmds = []
        with mock.patch.object(SR, "ssh_ok", side_effect=lambda c, timeout=240: (dd_cmds.append(c) or (True, "__W__", ""))):
            ok_dd, _ = SR._run_dd("/tmp/a", [(0, b"aa"), (4, b"bb")])
        self.assertTrue(ok_dd)
        self.assertIn(" && ", dd_cmds[0])
        self.assertIn(" && echo __W__", dd_cmds[0])
        sr_stat_cmds = []
        with mock.patch.object(SR, "ssh_ok", side_effect=lambda c, timeout=60: (sr_stat_cmds.append(c) or (True, "__B__\nSZ 1\nSZ2 2\n__E__\n", ""))):
            SR._stat_raw(with_hash=False)
        self.assertNotIn("sha256sum", sr_stat_cmds[0])

        # 7) car/install.sh: PID 进程身份校验、/tmp/tailscaled.log、--no-logs-no-support 与 CPU1 隔离
        with open(os.path.join(os.path.dirname(MAC_DIR), "car", "install.sh"), encoding="utf-8") as f:
            inst = f.read()
        self.assertIn("ts_pid_alive()", inst)
        self.assertIn('LOG="/tmp/tailscaled.log"', inst)
        self.assertIn("--no-logs-no-support", inst)
        self.assertIn("/sys/fs/cgroup/cpuset/low_prio_ui/cgroup.procs", inst)

    def test_modified_shared_scripts_byte_identical_mac_win(self):
        for rel in (
            "sr_enhance.py",
            "lane_smooth_data.py",
            "mcu_mod.py",
            "car_patch.py",
            "tesla_groups.py",
            "restore.py",
            "boot_restore.py",
            "trs_state.py",
            "car_config.py",
            "model_manager.py",
            "eap_mod.py",
            "usb_mode_switch.py",
            "fixip.template.sh",
            os.path.join("lvm", "ssh_agent.sh"),
        ):
            with open(os.path.join(MAC_DIR, rel), "rb") as f1, \
                    open(os.path.join(WIN_SCRIPTS, rel), "rb") as f2:
                self.assertEqual(f1.read(), f2.read(), rel)


if __name__ == "__main__":
    unittest.main()
