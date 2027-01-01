#!/usr/bin/env python3
"""一键恢复：自定义组件（Tailscale / 车辆模型全屏 / AllPlay）检测与恢复。"""
import os
import sys
import unittest
from unittest import mock

# Narrow test selections may skip the early discovery module.
if __package__:
    from . import test_000_transport_guard
else:
    import test_000_transport_guard

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MAC_DIR = os.path.join(ROOT, "mac")
if MAC_DIR not in sys.path:
    sys.path.insert(0, MAC_DIR)

import restore  # noqa: E402
import model_manager  # noqa: E402


def _fake_legacy():
    return {"ok": True, "skipped": True, "mounts": [], "removed": False, "detail": ""}


def _lib_services(gid):
    return sorted({restore.car_patch.FILES[v]["svc"]
                   for v in restore.car_patch._group_vars(gid)})


class TestCustomDetection(unittest.TestCase):
    def test_detect_custom_parses_presence(self):
        out = "TAILSCALE=1\nALLPLAY=0\nMODEL=1\n"
        with mock.patch.object(restore.mcu_mod, "ssh_ok", return_value=(True, out, "")):
            d = restore._detect_custom()
        self.assertEqual(d, {"tailscale": True, "allplay": False, "model": True})

    def test_detect_custom_tunnel_failure_is_unknown(self):
        with mock.patch.object(restore.mcu_mod, "ssh_ok", return_value=(False, "", "down")):
            self.assertIsNone(restore._detect_custom())


