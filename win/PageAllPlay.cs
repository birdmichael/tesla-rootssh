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
        Add(Ui.Group("MFi 身份文件（可选）"));
        var identity = new FlowLayoutPanel { AutoSize = true, WrapContents = false };
        var choose = Ui.Btn("选择文件夹…", 135);
        var clear = Ui.Btn("清除选择", 105);
        var state = Ui.Text("");
        state.Margin = new Padding(10, 9, 10, 0);
        identity.Controls.AddRange([choose, state, clear]);
        Add(identity);
        Add(Ui.Sub1("选择含有授权 identity.pk8 和 certificate.p7b 的文件夹。仅在确认安装后传至车机。"));
        Add(Ui.Group("AllPlay 最新正式版"));
        Add(Ui.Sub1("只读诊断仅需①页 SSH 连通，无需 GitHub 或安装包。检查安装条件需协议 2 正式包、可信车况和空闲证据。"));
        var buttons = new FlowLayoutPanel { AutoSize = true, WrapContents = false };
        var latest = Ui.Btn("刷新最新版本", 130);
        var verify = Ui.Btn("下载并校验", 130);
        var diagnose = Ui.Btn("只读诊断", 110);
        var check = Ui.Btn("检查安装条件", 150);
        var install = Ui.Primary("安装 / 更新", 150);
        install.Enabled = false;
        buttons.Controls.AddRange([latest, verify, diagnose, check, install]);
        Add(buttons);
        var output = new TextBox
        {
            ReadOnly = true, Multiline = true, ScrollBars = ScrollBars.Vertical,
            BackColor = Ui.Card, ForeColor = Ui.Fg, Width = 880, Height = 125,
            Text = "正在查询最新正式版…"
        };
        Add(output);
        Add(Ui.Group("安装后如何生效"));
        Add(Ui.Text("安装包会更新 /home/allplay-tesla/live 持久副本，从 /tmp 运行并立即启动。保留配对数据和车机更新设置。安装包不含 MFi 身份文件。"));
        Add(Ui.Sub1("上游启动流程可能重启中控和蓝牙、屏蔽 OTA，并向 U 盘写入诊断数据。启动前请阅读项目说明。"));
        var docs = new LinkLabel { AutoSize = true, LinkColor = Ui.Accent, Text = "查看 AllPlay 安装与使用说明" };
        docs.LinkClicked += (_, _) =>
        {
            const string url = "https://github.com/birdmichael/allplay-tesla";
            try { Process.Start(new ProcessStartInfo(url) { UseShellExecute = true }); }
            catch { MessageBox.Show(url, "请在浏览器中打开"); }
        };
        Add(docs);

        int requestId = 0;
        string token = "";
        string operation = "install";
        string? mfiDir = null;
        void SelectIdentity(string? folder)
        {
            requestId++;
            mfiDir = folder;
            operation = "install";
            install.Text = "安装 / 更新";
            token = "";
            install.Enabled = false;
            clear.Visible = folder != null;
            choose.Text = folder == null ? "选择文件夹…" : "重新选择…";
            state.Text = folder == null ? "未选择，更新时保留车机已有身份" : "已选择匹配的证书和私钥";
        }
        SelectIdentity(null);
        async Task Run(string action, string message, string? folder = null)
        {
            bool query = action == "latest";
            int request = ++requestId;
            var verb = action == "install" ? operation : action;
            var args = action == "install" ? $"{verb} {token}" : action;
            operation = "install";
            install.Text = "安装 / 更新";
            if ((verb is "mfi" or "check" or "install" or "repair" or "repair-reset" or "upgrade-repair") && (folder ?? mfiDir) is string path)
                args += $" --mfi-dir \"{Path.Combine(path, ".")}\"";
            token = "";
            install.Enabled = false;
            if (query) latest.Enabled = false;
            else identity.Enabled = buttons.Enabled = false;
            output.Text = message;
            try
            {
                var (code, text) = await Task.Run(() => Backend.RunPython("allplay.py", args, 1080000));
                if (panel.IsDisposed || request != requestId) return;
                using var doc = JsonDocument.Parse(text);
                var result = doc.RootElement;
                output.Text = result.GetProperty("msg").GetString()?.ReplaceLineEndings();
                if (code != 0 || !result.GetProperty("ok").GetBoolean()) return;
                if (action == "mfi") SelectIdentity(folder);
                if (action == "install") SelectIdentity(null);
                if (action == "check" && result.TryGetProperty("token", out var t) && t.GetString() is string value
                    && Regex.IsMatch(value, "^[a-f0-9]{64}$")
                    && result.TryGetProperty("operation", out var op) && op.GetString() is string name
                    && (name is "install" or "repair" or "repair-reset" or "upgrade-repair" or "recover"))
                {
                    token = value;
                    operation = name;
                    install.Text = name switch {
                        "repair-reset" => "修复并重置更新模式", "repair" => "修复同版本", "upgrade-repair" => "修复并升级", "recover" => "恢复中断安装", _ => "安装 / 更新"
                    };
                }
            }
            catch (JsonException)
            {
                output.Text = "无法读取检查结果，请确认 Python 运行时和安装脚本完整。";
            }
            finally
            {
                if (!panel.IsDisposed && query) latest.Enabled = true;
                if (!panel.IsDisposed && !query)
                {
                    identity.Enabled = buttons.Enabled = true;
                    install.Enabled = token.Length > 0;
                }
            }
        }
        choose.Click += async (_, _) =>
        {
            using var picker = new FolderBrowserDialog
            {
                Description = "选择包含 identity.pk8 和 certificate.p7b 的文件夹",
                UseDescriptionForTitle = true, ShowNewFolderButton = false
            };
            if (picker.ShowDialog(panel) != DialogResult.OK) return;
            SelectIdentity(null);
            await Run("mfi", "正在本机校验 MFi 文件…", picker.SelectedPath);
        };
        clear.Click += (_, _) =>
        {
            SelectIdentity(null);
            output.Text = "未选择本地身份文件。检查安装条件时将读取车机已有身份状态。";
        };
        bool queried = false;
        async void QueryOnFirstShow(object? sender, EventArgs e)
        {
            if (!panel.Visible || queried || !panel.IsHandleCreated || !buttons.Enabled) return;
            queried = true;
            await Run("latest", "正在查询 GitHub Releases…");
        }
        panel.HandleCreated += QueryOnFirstShow;
        panel.VisibleChanged += QueryOnFirstShow;
        latest.Click += async (_, _) => await Run("latest", "正在查询 GitHub Releases…");
        verify.Click += async (_, _) => await Run("verify", "正在下载并校验最新完整包…");
        diagnose.Click += async (_, _) => await Run("diagnose", "正在读取车机安装标记…");
        check.Click += async (_, _) => await Run("check", "正在校验安装包并检查车机…");
        install.Click += async (_, _) =>
        {
            if (MessageBox.Show(output.Text + "\n\n本次操作可能立即启动 AllPlay，可能重启中控和蓝牙、屏蔽 OTA，并向 U 盘写入诊断数据。请保持驻车和 SSH 连接，等待健康检查或回滚完成。",
                $"确认已安全驻车并执行「{install.Text}」？", MessageBoxButtons.YesNo, MessageBoxIcon.Warning,
                MessageBoxDefaultButton.Button2) == DialogResult.Yes)
                await Run("install", "正在复核版本、安装并检查启动状态，请保持驻车…");
        };
        return panel;
    }
}
