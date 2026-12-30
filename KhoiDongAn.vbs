Option Explicit
Dim shell, fso, scriptDir, managerPy, extraArgs, i, cmd

Set shell = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")

scriptDir = fso.GetParentFolderName(WScript.ScriptFullName)
managerPy = scriptDir & "\manager.py"

extraArgs = ""
For i = 0 To WScript.Arguments.Count - 1
    extraArgs = extraArgs & " " & WScript.Arguments(i)
Next

If Not fso.FileExists(managerPy) Then
    MsgBox "Khong tim thay manager.py trong: " & scriptDir, 16, "Codex Account Manager"
    WScript.Quit 1
End If

' Try pythonw.exe first (no console window), fallback to pyw.exe, then python.exe hidden
On Error Resume Next
cmd = "pythonw.exe """ & managerPy & """" & extraArgs
shell.Run cmd, 0, False
If Err.Number <> 0 Then
    Err.Clear
    cmd = "pyw.exe -3 """ & managerPy & """" & extraArgs
    shell.Run cmd, 0, False
End If
If Err.Number <> 0 Then
    Err.Clear
    cmd = "python.exe """ & managerPy & """" & extraArgs
    shell.Run cmd, 0, False
End If
If Err.Number <> 0 Then
    MsgBox "Khong tim thay Python (pythonw/pyw/python). Vui long cai Python 3.10+ va tich 'Add Python to PATH'.", 48, "Codex Account Manager"
    WScript.Quit 1
End If
On Error GoTo 0
