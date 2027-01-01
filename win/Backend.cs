using System;
using System.Diagnostics;
using System.IO;
using System.Text;
using System.Text.Json;

namespace TeslaRootSSH;

// 调用外部进程 / python 后端
public static class Backend
{
    public static string BaseDir = AppContext.BaseDirectory;

    // 后端脚本目录（py 后端 + runtime，运行 exe 时释放到 BaseDir）
    public static string ScriptsDir => Path.Combine(BaseDir, "scripts");
    public static string RuntimeDir => Path.Combine(ScriptsDir, "runtime");

    // 运行期可写目录：fixip.sh / *.log / *.out / job.txt / remote 都写这里，
    // 不写 scripts/（与 mac 版 ssh_keys.run_dir() 同一约定：%APPDATA%\TeslaRootSSH\run）。
    // 写进包内目录在 mac 上会破坏代码签名封条 → TCC 授权失效；win 也统一挪出来。
    public static string RunDir
    {
        get
        {
            var d = Path.Combine(
                Environment.GetFolderPath(Environment.SpecialFolder.ApplicationData),
                "TeslaRootSSH", "run");
            Directory.CreateDirectory(d);
            return d;
        }
    }

    // python 可执行（优先内嵌 runtime，其次系统）
    public static string PythonExe
    {
        get
        {
            var embedded = Path.Combine(RuntimeDir, "python.exe");
            if (File.Exists(embedded)) return embedded;
            return "python";
        }
    }

    public static (int code, string output) RunShell(string cmd, string? env = null, int timeoutMs = 30000)
    {
        try
        {
            var psi = new ProcessStartInfo
            {
                FileName = "cmd.exe",
                Arguments = "/c " + cmd,
                RedirectStandardOutput = true,
                RedirectStandardError = true,
                UseShellExecute = false,
                CreateNoWindow = true,
                StandardOutputEncoding = Encoding.UTF8,
                StandardErrorEncoding = Encoding.UTF8
            };
            if (env != null) psi.EnvironmentVariables["PYTHONPATH"] = env;
            using var p = Process.Start(psi)!;
            string o = p.StandardOutput.ReadToEnd();
            string e = p.StandardError.ReadToEnd();
            if (!p.WaitForExit(timeoutMs)) { try { p.Kill(true); } catch { } return (124, o + e); }
            return (p.ExitCode, o + e);
        }
        catch (Exception ex) { return (1, ex.Message); }
    }

    public static (int code, string output) RunPython(string script, string args = "", int timeoutMs = 120000)
    {
        var psi = new ProcessStartInfo
        {
            FileName = PythonExe,
            Arguments = "\"" + Path.Combine(ScriptsDir, script) + "\" " + args,
            WorkingDirectory = ScriptsDir,
            RedirectStandardOutput = true,
            RedirectStandardError = true,
            UseShellExecute = false,
            CreateNoWindow = true,
            StandardOutputEncoding = Encoding.UTF8,
            StandardErrorEncoding = Encoding.UTF8
        };
        try
        {
            psi.EnvironmentVariables["PYTHONUTF8"] = "1";
            psi.EnvironmentVariables["PYTHONIOENCODING"] = "utf-8";
            psi.EnvironmentVariables["PYTHONDONTWRITEBYTECODE"] = "1";   // 别写 __pycache__ 进 scripts/
            using var p = Process.Start(psi)!;
            var oTask = p.StandardOutput.ReadToEndAsync();
            var eTask = p.StandardError.ReadToEndAsync();
            if (!p.WaitForExit(timeoutMs))
            {
                try { p.Kill(true); } catch { }
                return (124, "执行超时");
            }
            string o = oTask.Result;
            string e = eTask.Result;
            return (p.ExitCode, string.IsNullOrWhiteSpace(o) ? e : o);
        }
        catch (Exception ex) { return (1, ex.Message); }
    }

