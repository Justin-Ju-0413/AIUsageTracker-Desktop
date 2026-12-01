' Desktop entry point: ask Task Scheduler to (re)start the AIUsageTracker task.
' Running through the task keeps Monitor + Tracker lifecycle independent of any shell.

Option Explicit
Dim sh
Set sh = CreateObject("WScript.Shell")
sh.Run "schtasks /run /tn ""AIUsageTracker""", 0, False
