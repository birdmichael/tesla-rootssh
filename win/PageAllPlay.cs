using System.Diagnostics;
using System.Text.Json;
using System.Text.RegularExpressions;

namespace TeslaRootSSH;

internal static class PageAllPlay
{
    public static Control Build()
    {
        var panel = new FlowLayoutPanel
        {
            Dock = DockStyle.Fill, AutoScroll = true, WrapContents = false,
            FlowDirection = FlowDirection.TopDown, BackColor = Ui.Bg, Padding = new Padding(16)
        };
        void Add(Control control)
        {
            control.MaximumSize = new Size(900, 0);
            control.Margin = new Padding(4, 6, 4, 10);
            panel.Controls.Add(control);
        }

        Add(Ui.H1("AllPlay · 无线 CarPlay"));
        Add(Ui.Text("仅适用于 Intel Atom MCU2。安装前请挂入 P 挡，并在①页确认 SSH 通道已连通。"));
        Add(Ui.Group("Atom 2026.2.11 · full"));
        var online = new CheckBox { Text = "使用在线最新版", AutoSize = true, ForeColor = Ui.Fg };
        Add(online);
        var source = Ui.Sub1("默认直接使用随应用提供的完整包，无需联网或登录 GitHub。");
        Add(source);
        var buttons = new FlowLayoutPanel { AutoSize = true, WrapContents = false };
        var latest = Ui.Btn("查看最新版", 130);
        var check = Ui.Btn("检查安装条件", 150);
        var install = Ui.Primary("安装 / 更新", 150);
        install.Enabled = false;
        buttons.Controls.AddRange([latest, check, install]);
        Add(buttons);
        var output = new TextBox
        {
            ReadOnly = true, Multiline = true, ScrollBars = ScrollBars.Vertical,
            BackColor = Ui.Card, ForeColor = Ui.Fg, Width = 880, Height = 125,
            Text = "内置包可离线使用。请先检查安装条件。"
        };
        Add(output);
        Add(Ui.Group("安装后如何生效"));
        Add(Ui.Text("首次安装写入 /tmp/allplay-tesla，重启后失效。已有受支持的自启安装会更新持久副本，下次按原方式启动时生效。安装包不含 MFi 身份文件。"));
        Add(Ui.Sub1("上游启动流程可能重启中控和蓝牙、屏蔽 OTA，并向 U 盘写入诊断数据。启动前请阅读项目说明。"));
        var docs = new LinkLabel { AutoSize = true, LinkColor = Ui.Accent, Text = "查看 AllPlay 安装与使用说明" };
        docs.LinkClicked += (_, _) =>
        {
            const string url = "https://github.com/birdmichael/allplay-tesla";
            try { Process.Start(new ProcessStartInfo(url) { UseShellExecute = true }); }
            catch { MessageBox.Show(url, "请在浏览器中打开"); }
        };
        Add(docs);

        string token = "";
        online.CheckedChanged += (_, _) =>
        {
            token = "";
            install.Enabled = false;
            output.Text = "请重新检查所选安装包。";
            source.Text = online.Checked
                ? "从 main 获取最新成功构建。下载未内置的新包需要登录 GitHub CLI。"
                : "默认直接使用随应用提供的完整包，无需联网或登录 GitHub。";
        };
        async Task Run(string action, string message)
        {
            var args = action == "install" ? $"install {token}" : action;
            if (online.Checked) args += " --online";
            token = "";
            online.Enabled = buttons.Enabled = install.Enabled = false;
            output.Text = message;
            try
            {
                var (code, text) = await Task.Run(() => Backend.RunPython("allplay.py", args, 480000));
                using var doc = JsonDocument.Parse(text);
                var result = doc.RootElement;
                output.Text = result.GetProperty("msg").GetString()?.ReplaceLineEndings();
                if (action == "check" && code == 0 && result.GetProperty("ok").GetBoolean()
                    && result.TryGetProperty("token", out var t) && t.GetString() is string value
                    && Regex.IsMatch(value, "^[a-f0-9]{64}$"))
                    token = value;
            }
            catch (JsonException)
            {
                output.Text = "无法读取检查结果，请确认 Python 运行时和安装脚本完整。";
            }
            finally
            {
                online.Enabled = buttons.Enabled = true;
                install.Enabled = token.Length > 0;
            }
        }
        latest.Click += async (_, _) => await Run("latest", "正在查询 GitHub Actions…");
        check.Click += async (_, _) => await Run("check", "正在校验安装包并检查车机…");
        install.Click += async (_, _) =>
        {
            if (MessageBox.Show(output.Text + "\n\n将备份已有目录并切换程序文件。安装后不会自动启动服务。",
                "确认已安全驻车并安装 AllPlay？", MessageBoxButtons.YesNo, MessageBoxIcon.Warning,
                MessageBoxDefaultButton.Button2) == DialogResult.Yes)
                await Run("install", "正在复核版本、备份并安装…");
        };
        return panel;
    }
}
