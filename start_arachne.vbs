Set shell = CreateObject("WScript.Shell")

home = shell.ExpandEnvironmentStrings("%USERPROFILE%")

shell.Run "pythonw.exe """ & home & "\Downloads\Arachne\arachne.py""", 0, False