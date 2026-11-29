# ============================================================
#   MalStore Bot - SERVERNI SOZLASH (bir marta)
#   Bot kompyuter yonganda o'zi ishga tushadi - Windows'ga hech kim kirmasa ham
#   (Avtostart yorlig'i o'rniga Windows vazifasi: yorliq faqat Windows'ga kirilgandan
#   keyin ishlardi, tungi Windows yangilanishidan keyin bot ertalabgacha jim turardi).
#   Ixtiyoriy: xodimlar kompyuterni tasodifan o'chirmaydi (menyuda "O'chirish" yo'q, quvvat tugmasi ishlamaydi).
#   Windows administrator huquqini so'raydi - "Ha" ni bosing.
# ============================================================
param([switch]$Admin, [string]$TaskUser = '', [string]$BrowsersPath = '', [switch]$LockPower, [switch]$UnlockPower,
      [switch]$NoPause)
$ErrorActionPreference = 'Continue'   # PS 5.1 da Stop tashqi dasturlarning stderr'ida buziladi
$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location -LiteralPath $Root
$TaskName = 'MalStore Bot'

function Ok($m)   { Write-Host "[ok] $m" -ForegroundColor Green }
function Info($m) { Write-Host "[i] $m" -ForegroundColor Cyan }
function Warn($m) { Write-Host "[!] $m" -ForegroundColor Yellow }
function Ask($q)  { (Read-Host "$q (y/n)") -match '^[yYhH]' }
function Done($code) { if (-not $NoPause) { Read-Host 'Enter - yopish' | Out-Null }; exit $code }

function Get-BotProcs {
    $all = Get-CimInstance Win32_Process
    $main = @($all | Where-Object { $_.CommandLine -and (
        ($_.Name -eq 'cmd.exe' -and $_.CommandLine -like "*$Root*start_bot.bat*") -or
        ($_.Name -eq 'powershell.exe' -and $_.CommandLine -like '*malstore_loop.ps1*') -or
        ($_.Name -eq 'python.exe' -and $_.CommandLine -like '*bot.py*' -and $_.ExecutablePath -like "$Root\venv\*")) })
    # venv'dagi python.exe asl Python'ni bola jarayon qilib ishga tushiradi - uni ham
    $ids = @($main | ForEach-Object { $_.ProcessId })
    $kids = @($all | Where-Object { $_.Name -eq 'python.exe' -and $ids -contains $_.ParentProcessId })
    @($main + $kids) | Sort-Object ProcessId -Unique
}