class TestRestoreCustomPlan(unittest.TestCase):
    def test_restore_runs_custom_modules_even_without_state_file(self):
        called = []

        def fake(name):
            def _f():
                called.append(name)
                return {"ok": True, "msg": name + " ok"}
            return _f

        with mock.patch.object(restore.trs_state, "get", return_value={}), \
                mock.patch.object(restore.mcu_mod, "tunnel_up", return_value=True), \
                mock.patch.object(restore.mcu_mod, "legacy_cleanup", return_value=_fake_legacy()), \
                mock.patch.object(restore, "_detect_custom",
                                  return_value={"tailscale": True, "model": True, "allplay": True}), \
                mock.patch.object(restore, "_restore_tailscale", side_effect=fake("tailscale")), \
                mock.patch.object(restore, "_restore_model", side_effect=fake("model")), \
                mock.patch.object(restore, "_restore_allplay", side_effect=fake("allplay")):
            res = restore.restore()
        self.assertTrue(res["ok"], res)
        self.assertEqual(called, ["tailscale", "model", "allplay"])
        self.assertEqual(res["modules"], ["自定义 Tailscale", "自定义 车辆模型/全屏", "自定义 AllPlay"])

    def test_restore_skips_missing_custom_modules(self):
        called = []

        with mock.patch.object(restore.trs_state, "get", return_value={"groups": []}), \
                mock.patch.object(restore.mcu_mod, "tunnel_up", return_value=True), \
                mock.patch.object(restore.mcu_mod, "legacy_cleanup", return_value=_fake_legacy()), \
                mock.patch.object(restore, "_detect_custom",
                                  return_value={"tailscale": False, "model": False, "allplay": False}), \
                mock.patch.object(restore, "_restore_tailscale",
                                  side_effect=lambda: called.append("tailscale")) as m1, \
                mock.patch.object(restore, "_restore_model",
                                  side_effect=lambda: called.append("model")) as m2, \
                mock.patch.object(restore, "_restore_allplay",
                                  side_effect=lambda: called.append("allplay")) as m3:
            res = restore.restore()
        self.assertTrue(res["ok"], res)
        self.assertEqual(called, [])
        self.assertFalse(m1.called or m2.called or m3.called)

    def test_no_state_and_no_custom_returns_not_installed(self):
        with mock.patch.object(restore.trs_state, "get", return_value={}), \
                mock.patch.object(restore.mcu_mod, "tunnel_up", return_value=True), \
                mock.patch.object(restore, "_detect_custom",
                                  return_value={"tailscale": False, "model": False, "allplay": False}):
            res = restore.restore()
        self.assertFalse(res["ok"])
        self.assertIn("没有已安装记录", res["msg"])

    def test_restore_batches_lib_groups_and_restarts_once(self):
        events = []
        with mock.patch.object(restore.trs_state, "get",
                               return_value={"groups": ["theater", "summon"]}), \
                mock.patch.object(restore.mcu_mod, "tunnel_up", return_value=True), \
                mock.patch.object(restore.mcu_mod, "legacy_cleanup", return_value=_fake_legacy()), \
                mock.patch.object(restore, "_detect_custom", return_value={}), \
                mock.patch.object(restore.car_patch, "apply_lib",
                                  side_effect=lambda gid, restart=True: (
                                      events.append(("apply", gid, restart))
                                      or {"ok": True, "msg": gid, "steps": [],
                                          "services": _lib_services(gid)})), \
                mock.patch.object(restore, "_restart_services_once",
                                  side_effect=lambda svcs: (
                                      events.append(("restart", sorted(svcs)))
                                      or {"ok": True, "msg": "restarted", "steps": []})):
            res = restore.restore()
        self.assertTrue(res["ok"], res)
        # PR40/6b1914d：restore 固定把 summon 提前（drivemodes / EAP 都要求 summon 先挂载）
        self.assertEqual(events[:2], [("apply", "summon", False), ("apply", "theater", False)])
        self.assertEqual(events[2], ("restart", ["qtcar", "qtcar-vehicle"]))
        self.assertEqual([e[0] for e in events], ["apply", "apply", "restart"])

    def test_restore_defers_service_restarts_for_mcu_and_refreshes_flags(self):
        events = []
        with mock.patch.object(restore.trs_state, "get",
                               return_value={"mcu": 1, "webcam_full": 1, "groups": ["theater", "otahide"]}), \
                mock.patch.object(restore.mcu_mod, "tunnel_up", return_value=True), \
                mock.patch.object(restore.mcu_mod, "legacy_cleanup", return_value=_fake_legacy()), \
                mock.patch.object(restore, "_detect_custom", return_value={}), \
                mock.patch.object(restore.car_patch, "apply_lib",
                                  side_effect=lambda gid, restart=True: (
                                      events.append(("apply", gid, restart))
                                      or {"ok": True, "msg": gid, "steps": [],
                                          "services": _lib_services(gid)})), \
                mock.patch.object(restore.mcu_mod, "apply",
                                  side_effect=lambda **kw: (
                                      events.append(("mcu", kw.get("do_restart"),
                                                     kw.get("defer_restart")))
                                      or {"ok": True, "msg": "mcu", "steps": [],
                                          "services": ["qtcar-carserver", "qtcar",
                                                       "hermes-livestream"]})), \
                mock.patch.object(restore.mcu_mod, "apply_webcam_full",
                                  side_effect=lambda **kw: (
                                      events.append(("webcam", kw.get("do_restart"),
                                                     kw.get("defer_restart")))
                                      or {"ok": True, "msg": "webcam", "steps": [],
                                          "services": ["qtcar-carserver", "qtcar",
                                                       "qtcar-vehicle"]})), \
                mock.patch.object(restore, "_restart_services_once",
                                  side_effect=lambda svcs: (
                                      events.append(("restart", sorted(svcs)))
                                      or {"ok": True, "msg": "restarted", "steps": []})), \
                mock.patch.object(restore, "_restore_post_restart",
                                  side_effect=lambda *a: (
                                      events.append(("post", a))
                                      or {"ok": True, "msg": "post", "steps": []})):
            res = restore.restore()
        self.assertTrue(res["ok"], res)
        self.assertIn(("mcu", False, True), events)
        self.assertIn(("webcam", False, True), events)
        rest = [e for e in events if e[0] == "restart"]
        self.assertEqual(len(rest), 1)
        self.assertEqual(rest[0][1], ["hermes-livestream", "qtcar", "qtcar-carserver", "qtcar-vehicle"])
        idx_restart = events.index(rest[0])
        self.assertTrue(all(e[0] in ("apply", "mcu", "webcam") for e in events[:idx_restart]))
        idx_post = [i for i, e in enumerate(events) if e[0] == "post"][0]
        self.assertGreater(idx_post, idx_restart)