    // ── 车机 SSH（隧道端口 2200）──
    public static string SshExe
    {
        get
        {
            var sys = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.System), "OpenSSH", "ssh.exe");
            return File.Exists(sys) ? sys : "ssh.exe";
        }
    }

    // 本机生成的 id_tesla（不在仓库 / 发布物里；见 scripts/ssh_keys.py / issue #44）
    public static string TeslaKey
    {
        get
        {
            var p = Path.Combine(
                Environment.GetFolderPath(Environment.SpecialFolder.ApplicationData),
                "TeslaRootSSH", "ssh", "id_tesla");
            if (!File.Exists(p)) RunPython("ssh_keys.py", "", 60000);  // 首次运行生成
            return p;
        }
    }

    public static (int code, string output) SshRun(string command, int timeoutMs = 30000, bool fileContent = false)
    {
        var psi = new ProcessStartInfo
        {
            FileName = SshExe,
            RedirectStandardOutput = true,
            RedirectStandardError = true,
            UseShellExecute = false,
            CreateNoWindow = true,
            StandardOutputEncoding = Encoding.UTF8,
            StandardErrorEncoding = Encoding.UTF8
        };
        foreach (var a in new[]
        {
            "-i", TeslaKey, "-p", "2200",
            "-o", "StrictHostKeyChecking=no",
            "-o", "UserKnownHostsFile=NUL",
            "-o", "ConnectTimeout=6",
            "-o", "BatchMode=yes",
            "root@127.0.0.1", command
        }) psi.ArgumentList.Add(a);
        try
        {
            using var p = Process.Start(psi)!;
            var o = p.StandardOutput.ReadToEndAsync();
            var e = p.StandardError.ReadToEndAsync();
            if (!p.WaitForExit(timeoutMs)) { try { p.Kill(true); } catch { } return (124, "执行超时"); }
            // 诊断信息不能成为编辑器正文。命令页保留完整输出。
            var txt = fileContent && p.ExitCode == 0 ? o.Result : o.Result + e.Result;
            return (p.ExitCode, txt);
        }
        catch (Exception ex) { return (1, ex.Message); }
    }

    // 异步执行（UI 不卡）
    public static Task<(int code, string output)> SshRunAsync(string command, int timeoutMs = 30000, bool fileContent = false)
        => Task.Run(() => SshRun(command, timeoutMs, fileContent));

    // 隧道探测：与 mac car_config.py --tunnel-status 一致，失败时带具体原因
    public static (bool up, string error) TunnelStatus()
    {
        var (rc, o) = RunPython("car_config.py", "--tunnel-status");
        try
        {
            using var doc = JsonDocument.Parse(o.Trim());
            var r = doc.RootElement;
            if (r.TryGetProperty("up", out var up)
                && (up.ValueKind == JsonValueKind.True || up.ValueKind == JsonValueKind.False))
            {
                string err = "";
                if (r.TryGetProperty("error", out var er) && er.ValueKind == JsonValueKind.String)
                    err = er.GetString() ?? "";
                return (up.GetBoolean(), err);
            }
        }
        catch { }
        return (ServiceMgr.PortUp(2200), "");
    }

    // scp 上传/下载（文件管理页）
    public static (int code, string output) Scp(string src, string dst, bool up)
    {
        var scp = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.System), "OpenSSH", "scp.exe");
        var psi = new ProcessStartInfo
        {
            FileName = File.Exists(scp) ? scp : "scp.exe",
            RedirectStandardOutput = true,
            RedirectStandardError = true,
            UseShellExecute = false,
            CreateNoWindow = true,
            StandardOutputEncoding = Encoding.UTF8,
            StandardErrorEncoding = Encoding.UTF8
        };
        foreach (var a in new[]
        {
            "-i", TeslaKey, "-P", "2200",
            "-o", "StrictHostKeyChecking=no",
            "-o", "UserKnownHostsFile=NUL",
            "-o", "ConnectTimeout=6",
            src, dst
        }) psi.ArgumentList.Add(a);
        try
        {
            using var p = Process.Start(psi)!;
            var o = p.StandardOutput.ReadToEnd();
            var e = p.StandardError.ReadToEnd();
            p.WaitForExit(120000);
            return (p.ExitCode, o + e);
        }
        catch (Exception ex) { return (1, ex.Message); }
    }
}
