using System;
using System.Collections.Generic;
using System.Drawing;
using System.Text;
using System.Text.Json;
using System.Threading.Tasks;
using System.Windows.Forms;

namespace TeslaRootSSH;

internal static class PageAssistant
{
    public static Control Build()
    {
        var root = new Panel { Dock = DockStyle.Fill, BackColor = Ui.Bg, AutoScroll = true };
        int y = 16;
        void Add(Control c) => root.Controls.Add(c);

        var h1 = Ui.H1("豆包语音控车"); h1.Location = new Point(20, y); Add(h1); y += 36;
        var sub = Ui.Sub1("启用 = /var/etc/features/grok 改名留备份（car-assist 启动参数变 --ass=doubao，"
                        + "DV GUI_assistant=doubao）+ 开 speechrec 特征拉起语音识别 + 补 sentry runlevel 的语音服务软链"
                        + " + 在 /home/thirdparty/doubao-bridge 装控车桥（听 ASR 文本自己调车控 D-Bus，"
                        + "因为 CN 云端从不下发车控指令）+ 写 fixip.sh 开机自启。");
        sub.Location = new Point(20, y); Add(sub); y += 24;
        var sub2 = Ui.Sub1("禁用 = 把 grok 备份改回原名、删 speechrec 特征、停桥卸载、重启 car-assist。"
                         + "前置：① 页已完成 U 盘 Root，SSH 隧道（:2200）连通。");
        sub2.Location = new Point(20, y); Add(sub2); y += 30;

        var g = MakeGroup("豆包语音控车（features/grok → doubao）", ref y); Add(g);
        var p = new Panel { Location = new Point(8, 20), Width = 1060, Height = 330 };
        g.Controls.Add(p);
        g.Height = 20 + p.Height + 12;

        var chipDoubao = Chip(p, "豆包已启用", 0, 0);
        var chipSpeech = Chip(p, "speechrec 特征", 110, 0);
        var chipCa = Chip(p, "car-assist", 230, 0);
        var chipSr = Chip(p, "语音识别", 330, 0);
        var chipWw = Chip(p, "唤醒词", 420, 0);
        var chipTts = Chip(p, "TTS", 500, 0);
        var chipLink = Chip(p, "sentry 链接", 560, 0);
        var chipBridge = Chip(p, "控车桥", 650, 0);

        var bRefresh = Ui.Btn("读取现状", 100); bRefresh.Location = new Point(0, 36); p.Controls.Add(bRefresh);
        var bApply = Ui.Primary("启用豆包控车", 120); bApply.Location = new Point(108, 36); p.Controls.Add(bApply);
        var bRevert = Ui.Btn("禁用并还原 grok", 130); bRevert.Location = new Point(236, 36); p.Controls.Add(bRevert);
        var spin = Spin(p, 374, 42);

        var curInfo = Ui.Sub1("当前：GUI_assistant=—  GUI_carAssistState=—  GUI_carAssistErrorCode=—");
        curInfo.Location = new Point(0, 74); p.Controls.Add(curInfo);

        var bridgeInfo = Ui.Sub1("控车桥日志（bridge.log 末行）：—");
        bridgeInfo.Location = new Point(0, 100); p.Controls.Add(bridgeInfo);

        var note = Ui.Sub1("控车怎么走：长按方向盘语音键 ≥650ms（STW_rightTop）→ VoiceButtonPressed + "
                         + "GrokModeEngaged(\"doubao\") 建 chat 会话；桥监听 updateUserRequest 的识别文本，"
                         + "命中「打开空调 / 温度调到二十六度 / 解锁 / 下一首 / 导航去…」等就调 "
                         + "CarAssistHVAC / CarAssistControls / CarAssistMedia / CarAssistNavigationV2，"
                         + "再用 TextToSpeech.sayVoiceCommandAck 播报。CN 云端只回语音不下发车控，"
                         + "GUI_carAssistState 停在 Error/ClientDisconnected 是已知的。");
        note.Location = new Point(0, 126); note.MaximumSize = new Size(1044, 0); p.Controls.Add(note);

        var outBox = OutBox(new Point(0, 178), 1044, 140); p.Controls.Add(outBox);

        var busyButtons = new List<Button> { bRefresh, bApply, bRevert };
        void Busy(bool on)
        {
            foreach (var b in busyButtons) b.Enabled = !on;
            spin.Text = on ? "执行中…" : "";
        }

        async Task RefreshAll(bool showMsg)
        {
            Busy(true);
            if (showMsg) Show(outBox, "正在读取豆包语音 / car-assist 状态…");
            var (rc, o) = await Task.Run(() => Backend.RunPython("assistant_mod.py", "--status", 120000));
            _ = rc;
            Show(outBox, Friendly(o));
            try
            {
                int i = o.IndexOf('{');
                if (i >= 0)
                {
                    using var doc = JsonDocument.Parse(o.Substring(i));
                    var r = doc.RootElement;
                    if (r.TryGetProperty("flags", out var fl) && fl.ValueKind == JsonValueKind.Object)
                    {
                        bool F(string k) => fl.TryGetProperty(k, out var v) && v.ValueKind == JsonValueKind.True;
                        ChipSet(chipDoubao, "豆包已启用", F("assistant_doubao"));
                        ChipSet(chipSpeech, "speechrec 特征", F("speechrec"));
                        ChipSet(chipCa, "car-assist", F("car_assist_running"));
                        ChipSet(chipSr, "语音识别", F("speechrec_running"));
                        ChipSet(chipWw, "唤醒词", F("wake_word_running"));
                        ChipSet(chipTts, "TTS", F("tts_running"));
                        ChipSet(chipLink, "sentry 链接", F("sentry_links"));
                        ChipSet(chipBridge, "控车桥", F("bridge_running"));
                    }
                    if (r.TryGetProperty("raw", out var rw) && rw.ValueKind == JsonValueKind.Object)
                    {
                        string R(string k) => rw.TryGetProperty(k, out var v) && v.ValueKind == JsonValueKind.String
                            ? v.GetString() ?? "—" : "—";
                        curInfo.Text = $"当前：GUI_assistant={R("GUI_assistant")}  GUI_carAssistState={R("GUI_carAssistState")}  "
                                     + $"GUI_carAssistErrorCode={R("GUI_carAssistErrorCode")}";
                        bridgeInfo.Text = $"控车桥日志（bridge.log 末行）：{R("blast")}";
                    }
                }
            }
            catch { /* 非 JSON 时只显示文本 */ }
            Busy(false);
        }

        bRefresh.Click += async (s, e) => await RefreshAll(true);
        bApply.Click += async (s, e) =>
        {
            Busy(true);
            Show(outBox, "正在启用豆包（grok → grok.bak + speechrec 特征 + 重启 car-assist）…");
            var (rc, o) = await Task.Run(() => Backend.RunPython("assistant_mod.py", "--apply", 300000));
            _ = rc;
            Show(outBox, Friendly(o));
            Busy(false);
            await RefreshAll(false);
        };
        bRevert.Click += async (s, e) =>
        {
            if (MessageBox.Show("确认禁用豆包控车并把 grok 开关改回原名？", "回滚确认",
                    MessageBoxButtons.OKCancel, MessageBoxIcon.Warning) != DialogResult.OK) return;
            Busy(true);
            Show(outBox, "正在还原 grok 开关…");
            var (rc, o) = await Task.Run(() => Backend.RunPython("assistant_mod.py", "--revert", 300000));
            _ = rc;
            Show(outBox, Friendly(o));
            Busy(false);
            await RefreshAll(false);
        };

        return root;
    }