# Kompyuterni o'chirishni taqiqlash (barcha foydalanuvchilar uchun): Pusk menyusi, Ctrl+Alt+Del va kirish ekranida
# "O'chirish"/"Qayta yuklash" yo'q, quvvat va uyqu tugmalari hech narsa qilmaydi. Windows yangilanishlari avvalgidek
# qayta yuklaydi - botlar o'zi ko'tariladi. Egasi o'chirishi: Win+R -> shutdown /s /t 0 yoki quvvat tugmasini
# 4 soniya bosib turish. Taqiqni olib tashlash: server_setup.bat va "n" javobi.
function Set-PowerLock([bool]$on) {
    $exp = 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Policies\Explorer'
    $sys = 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Policies\System'
    if (-not (Test-Path $exp)) { New-Item -Path $exp -Force | Out-Null }
    $btn = '4f971e89-eebd-4455-a8de-9e59040e7347'   # SUB_BUTTONS
    $pwr = '7648efa3-dd9c-4e3e-b566-50f929386280'   # PBUTTONACTION: 0 hech narsa, 3 o'chirish
    $slp = '96996bc0-ad50-47ec-923b-6f41874dd9eb'   # SBUTTONACTION: 0 hech narsa, 1 uyqu
    if ($on) {
        Set-ItemProperty -Path $exp -Name NoClose -Type DWord -Value 1
        Set-ItemProperty -Path $sys -Name ShutdownWithoutLogon -Type DWord -Value 0
        $p, $s = 0, 0
    } else {
        Remove-ItemProperty -Path $exp -Name NoClose -ErrorAction SilentlyContinue
        Set-ItemProperty -Path $sys -Name ShutdownWithoutLogon -Type DWord -Value 1
        $p, $s = 3, 1
    }
    foreach ($kind in '/setacvalueindex', '/setdcvalueindex') {
        powercfg $kind SCHEME_CURRENT $btn $pwr $p | Out-Null
        powercfg $kind SCHEME_CURRENT $btn $slp $s | Out-Null
    }
    powercfg /setactive SCHEME_CURRENT | Out-Null
    if ($on) { Ok "Kompyuterni tasodifan o'chirib bo'lmaydi: menyuda `"O'chirish`" yo'q, quvvat tugmasi ishlamaydi." }
    else { Ok "O'chirish taqiqi olib tashlandi: menyu va quvvat tugmasi odatdagidek." }
}

# ---------------- administrator qismi ----------------
if ($Admin) {
    $code = 0
    try {
        $ps = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
        $arg = '-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "{0}"' -f (Join-Path $Root 'malstore_loop.ps1')
        if ($BrowsersPath) { $arg += ' -BrowsersPath "{0}"' -f $BrowsersPath }
        $action = New-ScheduledTaskAction -Execute $ps -Argument $arg -WorkingDirectory $Root
        $trigger = New-ScheduledTaskTrigger -AtStartup
        $trigger.Delay = 'PT45S'   # tarmoq ko'tarilsin; xarajatlar boti 30 s da - bir vaqtda emas
        # S4U: foydalanuvchi nomidan, Windows'ga kirmasdan va parol saqlamasdan
        $principal = New-ScheduledTaskPrincipal -UserId $TaskUser -LogonType S4U -RunLevel Limited
        # vaqt chegarasisiz (standart holatda Windows vazifani 3 kundan keyin o'ldiradi!), yiqilsa - qayta
        $settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -AllowStartIfOnBatteries `
            -DontStopIfGoingOnBatteries -StartWhenAvailable -MultipleInstances IgnoreNew `
            -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1)
        $settings.Priority = 5
        Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Principal $principal `
            -Settings $settings -Force `
            -Description 'MalStore Bot: kompyuter yonganda, Windowsga kirmasdan ishga tushadi (server_setup.ps1)' | Out-Null
        Ok "Vazifa yaratildi: kompyuter yonganidan 45 soniya o'tib bot ishga tushadi, Windows'ga kirish shart emas."
    } catch { Warn "Vazifa yaratilmadi: $($_.Exception.Message)"; $code = 2 }

    powercfg /change standby-timeout-ac 0 | Out-Null
    powercfg /change hibernate-timeout-ac 0 | Out-Null
    if ($LockPower -or $UnlockPower) { Set-PowerLock ([bool]$LockPower) }
    if ($code -eq 0) {
        # avval tsikllar (aks holda ular botni darrov qayta yoqadi), keyin python
        foreach ($p in (Get-BotProcs | Sort-Object { $_.Name -eq 'python.exe' })) {
            try { Stop-Process -Id $p.ProcessId -Force -ErrorAction Stop } catch {}
        }
        Start-Sleep -Seconds 2
        try { Start-ScheduledTask -TaskName $TaskName -ErrorAction Stop; Ok 'Vazifa ishga tushirildi.' }
        catch { Warn "Vazifa ishga tushmadi: $($_.Exception.Message)"; $code = 3 }
    }
    exit $code
}

# ---------------- oddiy qism (foydalanuvchi nomidan) ----------------
if (-not (Test-Path (Join-Path $Root 'bot.py')) -or -not (Test-Path (Join-Path $Root 'venv\Scripts\python.exe'))) {
    Warn "Bu yerda bot yoki venv yo'q ($Root). Avval install.bat."; Done 1
}
if (-not (Test-Path (Join-Path $Root 'malstore_loop.ps1'))) {
    Warn "malstore_loop.ps1 yo'q - avval botni yangilang (update.bat yoki Telegram orqali arxiv), keyin qayta."; Done 1
}
$port = 8081
try {
    $cfg = Get-Content (Join-Path $Root 'config.json') -Raw | ConvertFrom-Json
    if ($null -ne $cfg.api_port) { $port = [int]$cfg.api_port }
} catch {}

