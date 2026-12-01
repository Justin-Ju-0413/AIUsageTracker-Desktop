' AIUsageTracker silent launcher
' Starts Monitor (ASP.NET Core 10 from user-local dotnet) then Tracker (WPF from system .NET).
' Clears proxy env vars inherited from other sessions so the Codex query goes direct.

Option Explicit

Dim sh, env, appDir, userDotnet, previousDotnetRoot, files
Set sh = CreateObject("WScript.Shell")
Set env = sh.Environment("PROCESS")
Set files = CreateObject("Scripting.FileSystemObject")

appDir = files.GetParentFolderName(WScript.ScriptFullName)
userDotnet = sh.ExpandEnvironmentStrings("%LOCALAPPDATA%\dotnet")
previousDotnetRoot = env("DOTNET_ROOT")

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

' --- 1) Monitor: needs Microsoft.AspNetCore.App 10 (user-local runtime) ---
If previousDotnetRoot = "" And files.FolderExists(userDotnet) Then env("DOTNET_ROOT") = userDotnet
sh.Run """" & appDir & "\Monitor\AIUsageTracker.Monitor.exe""", 0, False
WScript.Sleep 8000

' --- 2) Tracker: WPF, must use system WindowsDesktop runtime ---
On Error Resume Next
If previousDotnetRoot = "" Then env.Remove "DOTNET_ROOT"
On Error GoTo 0
sh.Run """" & appDir & "\Tracker\AIUsageTracker.exe""", 1, False
