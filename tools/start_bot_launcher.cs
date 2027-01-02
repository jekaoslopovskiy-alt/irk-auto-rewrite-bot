using System;
using System.Diagnostics;
using System.IO;
using System.Text;

internal static class Program
{
    private static int Main(string[] args)
    {
        Console.OutputEncoding = Encoding.UTF8;
        Console.Title = "Na Kolesakh - Telegram Bot (24/7)";

        string baseDir = AppDomain.CurrentDomain.BaseDirectory.TrimEnd('\\');
        string batPath = Path.Combine(baseDir, "START_BOT.bat");

        if (!File.Exists(batPath))
        {
            Console.WriteLine("[ERROR] Не найден файл запуска: " + batPath);
            Console.WriteLine("Press any key to exit...");
            Console.ReadKey(true);
            return 1;
        }

        string extraArgs = (args != null && args.Length > 0) ? (" " + string.Join(" ", args)) : "";
        var psi = new ProcessStartInfo
        {
            FileName = "cmd.exe",
            Arguments = "/c \"\"" + batPath + "\"" + extraArgs + "\"",
            WorkingDirectory = baseDir,
            UseShellExecute = false
        };

        using (var proc = Process.Start(psi))
        {
            if (proc == null)
            {
                return 1;
            }
            proc.WaitForExit();
            return proc.ExitCode;
        }
    }
}
