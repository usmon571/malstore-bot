# MalStore Bot - Windows vazifasi ("MalStore Bot") uchun tsikl: kompyuter yonganda, Windows'ga hech kim
# kirmasa ham bot ishlaydi. Bot to'xtasa (yiqilsa yoki Telegram orqali yangilansa) - 10 soniyada qayta yonadi.
# Oyna yo'q: vazifa fonda ishlaydi. Loglar: bot.log. O'rnatish: server_setup.bat.
param([string]$BrowsersPath = '')
$ErrorActionPreference = 'Continue'
Set-Location -LiteralPath $PSScriptRoot
# Playwright brauzeri foydalanuvchi papkasida - vazifa uchun yo'lini aniq beramiz
if ($BrowsersPath -and (Test-Path -LiteralPath $BrowsersPath)) { $env:PLAYWRIGHT_BROWSERS_PATH = $BrowsersPath }
$env:MALSTORE_LOOP = 'task'   # bot o'zini vazifa aylantirayotganini biladi (yangilashdan keyin qayta yonish uchun)
$startBat = Join-Path $PSScriptRoot 'start_bot.bat'
while ($true) {
    # yangilash requirements.txt'ni o'zgartirgan, pip esa bot ishlab turganida fayllarni almashtira olmagan
    if (Test-Path -LiteralPath 'deps.pending') {
        & cmd.exe /c "venv\Scripts\python.exe -m pip install -q -r requirements.txt --disable-pip-version-check >> bot.log 2>&1"
        if ($LASTEXITCODE -eq 0) {
            & cmd.exe /c "venv\Scripts\python.exe -m playwright install chromium >> bot.log 2>&1"
            Remove-Item -LiteralPath 'deps.pending' -Force
        }
    }
    Add-Content -LiteralPath 'bot.log' -Encoding ASCII -Value ("`r`n===== ishga tushdi (vazifa): {0:yyyy-MM-dd HH:mm:ss} =====" -f (Get-Date))
    # MALSTORE_LOOP_OF=...\start_bot.bat - belgi: eski update.bat va eski selfupdate.py tsiklni buyruq qatoridagi
    # "papka\start_bot.bat" orqali taniydi. Belgi bo'lmasa, ular "tsikl yo'q" deb ikkinchi nusxani yoqib yuborardi.
    & cmd.exe /c "set `"MALSTORE_LOOP_OF=$startBat`" & venv\Scripts\python.exe bot.py >> bot.log 2>&1"
    Add-Content -LiteralPath 'bot.log' -Encoding ASCII -Value ("===== to'xtadi: {0:yyyy-MM-dd HH:mm:ss} (kod {1}) - 10s dan keyin qayta" -f (Get-Date), $LASTEXITCODE)
    Start-Sleep -Seconds 10
}
