<#
.SYNOPSIS
    Starts the simulation engine, with drafting by the local model.

.DESCRIPTION
    Starts two local processes, both on loopback, and stops them on Ctrl+C:

      Simulation engine  http://127.0.0.1:5440
      TSS AI Gateway     127.0.0.1:5441          the shared gateway in -AiGatewayPath, with only its scenario route on

    It sends nothing to any target: a run still needs a registered target and a person's approval.

    The vLLM key is read at start from $env:MARSAD_VLLM_KEY, or from the LOCAL_UPSTREAM_API_KEY line of -VllmKeyFile.
    It is passed to the gateway process only and is never written to disk. The key shared by the engine and the
    gateway is random per start. Without a model, or with -NoDrafting, the engine starts and everything except
    drafting works.

.EXAMPLE
    .\Start-Simulation.ps1
.EXAMPLE
    .\Start-Simulation.ps1 -NoDrafting
#>
[CmdletBinding()]
param(
    [int]$Port = 5440,
    [int]$GatewayPort = 5441,
    [string]$DataFolder = '',
    [switch]$NoDrafting,
    [string]$AiGatewayPath = 'D:\Yousef\ai-gateway',
    [string]$VllmBaseUrl = 'http://127.0.0.1:8000/v1',
    [string]$VllmModel = 'qwen',
    [string]$VllmKeyFile = 'D:\Yousef\GRC\ai-gateway\.env'
)

$ErrorActionPreference = 'Stop'
$Children = New-Object System.Collections.Generic.List[System.Diagnostics.Process]

function New-Secret {
    $bytes = New-Object byte[] 32
    [System.Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytes)
    -join ($bytes | ForEach-Object { $_.ToString('x2') })
}

function Start-Child([string]$Name, [string]$Arguments, [string]$WorkDir, [hashtable]$Environment) {
    $info = New-Object System.Diagnostics.ProcessStartInfo
    $info.FileName = 'python'
    $info.Arguments = $Arguments
    $info.WorkingDirectory = $WorkDir
    $info.UseShellExecute = $false
    foreach ($key in $Environment.Keys) { $info.EnvironmentVariables[$key] = [string]$Environment[$key] }
    $process = [System.Diagnostics.Process]::Start($info)
    $Children.Add($process)
    Write-Host "[+] $Name started (pid $($process.Id))" -ForegroundColor Green
}

function Wait-Url([string]$Url, [int]$Seconds) {
    $deadline = (Get-Date).AddSeconds($Seconds)
    while ((Get-Date) -lt $deadline) {
        try { Invoke-WebRequest -Uri $Url -UseBasicParsing -TimeoutSec 2 | Out-Null; return $true } catch { Start-Sleep -Milliseconds 400 }
    }
    $false
}

function Test-PortFree([int]$Number) {
    -not (Get-NetTCPConnection -State Listen -LocalPort $Number -ErrorAction SilentlyContinue)
}

try {
    if (-not (Test-PortFree $Port)) { throw "Port $Port is already in use. The engine may be running already." }
    $engineEnv = @{ SIM_AGENT_PORT = $Port; SIM_AGENT_GATEWAY_KEY = '' }
    if ($DataFolder) { $engineEnv['SIM_AGENT_HOME'] = $DataFolder }

    $server = Join-Path $AiGatewayPath 'gateway_server.py'
    if (-not $NoDrafting) {
        if (-not (Test-Path (Join-Path $AiGatewayPath 'scenario.py'))) {
            Write-Warning "The TSS AI Gateway at $AiGatewayPath has no scenario route. Starting without drafting."
        } elseif (-not (Test-PortFree $GatewayPort)) {
            Write-Warning "Port $GatewayPort is in use. Starting without drafting."
        } else {
            # The gateway asks the model anew for each draft, so a model that starts later, or restarts, is used without starting this again.
            if (-not (Wait-Url ($VllmBaseUrl -replace '/v1/?$', '/health') 2)) { Write-Warning "The local model does not answer at $VllmBaseUrl yet. Drafts will work once it does." }
            $vllmKey = $env:MARSAD_VLLM_KEY
            if (-not $vllmKey -and (Test-Path $VllmKeyFile)) {
                $line = Get-Content $VllmKeyFile | Where-Object { $_ -match '^LOCAL_UPSTREAM_API_KEY=' } | Select-Object -First 1
                if ($line) { $vllmKey = $line.Substring($line.IndexOf('=') + 1).Trim() }
            }
            $secret = New-Secret
            # Every cloud key is blanked, so this instance has no way to a model outside this machine.
            Start-Child 'TSS AI Gateway' ('"' + $server + '"') $AiGatewayPath @{
                GATEWAY_HOST = '127.0.0.1'; GATEWAY_PORT = $GatewayPort; GATEWAY_MASTER_KEY = $secret; GATEWAY_CORS_ORIGINS = ''
                LOCAL_UPSTREAM_MODELS = $VllmModel; LOCAL_UPSTREAM_MODEL = ''; LOCAL_UPSTREAM_BASE_URL = $VllmBaseUrl; LOCAL_UPSTREAM_API_KEY = "$vllmKey"
                SCENARIO_ENABLED = 'true'; SCENARIO_PAUSED = 'false'; SCENARIO_LOCAL_MODEL = $VllmModel
                ADVISER_ENABLED = 'false'; ADVISER_EXTERNAL_MODEL = ''
                GLM_API_KEY = ''; OPENAI_API_KEY = ''; GEMINI_API_KEY = ''
            }
            if (-not (Wait-Url "http://127.0.0.1:$GatewayPort/health" 20)) { throw 'The TSS AI Gateway did not start.' }
            $engineEnv['SIM_AGENT_GATEWAY_KEY'] = $secret
            $engineEnv['SIM_AGENT_GATEWAY_URL'] = "http://127.0.0.1:$GatewayPort"
        }
    }
    Start-Child 'Simulation engine' '-m sim_agent serve' $PSScriptRoot $engineEnv

    while ($true) {
        Start-Sleep -Seconds 1
        foreach ($child in $Children) {
            if ($child.HasExited) { throw "A process (pid $($child.Id)) stopped unexpectedly." }
        }
    }
}
finally {
    foreach ($child in $Children) {
        if (-not $child.HasExited) { try { $child.Kill() } catch { } }
    }
}
