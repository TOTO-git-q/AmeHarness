// Build from the repository root with csc /nologo /optimize+ /out:hb.exe .\tools\WindowsLauncher.cs
using System;
using System.Diagnostics;
using System.IO;
using System.Reflection;

internal static class WindowsLauncher
{
    private static int Main()
    {
        string directory = Path.GetDirectoryName(Assembly.GetExecutingAssembly().Location);
        string python = Environment.GetEnvironmentVariable("HARNESS_BOARD_PY");
        if (String.IsNullOrEmpty(python))
        {
            string bundled = Path.Combine(directory, "runtime", "python", "python.exe");
            python = File.Exists(bundled) ? bundled : "python.exe";
        }
        // Keep the caller's argument tail intact. Rebuilding it from Main(args)
        // mangles quoted JSON, empty arguments, backslashes, and multiline text.
        string line = Environment.CommandLine.TrimStart();
        int boundary = line[0] == '"' ? line.IndexOf('"', 1) + 1 : line.IndexOfAny(new char[] { ' ', '\t' });
        string tail = boundary < 0 ? "" : line.Substring(boundary);
        string arguments = "\"" + Path.Combine(directory, "board.py") + "\"" + tail;
        var start = new ProcessStartInfo(python, arguments) { UseShellExecute = false };
        try
        {
            using (Process child = Process.Start(start))
            {
                child.WaitForExit();
                return child.ExitCode;
            }
        }
        catch (System.ComponentModel.Win32Exception error)
        {
            Console.Error.WriteLine(error.Message);
            return 1;
        }
    }
}
