$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot
if (-not $env:PORTAL_BASE_URL) { $env:PORTAL_BASE_URL = Read-Host "Portal URL (example https://portal.emarketinsights.com)" }
if (-not $env:CONNECTOR_NAME) { $env:CONNECTOR_NAME = Read-Host "EXACT existing connector name (case sensitive)" }
if (-not $env:PORTAL_CONNECTOR_SHARED_TOKEN) {
    $secret = Read-Host "Existing portal connector shared token" -AsSecureString
    $ptr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secret)
    try { $env:PORTAL_CONNECTOR_SHARED_TOKEN = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($ptr) }
    finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($ptr) }
}
if (-not $env:ADSP_LOCAL_API_BASE) { $env:ADSP_LOCAL_API_BASE = "http://localhost:50325" }
# Preserve the existing ADSP_LOCAL_API_BEARER environment variable if used.
$python = Join-Path $PSScriptRoot "..\.venv\Scripts\python.exe"
if (Test-Path $python) { & $python -u connector.py } else { py -u connector.py }