class TestRestoreTailscaleAllPlay(unittest.TestCase):
    def test_tailscale_ok(self):
        with mock.patch.object(restore.mcu_mod, "ssh",
                               return_value=(0, "tailscaled 已启动\nTK_OK pid=123 cgroup=2:memory:/system\n", "")):
            r = restore._restore_tailscale()
        self.assertTrue(r["ok"])

    def test_tailscale_missing_fails(self):
        with mock.patch.object(restore.mcu_mod, "ssh", return_value=(2, "TK_MISSING\n", "")):
            r = restore._restore_tailscale()
        self.assertFalse(r["ok"])

    def test_allplay_two_processes_are_not_health(self):
        with mock.patch.object(restore.mcu_mod, "ssh", return_value=(0, "AP_ALREADY\n", "")):
            r = restore._restore_allplay()
        self.assertFalse(r["ok"])
        with mock.patch.object(restore.mcu_mod, "ssh", return_value=(1, "AP_NOT_READY", "")) as run:
            self.assertFalse(restore._restore_allplay()["ok"])
            cmd = run.call_args.args[0]
            for field in ("STATE=ready", "RUNNING=yes", "UPDATER=yes", "BUSY=no"):
                self.assertIn(field, cmd)
            self.assertLess(cmd.index(".bootstrap/install.sh"), cmd.index("pgrep"))

    def test_allplay_degraded_recovery_retains_backup(self):
        output = "RECOVERED=yes\nRESTORED_HEALTH=degraded\nBACKUP=/home/allplay-tesla/backup-123\nAP_DAMAGED\n"
        with mock.patch.object(restore.mcu_mod, "ssh", return_value=(1, output, "")):
            result = restore._restore_allplay()
        self.assertFalse(result["ok"])
        self.assertIn("确认修复", result["msg"])
        self.assertIn("backup-123", result["msg"])

    def test_allplay_started(self):
        with mock.patch.object(restore.mcu_mod, "ssh", return_value=(0, "AP_OK\n", "")):
            r = restore._restore_allplay()
        self.assertTrue(r["ok"])
        self.assertIn("已启动", r["msg"])


class TestRestoreModel(unittest.TestCase):
    def _status(self, registered=False, running=False, fs_runtime=False, fs_state=True,
                kind="opens", installed=True, helper=True):
        return {"ok": True, "installed": installed, "helper": helper, "running": running,
                "registered": registered, "fullscreen_state": fs_state,
                "fullscreen_runtime": fs_runtime, "fullscreen_kind": kind,
                "msg": "status"}

    def test_model_sequence_register_start_fullscreen(self):
        calls = []
        st = {"registered": False, "running": False, "fs_runtime": False}

        def status():
            return self._status(registered=st["registered"], running=st["running"],
                                fs_runtime=st["fs_runtime"])

        def do_register():
            calls.append("register")
            st["registered"] = True
            return {"ok": True, "msg": "registered", "steps": [{"step": "注册应用栏图标", "ok": True, "detail": ""}]}

        def do_start():
            calls.append("start")
            st["running"] = True
            return {"ok": True, "msg": "started", "steps": [{"step": "启动车辆模型进程", "ok": True, "detail": ""}]}

        def do_fullscreen(on):
            calls.append("fullscreen:%s" % on)
            st["fs_runtime"] = True
            return {"ok": True, "msg": "fullscreen", "steps": [{"step": "切换全屏 UI", "ok": True, "detail": ""}]}

        with mock.patch.object(restore, "_wait_qtcar_ready", return_value=(True, "QTCAR_READY")), \
                mock.patch.object(model_manager, "_status_dict", side_effect=status), \
                mock.patch.object(model_manager, "action_register", side_effect=do_register), \
                mock.patch.object(model_manager, "action_start", side_effect=do_start), \
                mock.patch.object(model_manager, "action_fullscreen", side_effect=do_fullscreen):
            r = restore._restore_model()
        self.assertTrue(r["ok"], r)
        self.assertEqual(calls, ["register", "start", "fullscreen:True"])

    def test_model_already_ok_no_restarts(self):
        with mock.patch.object(restore, "_wait_qtcar_ready", return_value=(True, "QTCAR_READY")), \
                mock.patch.object(model_manager, "_status_dict",
                                  return_value=self._status(registered=True, running=True, fs_runtime=True)), \
                mock.patch.object(model_manager, "action_register") as reg, \
                mock.patch.object(model_manager, "action_start") as start, \
                mock.patch.object(model_manager, "action_fullscreen") as fs:
            r = restore._restore_model()
        self.assertTrue(r["ok"], r)
        self.assertFalse(reg.called or start.called or fs.called)

    def test_model_registered_running_but_runtime_false_only_fullscreen(self):
        calls = []
        with mock.patch.object(restore, "_wait_qtcar_ready", return_value=(True, "QTCAR_READY")), \
                mock.patch.object(model_manager, "_status_dict",
                                  side_effect=[self._status(registered=True, running=True, fs_runtime=False),
                                               self._status(registered=True, running=True, fs_runtime=True),
                                               self._status(registered=True, running=True, fs_runtime=True)]), \
                mock.patch.object(model_manager, "action_register") as reg, \
                mock.patch.object(model_manager, "action_start") as start, \
                mock.patch.object(model_manager, "action_fullscreen",
                                  side_effect=lambda on: (calls.append(on) or {"ok": True, "msg": "fs", "steps": []})):
            r = restore._restore_model()
        self.assertTrue(r["ok"], r)
        self.assertEqual(calls, [True])
        self.assertFalse(reg.called or start.called)

    def test_model_wait_timeout(self):
        with mock.patch.object(restore, "_wait_qtcar_ready", return_value=(False, "QTCAR_TIMEOUT")), \
                mock.patch.object(model_manager, "_status_dict") as st:
            r = restore._restore_model()
        self.assertFalse(r["ok"])
        self.assertFalse(st.called)


