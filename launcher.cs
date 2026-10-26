using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Windows.Forms;

class Program
{
    static string FindPythonw()
    {
        List<string> candidates = new List<string>();

        // 1. Collect candidates from PATH in priority order (skipping Microsoft Store WindowsApps stub)
        string pathEnv = Environment.GetEnvironmentVariable("PATH") ?? "";
        foreach (string rawDir in pathEnv.Split(';'))
        {
            string dir = rawDir.Trim();
            if (string.IsNullOrEmpty(dir) || dir.IndexOf("WindowsApps", StringComparison.OrdinalIgnoreCase) >= 0)
            {
                continue;
            }
            try
            {
                string pyw = Path.Combine(dir, "pythonw.exe");
                if (File.Exists(pyw))
                {
                    candidates.Add(pyw);
                }
            }
            catch { }
        }

        // 2. Collect candidates from %LOCALAPPDATA%\Programs\Python\Python3*
        string localAppData = Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData);
        string programsPy = Path.Combine(localAppData, "Programs", "Python");
        if (Directory.Exists(programsPy))
        {
            string[] dirs = Directory.GetDirectories(programsPy, "Python3*");
            Array.Sort(dirs);
            for (int i = dirs.Length - 1; i >= 0; i--)
            {
                string candidate = Path.Combine(dirs[i], "pythonw.exe");
                if (File.Exists(candidate) && !candidates.Contains(candidate))
                {
                    candidates.Add(candidate);
                }
            }
        }

        // Prefer a Python installation that already has PySide6 installed
        foreach (string pyw in candidates)
        {
            try
            {
                string baseDir = Path.GetDirectoryName(pyw);
                if (Directory.Exists(Path.Combine(baseDir, "Lib", "site-packages", "PySide6")))
                {
                    return pyw;
                }
            }
            catch { }
        }

        if (candidates.Count > 0)
        {
            return candidates[0];
        }

        return "pythonw.exe";
    }

    [STAThread]
    static int Main(string[] args)
    {
        string appDir = AppDomain.CurrentDomain.BaseDirectory;
        string mainPy = Path.Combine(appDir, "main.py");
        string pythonExe = FindPythonw();

        string argStr = "\"" + mainPy + "\"";
        if (args != null && args.Length > 0)
        {
            argStr += " " + string.Join(" ", args);
        }

        try
        {
            ProcessStartInfo psi = new ProcessStartInfo();
            psi.FileName = pythonExe;
            psi.Arguments = argStr;
            psi.WorkingDirectory = appDir;
            psi.UseShellExecute = false;
            psi.CreateNoWindow = true;
            Process.Start(psi);
            return 0;
        }
        catch (Exception ex)
        {
            MessageBox.Show(
                "Failed to launch ADBridge:\n" + ex.Message + "\n\nEnsure Python 3.9+ is installed or run setup.ps1.",
                "ADBridge Launch Error",
                MessageBoxButtons.OK,
                MessageBoxIcon.Error
            );
            return 1;
        }
    }
}