    // ── 小工具（与 PageMcu 的同名实现保持一致）──
    private static void Show(TextBox tb, string s) => tb.Text = s.Replace("\r\n", "\n").Replace("\n", "\r\n");

    private static GroupBox MakeGroup(string title, ref int y)
    {
        var box = new GroupBox
        {
            Text = title, Location = new Point(20, y), Width = 1080, Height = 330,
            ForeColor = Ui.Sub, Font = new Font("Microsoft YaHei UI", 9F)
        };
        y += 338;
        return box;
    }

    private static TextBox OutBox(Point at, int w, int h) => new()
    {
        Multiline = true, ReadOnly = true, ScrollBars = ScrollBars.Both,
        Location = at, Width = w, Height = h,
        BackColor = Color.FromArgb(20, 20, 22), ForeColor = Color.Gainsboro,
        Font = new Font("Consolas", 9F), WordWrap = false,
        Text = "点「读取现状」查看豆包语音 / car-assist 状态"
    };

    private static Label Spin(Panel p, int x, int y)
    {
        var l = new Label { Text = "", AutoSize = true, ForeColor = Ui.Accent, Location = new Point(x, y) };
        p.Controls.Add(l);
        return l;
    }

    private static Label Chip(Panel p, string text, int x, int y)
    {
        var l = new Label
        {
            AutoSize = true, Font = new Font("Microsoft YaHei UI", 9F),
            Padding = new Padding(6, 3, 6, 3), Location = new Point(x, y),
            ForeColor = Ui.Sub, BackColor = Color.FromArgb(44, 45, 49)
        };
        l.Text = "○ " + text;
        p.Controls.Add(l);
        return l;
    }

    private static void ChipSet(Label l, string text, bool on)
    {
        l.Text = (on ? "● " : "○ ") + text;
        l.ForeColor = on ? Ui.Accent : Ui.Sub;
        l.BackColor = on ? Color.FromArgb(34, 60, 46) : Color.FromArgb(44, 45, 49);
    }

    private static string Friendly(string raw)
    {
        int i = raw.IndexOf('{');
        if (i < 0) return raw.Length > 400 ? raw.Substring(raw.Length - 400) : raw;
        try
        {
            using var doc = JsonDocument.Parse(raw.Substring(i));
            var r = doc.RootElement;
            var sb = new StringBuilder();
            if (r.TryGetProperty("msg", out var m) && m.ValueKind == JsonValueKind.String)
                sb.Append(m.GetString());
            if (r.TryGetProperty("steps", out var steps) && steps.ValueKind == JsonValueKind.Array)
            {
                foreach (var st in steps.EnumerateArray())
                {
                    bool ok = st.TryGetProperty("ok", out var okv) && okv.ValueKind == JsonValueKind.True;
                    string name = st.TryGetProperty("step", out var sn) ? sn.GetString() ?? "" : "";
                    string det = st.TryGetProperty("detail", out var sd) ? sd.GetString() ?? "" : "";
                    sb.Append('\n').Append(ok ? "✅ " : "❌ ").Append(name);
                    if (det != "") sb.Append("  — ").Append(det);
                }
            }
            var outText = sb.ToString();
            return outText == "" ? "（未返回内容）" : outText;
        }
        catch { return raw.Length > 400 ? raw.Substring(raw.Length - 400) : raw; }
    }
}
