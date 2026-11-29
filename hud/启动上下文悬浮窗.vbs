Set fso = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")
hudPath = fso.GetParentFolderName(WScript.ScriptFullName) & "\context_hud.pyw"

' 优先使用 pythonw.exe 无黑框静默启动，找不到则退回 python.exe
pyExe = "pythonw"
On Error Resume Next
rc = shell.Run("cmd /c where pythonw >nul 2>&1", 0, True)
If rc <> 0 Then
  pyExe = "python"
End If
On Error GoTo 0

shell.Run """" & pyExe & """ """ & hudPath & """", 0, False
