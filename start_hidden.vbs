' MalStore Bot: start_bot.bat'ni OYNASIZ ishga tushiradi - Avtostart yorlig'i va qo'lda yoqish uchun.
' Bot fonda ishlaydi: qora oyna yo'q, uni tasodifan yopib bo'lmaydi.
' To'xtatish: server_setup.bat yoki Vazifalar dispetcheri (python.exe).
Set fso = CreateObject("Scripting.FileSystemObject")
dir = fso.GetParentFolderName(WScript.ScriptFullName)
Set sh = CreateObject("WScript.Shell")
sh.CurrentDirectory = dir
' 0 = oyna yashirin, False = kutmaslik
sh.Run "cmd.exe /c """"" & dir & "\start_bot.bat""""", 0, False
