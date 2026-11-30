# Start the web app locally on Windows.
# If this window was opened before ANTHROPIC_API_KEY was saved with setx, it can't see the key;
# read it from the saved user settings for this process only (it is never printed).
param([int]$Port = 8000)

if (-not $env:ANTHROPIC_API_KEY) {
    $env:ANTHROPIC_API_KEY = [Environment]::GetEnvironmentVariable("ANTHROPIC_API_KEY", "User")
}
if (-not $env:ANTHROPIC_API_KEY) {
    Write-Error "ANTHROPIC_API_KEY is not set. Run: setx ANTHROPIC_API_KEY sk-ant-..."
    exit 2
}
Set-Location (Split-Path $PSScriptRoot -Parent)
erfaert-web --port $Port