class TestLegacyRestoreRecords(unittest.TestCase):
    """合并上游 v1.1.10 时移除了 fsd-cn 过渡版的 extras / media 两个组：
    旧版本恢复记录里若仍带这些组，restore() 必须明确报告「未恢复」并保留原记录，
    不能默默跳过并返回成功（否则用户会误以为恢复完成）。"""

    def _run(self, groups):
        with mock.patch.object(restore.trs_state, "get", return_value={"groups": groups}), \
                mock.patch.object(restore.mcu_mod, "tunnel_up", return_value=True), \
                mock.patch.object(restore.mcu_mod, "legacy_cleanup", return_value=_fake_legacy()), \
                mock.patch.object(restore, "_detect_custom", return_value={}):
            return restore.restore()

    def test_removed_extras_group_reported_not_ok(self):
        res = self._run(["extras"])
        self.assertFalse(res["ok"], res)
        self.assertEqual(res["unrestored_groups"], ["extras"])
        self.assertEqual(res["modules"], [])
        self.assertIn("extras", res["msg"])
        self.assertTrue(any("未恢复" in (s.get("detail") or "") for s in res["steps"]), res["steps"])
        self.assertTrue(any(s.get("ok") is False for s in res["steps"]), res["steps"])

    def test_removed_media_group_reported_not_ok(self):
        res = self._run(["media"])
        self.assertFalse(res["ok"], res)
        self.assertEqual(res["unrestored_groups"], ["media"])

    def test_both_removed_groups_reported_not_ok(self):
        res = self._run(["extras", "media"])
        self.assertFalse(res["ok"], res)
        self.assertEqual(sorted(res["unrestored_groups"]), ["extras", "media"])
        self.assertEqual(res["modules"], [])

    def test_valid_groups_still_restored_alongside_unknown(self):
        applied = []

        def fake_apply(gid, restart=True):
            applied.append(gid)
            return {"ok": True, "msg": gid, "steps": [], "services": []}

        with mock.patch.object(restore.trs_state, "get",
                               return_value={"groups": ["extras", "theater"]}), \
                mock.patch.object(restore.mcu_mod, "tunnel_up", return_value=True), \
                mock.patch.object(restore.mcu_mod, "legacy_cleanup", return_value=_fake_legacy()), \
                mock.patch.object(restore, "_detect_custom", return_value={}), \
                mock.patch.object(restore.car_patch, "apply_lib", side_effect=fake_apply):
            res = restore.restore()
        self.assertFalse(res["ok"], res)  # 有未恢复的旧组 → 不能报成功
        self.assertEqual(applied, ["theater"])  # 仍要恢复能识别的组
        self.assertEqual(res["unrestored_groups"], ["extras"])

    def test_restore_does_not_rewrite_state_record(self):
        # 原记录必须保留：restore() 不应写/清 .trs_state.json
        for name in ("put", "set_flag", "group", "set_sr"):
            self.assertFalse(hasattr(getattr(restore.trs_state, name), "__self__"))
        res = self._run(["extras"])
        self.assertFalse(res["ok"])
        with mock.patch.object(restore.trs_state, "put") as put_m, \
                mock.patch.object(restore.trs_state, "group") as grp_m:
            res2 = self._run(["extras", "media"])
        self.assertFalse(res2["ok"])
        put_m.assert_not_called()
        grp_m.assert_not_called()

    def test_win_scripts_restore_identical(self):
        with open(os.path.join(MAC_DIR, "restore.py"), "rb") as f:
            a = f.read()
        with open(os.path.join(ROOT, "win", "scripts", "restore.py"), "rb") as f:
            b = f.read()
        self.assertEqual(a, b)


