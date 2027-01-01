#!/usr/bin/env python3
"""豆包语音控车开关（assistant_mod.py）离线单测：不连车机，全部 mock ssh_ok。"""
import os
import sys
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MAC_DIR = os.path.join(ROOT, "mac")
WIN_DIR = os.path.join(ROOT, "win", "scripts")
if MAC_DIR not in sys.path:
    sys.path.insert(0, MAC_DIR)

import assistant_mod  # noqa: E402


class FakeSSH:
    """记录每条 ssh 命令；按包含匹配返回预设输出。"""

    def __init__(self, table=None, default_out=""):
        self.cmds = []
        self.table = table or []
        self.default_out = default_out

    def __call__(self, cmd, timeout=90):
        self.cmds.append(cmd)
        for key, out in self.table:
            if key in cmd:
                return True, out, ""
        return True, self.default_out, ""


class TestStatus(unittest.TestCase):
    BODY = (
        "__B__\n"
        "GUI_assistant,doubao\n"
        "GUI_carAssistState,Error\n"
        "GUI_carAssistErrorCode,ClientDisconnected\n"
        "GUI_carAssistMicError,true\n"
        "GUI_wakeWordEnabled,true\n"
        "feat_grok=no\n"
        "feat_doubao=yes\n"
        "feat_speechrec=yes\n"
        "grokbak=1\n"
        "sv_car-assist=run\n"
        "sv_wake-word=run\n"
        "sv_qtcar-speechrecognizer=run\n"
        "sv_tesla-tts-service=run\n"
        "sl_car-assist=yes\n"
        "sl_wake-word=yes\n"
        "sl_qtcar-speechrecognizer=yes\n"
        "sl_tesla-tts-service=yes\n"
        "assistant_api=\"doubao\"\n"
        "bsh=yes\n"
        "brun=yes\n"
        "bhook=yes\n"
        "blast=12-31 10:24:20 H hvacMode -> (0,)\n"
        "__E__\n"
    )

    def test_parse_status(self):
        fake = FakeSSH(table=[("__B__", self.BODY)])
        with mock.patch.object(assistant_mod.mcu_mod, "ssh_ok", fake):
            r = assistant_mod.status()
        self.assertTrue(r["ok"])
        f = r["flags"]
        self.assertTrue(f["assistant_doubao"])
        self.assertTrue(f["speechrec"])
        self.assertTrue(f["grok_backup"])
        self.assertTrue(f["car_assist_running"])
        self.assertTrue(f["speechrec_running"])
        self.assertTrue(f["sentry_links"])
        self.assertTrue(f["voice_error"])
        self.assertTrue(f["bridge_installed"])
        self.assertTrue(f["bridge_running"])
        self.assertTrue(f["bridge_hook"])
        self.assertEqual(r["raw"]["blast"], "12-31 10:24:20 H hvacMode -> (0,)")
        self.assertEqual(r["raw"]["GUI_assistant"], "doubao")
        self.assertNotIn("actions", r)

    def test_tunnel_down(self):
        fake = FakeSSH(table=[])  # 没 __B__
        with mock.patch.object(assistant_mod.mcu_mod, "ssh_ok", fake):
            r = assistant_mod.status()
        self.assertFalse(r["ok"])
        self.assertIn("读取车机状态失败", r["msg"])

    def test_grok_state_shows_not_doubao(self):
        body = self.BODY.replace("GUI_assistant,doubao", "GUI_assistant,grok") \
                        .replace("feat_grok=no", "feat_grok=yes") \
                        .replace("feat_speechrec=yes", "feat_speechrec=no") \
                        .replace("assistant_api=\"doubao\"", "assistant_api=\"grok\"")
        with mock.patch.object(assistant_mod.mcu_mod, "ssh_ok", FakeSSH(table=[("__B__", body)])):
            r = assistant_mod.status()
        self.assertFalse(r["flags"]["assistant_doubao"])
        self.assertTrue(r["flags"]["grok_on"])
        self.assertFalse(r["flags"]["speechrec"])