function Test-Bot([int]$seconds) {
    for ($i = 0; $i -lt $seconds; $i += 3) {
        if ($port -gt 0) {
            try {
                $r = Invoke-WebRequest "http://127.0.0.1:$port/api/health" -UseBasicParsing -TimeoutSec 3
                if ($r.Content -match '"ok"') { return $true }
            } catch {}
        } elseif (Get-BotProcs | Where-Object { $_.Name -eq 'python.exe' }) { return $true }
        Start-Sleep -Seconds 3
    }
    return $false
}

Write-Host ''
Info "Sozlash: MalStore bot kompyuter yonganda o'zi ishga tushadi, Windows'ga kirish shart emas."
# Playwright brauzeri (Chromium) shu foydalanuvchi papkasida - vazifaga yo'lini aniq beramiz
$pw = Join-Path $env:LOCALAPPDATA 'ms-playwright'
Info "Xodimlar odat bo'yicha kompyuterni o'chirib qo'yishi mumkin - unda bot ertalabgacha jim turadi."
$wantLock = Ask "Menyudan `"O'chirish`"ni olib tashlab, quvvat tugmasini o'chirib qo'yaymi? (tavsiya; `"n`" - taqiqni olib tashlash)"
$me = "$env:USERDOMAIN\$env:USERNAME"
Info 'Keyingi qadam administrator huquqi bilan - Windows so''raydi, "Ha" ni bosing.'
$argList = "-NoProfile -ExecutionPolicy Bypass -File `"$PSCommandPath`" -Admin -TaskUser `"$me`""
if (Test-Path $pw) { $argList += " -BrowsersPath `"$pw`"" }
$argList += $(if ($wantLock) { ' -LockPower' } else { ' -UnlockPower' })
$adminCode = -1
try {
    $p = Start-Process powershell.exe -Verb RunAs -ArgumentList $argList -Wait -PassThru
    $adminCode = $p.ExitCode
} catch { Warn "Administrator huquqi berilmadi - vazifa yaratilmadi." }

$ok = $false
if ($adminCode -eq 0) {
    Info "Bot vazifadan ishga tushganini tekshiryapman (bir daqiqagacha)..."
    $ok = Test-Bot 90
}
$lnk = Join-Path ([Environment]::GetFolderPath('Startup')) 'MalStore Bot.lnk'
if ($ok) {
    Ok "Bot Windows vazifasidan ishlayapti - endi har qanday qayta yuklashdan keyin o'zi ko'tariladi."
    if (Test-Path $lnk) { Remove-Item $lnk -Force; Ok "Eski avtostart yorlig'i olib tashlandi (uning o'rnini vazifa egalladi)." }
} else {
    Warn "Bot vazifadan ishga tushganiga ishonch hosil qilib bo'lmadi - eski usulda yoqaman, yorliq qoladi."
    try { $info = Get-ScheduledTaskInfo -TaskName $TaskName -ErrorAction Stop; Warn ("Vazifa: oxirgi ishga tushish kodi {0}" -f $info.LastTaskResult) } catch {}
    if (-not (Test-Bot 3)) {
        Start-Process -FilePath 'wscript.exe' -ArgumentList ('"{0}"' -f (Join-Path $Root 'start_hidden.vbs')) -WorkingDirectory $Root   # oynasiz
    }
}
Write-Host ''
Write-Host '=============================================================' -ForegroundColor Green
Write-Host " Tayyor. Telegram'da botga yozib tekshiring." -ForegroundColor Green
Write-Host '=============================================================' -ForegroundColor Green
Done ($(if ($ok) { 0 } else { 1 }))
