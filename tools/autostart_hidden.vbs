Set fso = CreateObject("Scripting.FileSystemObject")
Set sh = CreateObject("WScript.Shell")
rootDir = fso.GetParentFolderName(fso.GetParentFolderName(WScript.ScriptFullName))
sh.CurrentDirectory = rootDir
cmd = "cmd.exe /c " & Chr(34) & Chr(34) & rootDir & "\START_BOT.bat" & Chr(34) & " --autostart" & Chr(34)
rc = sh.Run(cmd, 0, True)
WScript.Quit rc