class TestApplyRevert(unittest.TestCase):
    def test_apply_requires_tunnel(self):
        with mock.patch.object(assistant_mod.mcu_mod, "tunnel_up", return_value=False):
            r = assistant_mod.apply()
        self.assertFalse(r["ok"])
        self.assertIn("隧道", r["msg"])

    def test_revert_requires_tunnel(self):
        with mock.patch.object(assistant_mod.mcu_mod, "tunnel_up", return_value=False):
            r = assistant_mod.revert()
        self.assertFalse(r["ok"])
        self.assertIn("隧道", r["msg"])

    APPLY_TABLE = [
        ("test -w", "ok\n"),
        ("run-modes/sentry", "4\n"),
        ("grok.bak", "renamed\ndoubao_ok\n"),
        ("sv restart car-assist", "run: car-assist: (pid 1) 3s; run: log: (pid 2) 3s\n"),
        ("speechrec ", "ok\n"),
        ("lv GUI_assistant", '"doubao"\n'),
        ("base64 -d > /home/thirdparty/doubao-bridge", "ok\n"),
        ("setsid /bin/sh ./doubao_bridge.sh", "launched\n"),
        ("fixip.sh", "inserted\n"),
    ]
    REVERT_TABLE = [
        ("ls -1t grok.bak_", "restored\n"),
        ("rm -f /var/etc/features/speechrec", "ok\n"),
        ("sv restart car-assist", "run: car-assist: (pid 1) 3s\n"),
        ("lv GUI_assistant", '"grok"\n'),
        ("ls /proc | grep -E", "killed\n"),
        ("fixip.sh", "removed\n"),
        ("rm -f /home/thirdparty/doubao-bridge/doubao_bridge.sh", "ok\n"),
    ]

    def test_apply_renames_grok_and_sets_speechrec(self):
        fake = FakeSSH(table=self.APPLY_TABLE)
        with mock.patch.object(assistant_mod.mcu_mod, "tunnel_up", return_value=True), \
                mock.patch.object(assistant_mod.mcu_mod, "ssh_ok", fake):
            r = assistant_mod.apply()
        allcmd = "\n".join(fake.cmds)
        self.assertIn("mv grok grok.bak_", allcmd)
        self.assertIn("/var/etc/features/speechrec", allcmd)
        self.assertIn("sv restart car-assist", allcmd)
        self.assertTrue(any("sentry" in c for c in fake.cmds))
        steps = {s["step"]: s["ok"] for s in r["steps"]}
        self.assertTrue(any(k.startswith("豆包开关") and v for k, v in steps.items()))
        self.assertTrue(any(k.startswith("sentry") and v for k, v in steps.items()))
        self.assertEqual(len(r["steps"]), 9)
        self.assertTrue(r["ok"], r)

    def test_apply_installs_bridge(self):
        """apply 必须把桥写进 /home/thirdparty/doubao-bridge 并拉起 + 开自启钩子。"""
        fake = FakeSSH(table=self.APPLY_TABLE)
        with mock.patch.object(assistant_mod.mcu_mod, "tunnel_up", return_value=True), \
                mock.patch.object(assistant_mod.mcu_mod, "ssh_ok", fake):
            r = assistant_mod.apply()
        allcmd = "\n".join(fake.cmds)
        self.assertIn("/home/thirdparty/doubao-bridge/doubao_bridge.sh", allcmd)
        self.assertIn("setsid /bin/sh ./doubao_bridge.sh", allcmd)
        # 杀进程必须是 /proc cmdline 精确匹配，不能 pkill -f（会连自己的 ssh 一起杀）
        self.assertNotIn("pkill -f", allcmd)
        self.assertIn("STW_rightTop", assistant_mod.BRIDGE_SH_TEXT)
        self.assertIn("updateUserRequest", assistant_mod.BRIDGE_SH_TEXT)
        self.assertTrue(r["ok"], r)

    def test_revert_restores_latest_backup(self):
        fake = FakeSSH(table=self.REVERT_TABLE)
        with mock.patch.object(assistant_mod.mcu_mod, "tunnel_up", return_value=True), \
                mock.patch.object(assistant_mod.mcu_mod, "ssh_ok", fake):
            r = assistant_mod.revert()
        allcmd = "\n".join(fake.cmds)
        self.assertIn("ls -1t grok.bak_", allcmd)
        self.assertIn("mv \"$B\" grok", allcmd)
        self.assertIn("rm -f /var/etc/features/speechrec", allcmd)
        self.assertIn("/home/thirdparty/doubao-bridge/doubao_bridge.sh", allcmd)
        self.assertEqual(len(r["steps"]), 7)
        self.assertTrue(r["ok"], r)

    def test_bridge_script_is_valid_shell(self):
        """内嵌脚本要能过 sh -n（语法坏 = 车机上桥永远起不来）。"""
        import subprocess
        p = subprocess.run(["sh", "-n"], input=assistant_mod.BRIDGE_SH_TEXT.encode(),
                           capture_output=True)
        self.assertEqual(p.returncode, 0, p.stderr.decode())
        for needle in ("--intent", "hvacMode", "controlDoorLock", "sayVoiceCommandAck",
                       "GrokModeEngaged", "now_cs"):
            self.assertIn(needle, assistant_mod.BRIDGE_SH_TEXT)

    def test_apply_is_idempotent_when_already_doubao(self):
        table = list(self.APPLY_TABLE)
        table[2] = ("grok.bak", "already\ndoubao_ok\n")
        fake = FakeSSH(table=table, default_out="\"doubao\"\n")
        with mock.patch.object(assistant_mod.mcu_mod, "tunnel_up", return_value=True), \
                mock.patch.object(assistant_mod.mcu_mod, "ssh_ok", fake):
            r = assistant_mod.apply()
        self.assertTrue(r["ok"], r)
        self.assertIn("already", "\n".join(fake.cmds))