class TestLegacyRestoreCountingAndOrder(unittest.TestCase):
    """审查复核：成功数量只计真正成功的模块；只有旧组时不得先清理旧目录。"""

    def _run(self, groups, side_effect, legacy_calls=None):
        def fake_legacy():
            if legacy_calls is not None:
                legacy_calls.append(1)
            return _fake_legacy()

        with mock.patch.object(restore.trs_state, "get", return_value={"groups": groups}), \
                mock.patch.object(restore.mcu_mod, "tunnel_up", return_value=True), \
                mock.patch.object(restore.mcu_mod, "legacy_cleanup", side_effect=fake_legacy), \
                mock.patch.object(restore, "_detect_custom", return_value={}), \
                mock.patch.object(restore.car_patch, "apply_lib", side_effect=side_effect):
            return restore.restore()

    def test_legacy_plus_ok_counts_one_success(self):
        res = self._run(["extras", "theater"],
                        lambda gid, restart=True: {"ok": True, "msg": gid, "steps": [], "services": []})
        self.assertFalse(res["ok"])
        self.assertEqual(len(res["modules"]), 1)
        self.assertEqual(res["failed_modules"], [])
        self.assertEqual(res["unrestored_groups"], ["extras"])

    def test_legacy_plus_failure_counts_zero_success(self):
        res = self._run(["extras", "theater"],
                        lambda gid, restart=True: {"ok": False, "msg": "boom", "steps": []})
        self.assertFalse(res["ok"])
        self.assertEqual(len(res["modules"]), 0)
        self.assertEqual(len(res["failed_modules"]), 1)

    def test_legacy_plus_all_skipped_counts_zero_success(self):
        res = self._run(["extras", "theater"],
                        lambda gid, restart=True: {"ok": False, "all_skipped": True,
                                                   "msg": "skip", "skipped": []})
        self.assertFalse(res["ok"])
        self.assertEqual(len(res["modules"]), 0)
        self.assertEqual(len(res["skipped_modules"]), 1)

    def test_legacy_plus_child_step_failure_counts_zero_success(self):
        res = self._run(["extras", "theater"],
                        lambda gid, restart=True: {"ok": True, "msg": "x",
                                                   "steps": [{"step": "s", "ok": False}]})
        self.assertFalse(res["ok"])
        self.assertEqual(len(res["modules"]), 0)
        self.assertEqual(len(res["failed_modules"]), 1)

    def test_only_unknown_groups_does_not_call_legacy_cleanup(self):
        calls = []
        res = self._run(["extras", "media"], lambda gid, restart=True: {"ok": True},
                        legacy_calls=calls)
        self.assertFalse(res["ok"])
        self.assertEqual(calls, [])
        self.assertEqual(res["modules"], [])
        self.assertEqual(sorted(res["unrestored_groups"]), ["extras", "media"])
        self.assertIn("未做任何清理", res["msg"])

    def test_unknown_plus_known_still_cleans_then_restores(self):
        calls = []
        res = self._run(["extras", "theater"],
                        lambda gid, restart=True: {"ok": True, "msg": gid, "steps": [], "services": []},
                        legacy_calls=calls)
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(res["modules"]), 1)

    def test_test_file_unittest_main_is_last(self):
        # 新增测试类必须放在 __main__ 块里的 unittest.main() 之前（直接运行该文件也能跑到）
        with open(os.path.abspath(__file__), encoding="utf-8") as f:
            src = f.read()
        i_main = src.rfind('\nif __name__ == "__main__":')
        self.assertGreater(i_main, 0)
        self.assertGreater(src.find("class TestLegacyRestoreRecords"), 0)
        self.assertLess(src.find("class TestLegacyRestoreRecords"), i_main)
        self.assertLess(src.find("class TestLegacyRestoreCountingAndOrder"), i_main)


if __name__ == "__main__":
    unittest.main()
