Option Explicit
Dim shell, fso, root, component, command
Set shell = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
shell.Environment("PROCESS")("GEMINI_BOOTSTRAP_HIDDEN") = "1"
root = fso.GetParentFolderName(fso.GetParentFolderName(WScript.ScriptFullName))
If WScript.Arguments.Count <> 1 Then WScript.Quit 2
component = WScript.Arguments(0)
If component = "Browser" Then
  command = "powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -File """ & root & "\deploy\run-at-logon.ps1"" -Component Browser"
ElseIf component = "Proxy" Then
  command = "powershell.exe -NoProfile -ExecutionPolicy Bypass -File """ & root & "\start.ps1"""
Else
  WScript.Quit 2
End If
shell.Run command, 0, False