class TestBridgeIntent(unittest.TestCase):
    """用 fake gdbus 跑内嵌桥脚本的 --intent：车机离线也能验意图解析。"""

    CASES = [
        ("打开空调", "com.tesla.CarAssistHVAC.hvacMode", '"action": <"enable">'),
        ("关闭空调", "com.tesla.CarAssistHVAC.hvacMode", '"action": <"disable">'),
        ("温度调到二十六度", "com.tesla.CarAssistHVAC.hvacTempAdjust", '"temp": <26.0>'),
        ("温度调到十六度", "com.tesla.CarAssistHVAC.hvacTempAdjust", '"temp": <16.0>'),
        ("副驾温度二十二度", "com.tesla.CarAssistHVAC.hvacTempAdjust", '"zone": <"passenger">'),
        ("风量调到五档", "com.tesla.CarAssistHVAC.hvacFanAdjust", '"value": <5>'),
        ("解锁车门", "com.tesla.CarAssistControls.controlDoorLock", '"action": <"unlock">'),
        ("打开座椅加热", "com.tesla.CarAssistHVAC.hvacSeatHeater", '"level": <"high">'),
        ("打开前除雾", "com.tesla.CarAssistHVAC.hvacFrontDefroster", '"mode": <"defog">'),
        ("打开双闪", "com.tesla.CarAssistControls.controlLights", '"feature": <"hazards">'),
        ("暂停播放", "com.tesla.CarAssistMedia.mediaControl", '"action": <"pause">'),
        ("下一首", "com.tesla.CarAssistMedia.mediaControl", '"direction": <"next">'),
        ("上一首", "com.tesla.CarAssistMedia.mediaControl", '"direction": <"previous">'),
        ("导航去公司", "com.tesla.CarAssistNavigationV2.navStart", '"navigate": <"公司">'),
        ("附近加油站", "com.tesla.CarAssistNavigationV2.navSearch", '"search": <"附近加油站">'),
    ]

    @staticmethod
    def _run(text, tmpdir):
        import subprocess
        fake = os.path.join(tmpdir, "gdbus")
        logf = os.path.join(tmpdir, "gdbus.log")
        with open(fake, "w") as f:
            f.write('#!/bin/sh\necho "$@" >> %s\necho "(0,)"\n' % logf)
        os.chmod(fake, 0o755)
        env = dict(os.environ, DOUBAO_GDBUS=fake, DOUBAO_BRIDGE_DIR=tmpdir)
        script = os.path.join(tmpdir, "b.sh")
        with open(script, "w") as f:
            f.write(assistant_mod.BRIDGE_SH_TEXT)
        p = subprocess.run(["sh", script, "--intent", text], capture_output=True, env=env)
        calls = ""
        if os.path.exists(logf):
            with open(logf, encoding="utf-8", errors="replace") as f:
                calls = f.read()
        return p.returncode, calls

    def test_intents_map_to_dbus_calls(self):
        import tempfile
        for text, method, fragment in self.CASES:
            with tempfile.TemporaryDirectory() as td:
                rc, calls = self._run(text, td)
                self.assertEqual(rc, 0, "%s 没匹配到意图" % text)
                self.assertIn(method, calls, text)
                self.assertIn(fragment, calls, text)

    def test_unknown_text_is_no_match(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            rc, calls = self._run("你好小特", td)
            self.assertEqual(rc, 1)
            self.assertNotIn("CarAssist", calls)


class TestUiParity(unittest.TestCase):
    def test_mac_swift_has_assistant_page(self):
        with open(os.path.join(MAC_DIR, "app", "RootSSH", "main.swift"), encoding="utf-8") as f:
            sw = f.read()
        self.assertIn("mcu, allplay, assistant", sw)  # 本地第 ⑦ 页是 AllPlay，豆包为 ⑧
        self.assertIn("case .assistant:", sw)
        self.assertIn("豆包语音控车", sw)
        self.assertIn("struct AssistantView", sw)
        self.assertIn("assistant_mod.py", sw)
        self.assertIn("ROOTSSH_PAGE", sw)
        # 只要启用/禁用两个按钮，没有车控动作按钮
        self.assertIn("启用豆包控车", sw)
        self.assertIn("禁用并还原 grok", sw)
        self.assertNotIn("assistantAction", sw)
        self.assertNotIn("controlDoorLock", sw)

    def test_win_page_exists(self):
        with open(os.path.join(ROOT, "win", "PageAssistant.cs"), encoding="utf-8") as f:
            cs = f.read()
        self.assertIn("class PageAssistant", cs)
        self.assertIn("assistant_mod.py", cs)
        self.assertIn("豆包语音控车", cs)
        self.assertIn("启用豆包控车", cs)
        self.assertIn("禁用并还原 grok", cs)
        self.assertNotIn("controlDoorLock", cs)
        with open(os.path.join(ROOT, "win", "MainForm.cs"), encoding="utf-8") as f:
            mf = f.read()
        self.assertIn("PageAssistant.Build()", mf)

    def test_scripts_byte_identical(self):
        with open(os.path.join(MAC_DIR, "assistant_mod.py"), "rb") as a, \
                open(os.path.join(WIN_DIR, "assistant_mod.py"), "rb") as b:
            self.assertEqual(a.read(), b.read())

    def test_build_sh_includes_script(self):
        with open(os.path.join(MAC_DIR, "build.sh"), encoding="utf-8") as f:
            sh = f.read()
        self.assertIn("assistant_mod.py", sh)


if __name__ == "__main__":
    unittest.main()
