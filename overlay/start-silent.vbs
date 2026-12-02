' AIUsageTracker silent launcher
' Starts Monitor (ASP.NET Core 10 from user-local dotnet) then Tracker (WPF from system .NET).
' Clears proxy env vars inherited from other sessions so the Codex query goes direct.

Option Explicit

Dim sh, env, appDir, files, python, exitCode
Set sh = CreateObject("WScript.Shell")
Set env = sh.Environment("PROCESS")
Set files = CreateObject("Scripting.FileSystemObject")

appDir = files.GetParentFolderName(WScript.ScriptFullName)

' --- strip proxy vars ---
On Error Resume Next
env.Remove "HTTP_PROXY"
env.Remove "HTTPS_PROXY"
env.Remove "http_proxy"
env.Remove "https_proxy"
env.Remove "ALL_PROXY"
env.Remove "all_proxy"
env.Remove "NO_PROXY"
On Error GoTo 0

' --- 1) Prepare the quota archive and start Monitor through the shared launcher. ---
python = env("AI_USAGE_TRACKER_WIDGET_PYTHON")
If python = "" Then python = "pythonw.exe"
exitCode = sh.Run("""" & python & """ """ & appDir & "\launch.pyw"" --monitor-only", 0, True)
If exitCode <> 0 Then WScript.Quit exitCode
WScript.Sleep 8000

' --- 2) Tracker uses the original environment's WindowsDesktop runtime. ---
sh.Run """" & appDir & "\Tracker\AIUsageTracker.exe""", 1, False
