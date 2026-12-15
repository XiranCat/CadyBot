# CadyBot'u bilgisayarda başlatır: önce ngrok tünelini (ayrı pencerede), sonra botu (bu pencerede).
# Bot kapanınca bu betiğin açtığı ngrok da kapatılır.
#
# Kullanım:  baslat.cmd dosyasına çift tıkla
#   veya:    powershell -ExecutionPolicy Bypass -File .\baslat.ps1            (pencere modu)
#            powershell -ExecutionPolicy Bypass -File .\baslat.ps1 --headless (sunucu modu, çok kanal)

$ErrorActionPreference = "Stop"
Set-Location -LiteralPath $PSScriptRoot

function Stop-WithMessage([string]$Message) {
    Write-Host ""
    Write-Host "HATA: $Message" -ForegroundColor Red
    Write-Host ""
    # Çift tıklamayla açılan pencere hemen kapanmasın, mesaj okunabilsin
    Read-Host "Kapatmak için Enter'a bas" | Out-Null
    exit 1
}

# 1) Gerekenler var mı?
$python = Join-Path $PSScriptRoot "..\Kick-Bot\.venv\Scripts\python.exe"
if (-not (Test-Path -LiteralPath $python)) {
    Stop-WithMessage "Python bulunamadı: $python (Kick-Bot klasöründeki .venv gerekiyor)."
}
if (-not (Test-Path -LiteralPath (Join-Path $PSScriptRoot ".env"))) {
    Stop-WithMessage ".env dosyası yok. .env.example dosyasını kopyalayıp doldur."
}
$ngrok = Get-Command ngrok -ErrorAction SilentlyContinue
if (-not $ngrok) {
    Stop-WithMessage "ngrok bulunamadı. Kurulu olduğundan emin ol (winget install ngrok -s msstore)."
}

# Botun portu .env'den (sadece PORT satırı okunur; gizli değerlere dokunulmaz)
$port = 8000
$portLine = Get-Content -LiteralPath (Join-Path $PSScriptRoot ".env") -Encoding UTF8 |
    Where-Object { $_ -match '^\s*PORT\s*=\s*(\d+)\s*$' } | Select-Object -First 1
if ($portLine -and $portLine -match '(\d+)') { $port = [int]$Matches[1] }

# Bot zaten açık mı? Açıksa port dinleniyordur; ikinci bot aynı webhook'ları alıp her cezayı
# iki kez uygulamaya çalışır (ve port çakışmasıyla zaten çöker). Tünele dokunmadan dur.
$listening = $null
try {
    $listening = Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction Stop | Select-Object -First 1
} catch { }  # Kimse dinlemiyorsa hata verir: port boş demektir
if ($listening) {
    $owner = Get-Process -Id $listening.OwningProcess -ErrorAction SilentlyContinue
    $ownerText = if ($owner) { "$($owner.ProcessName), işlem no $($owner.Id)" } else { "işlem no $($listening.OwningProcess)" }
    Stop-WithMessage "Port $port zaten kullanımda ($ownerText). Bot zaten açık olabilir; önce o pencereyi kapat."
}

function Get-TunnelUrl {
    # ngrok'un yerel panelinden açık tünelin adresini okur; çalışmıyorsa $null
    try {
        $info = Invoke-RestMethod -Uri "http://127.0.0.1:4040/api/tunnels" -TimeoutSec 2
        $https = $info.tunnels | Where-Object { $_.public_url -like "https://*" } | Select-Object -First 1
        if ($https) { return $https.public_url }
    } catch { }
    return $null
}

# 2) Tünel: zaten açıksa ikinciyi açma (ücretsiz plan aynı adresi iki kez açamaz)
$startedNgrok = $null
$url = Get-TunnelUrl
if ($url) {
    Write-Host "ngrok zaten çalışıyor: $url" -ForegroundColor Yellow
} else {
    Write-Host "ngrok tüneli ayrı bir pencerede açılıyor (port $port)..."
    $startedNgrok = Start-Process -FilePath $ngrok.Source -ArgumentList "http", "$port" -PassThru -WindowStyle Minimized
    for ($i = 0; $i -lt 20 -and -not $url; $i++) {
        Start-Sleep -Milliseconds 500
        if ($startedNgrok.HasExited) { break }
        $url = Get-TunnelUrl
    }
    if (-not $url) {
        if (-not $startedNgrok.HasExited) { Stop-Process -Id $startedNgrok.Id -ErrorAction SilentlyContinue }
        Stop-WithMessage "ngrok tüneli açılamadı. Terminale 'ngrok http $port' yazıp hatayı oku (ör. authtoken)."
    }
}
Write-Host ""
Write-Host "Tünel hazır: $url" -ForegroundColor Green
Write-Host "Kick'teki Webhook URL şu olmalı:  $url/webhook" -ForegroundColor Green
Write-Host ""

# 3) Bot bu pencerede çalışır; kapanınca (pencere kapatma veya Ctrl+C) tünel de kapatılır
try {
    & $python -m src.main @args
    $botExit = $LASTEXITCODE
} finally {
    if ($startedNgrok -and -not $startedNgrok.HasExited) {
        Stop-Process -Id $startedNgrok.Id -ErrorAction SilentlyContinue
        Write-Host "ngrok tüneli kapatıldı."
    }
}
if ($botExit) {
    Write-Host ""
    Write-Host "Bot bir hatayla kapandı (kod $botExit). Yukarıdaki mesajı oku." -ForegroundColor Red
    Read-Host "Kapatmak için Enter'a bas"
}
exit $botExit
