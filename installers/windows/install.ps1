# HızlıMutabakat ERP Connector (hmut) — Windows kurulumu (MSI/winget yayınlanana kadar)
#
#   powershell -ExecutionPolicy Bypass -File install.ps1        (Yönetici PowerShell)
#
# Doğrulama: indirilen hmut.exe'nin (1) SHA256SUMS'taki özetle aynı olması ve (2) geçerli
# Authenticode imzası taşıması (yayıncı: HizliMutabakat). Biri tutmazsa kurulum yapılmaz.
# 32-bit ODBC kullanan eski ERP'ler için: -Arch x86
param(
  [ValidateSet("x64", "x86")] [string]$Arch = "x64",
  [string]$ReleaseBase = "https://hizlimutabakat.com/connector/releases",
  [string]$ExpectedPublisher = "HizliMutabakat"
)
$ErrorActionPreference = "Stop"
function Fail($m) { Write-Host "[hmut] HATA: $m" -ForegroundColor Red; exit 1 }
if (-not $ReleaseBase.StartsWith("https://")) { Fail "Yayın adresi https olmalı." }
$principal = New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) { Fail "Yönetici PowerShell ile çalıştırın." }
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

$tmp = Join-Path $env:TEMP ("hmut-" + [guid]::NewGuid())
New-Item -ItemType Directory -Path $tmp | Out-Null
try {
  $latest = Invoke-RestMethod "$ReleaseBase/latest.json"
  $version = $latest.version
  $artifact = "hmut-windows-$Arch.exe"
  Write-Host "[hmut] Sürüm $version indiriliyor ($artifact)…"
  Invoke-WebRequest "$ReleaseBase/$version/SHA256SUMS" -OutFile "$tmp\SHA256SUMS" -UseBasicParsing
  Invoke-WebRequest "$ReleaseBase/$version/$artifact" -OutFile "$tmp\$artifact" -UseBasicParsing
  Invoke-WebRequest "$ReleaseBase/$version/hmut-service.exe" -OutFile "$tmp\hmut-service.exe" -UseBasicParsing

  $sums = @{}
  Get-Content "$tmp\SHA256SUMS" | ForEach-Object { $p = $_ -split '\s+'; if ($p.Length -ge 2) { $sums[$p[1].TrimStart('*')] = $p[0].ToLower() } }
  foreach ($f in @($artifact, "hmut-service.exe")) {
    $hash = (Get-FileHash "$tmp\$f" -Algorithm SHA256).Hash.ToLower()
    if ($sums[$f] -ne $hash) { Fail "$f özeti tutmuyor. Kurulum yapılmadı." }
    $sig = Get-AuthenticodeSignature "$tmp\$f"
    if ($sig.Status -ne "Valid" -or $sig.SignerCertificate.Subject -notmatch $ExpectedPublisher) {
      Fail "$f geçerli bir yayıncı imzası taşımıyor. Kurulum yapılmadı."
    }
  }

  $dir = Join-Path $env:ProgramFiles "HizliMutabakat\hmut"
  $data = Join-Path $env:ProgramData "HizliMutabakat\hmut"
  New-Item -ItemType Directory -Force -Path $dir, $data | Out-Null
  Copy-Item "$tmp\$artifact" "$dir\hmut.exe" -Force
  Copy-Item "$tmp\hmut-service.exe" "$dir\hmut-service.exe" -Force
  # Veri klasörü: yalnızca Administrators + SYSTEM
  icacls $data /inheritance:r /grant:r "*S-1-5-32-544:(OI)(CI)F" "*S-1-5-18:(OI)(CI)F" | Out-Null
  [Environment]::SetEnvironmentVariable("HMUT_HOME", $data, "Machine")
  [Environment]::SetEnvironmentVariable("HMUT_SECRET_BACKEND", "file", "Machine")
  $path = [Environment]::GetEnvironmentVariable("Path", "Machine")
  if ($path -notlike "*$dir*") { [Environment]::SetEnvironmentVariable("Path", "$path;$dir", "Machine") }

  & "$dir\hmut.exe" version | Out-Null
  if ($LASTEXITCODE -ne 0) { Fail "hmut çalıştırılamadı." }
  Write-Host "[hmut] Kurulum tamam: $version. Yeni bir Yönetici PowerShell açıp: hmut connect" -ForegroundColor Green
} finally {
  Remove-Item -Recurse -Force $tmp -ErrorAction SilentlyContinue
}
