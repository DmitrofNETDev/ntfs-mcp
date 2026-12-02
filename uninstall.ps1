<#
Removes ntfs-mcp: the Claude registrations, the per-user indexer and its data, and (with one admin prompt) the
NtfsMcpIndex service, "C:\Program Files\ntfs-mcp" and "C:\ProgramData\ntfs-mcp".
    powershell -ExecutionPolicy Bypass -File uninstall.ps1 [-KeepData] [-KeepFiles]
-KeepData keeps C:\ProgramData\ntfs-mcp (service config, snapshots, log). -KeepFiles keeps the program folder.
When run elevated with -ServiceOnly it only removes the service part (install.ps1 / this script use that).
#>
param([switch]$KeepData, [switch]$KeepFiles, [switch]$ServiceOnly)
$ErrorActionPreference = 'Continue'
$Name = 'NtfsMcpIndex'
$isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
    [Security.Principal.WindowsBuiltInRole]::Administrator)

function Remove-ServicePart {
    if (Get-Service $Name -ErrorAction SilentlyContinue) {
        Stop-Service $Name -Force -ErrorAction SilentlyContinue
        & sc.exe delete $Name | Out-Null
        Write-Host '- service removed'
    }
    Remove-Item -Recurse -Force "$env:ProgramFiles\ntfs-mcp" -ErrorAction SilentlyContinue
    if (-not $KeepData) { Remove-Item -Recurse -Force "$env:ProgramData\ntfs-mcp" -ErrorAction SilentlyContinue }
}

if ($ServiceOnly) {
    if (-not $isAdmin) { Write-Host 'run elevated'; exit 1 }
    Remove-ServicePart
    exit 0
}

$dir = $PSScriptRoot
$server = Join-Path $dir 'mcp_server.py'
$py = $null
foreach ($c in @('py', 'python', 'python3')) {
    if (Get-Command $c -ErrorAction SilentlyContinue) { $py = $c; break }
}
# the registered command knows the exact python
$cfg = Join-Path $env:USERPROFILE '.claude.json'
if (Test-Path $cfg) {
    try { $j = Get-Content $cfg -Raw | ConvertFrom-Json; if ($j.mcpServers.ntfs.command) { $py = $j.mcpServers.ntfs.command } } catch { }
}
if ($py -and (Test-Path $server)) {
    & $py -I -B $server --uninstall
} else {
    Write-Host 'Python not found: removing the autostart entry only. Remove "ntfs" from Claude settings by hand.'
    Remove-ItemProperty 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run' -Name 'NtfsMcpUserIndex' -ErrorAction SilentlyContinue
}

if ((Get-Service $Name -ErrorAction SilentlyContinue) -or (Test-Path "$env:ProgramFiles\ntfs-mcp")) {
    if ($isAdmin) { Remove-ServicePart }
    else {
        Write-Host 'Removing the system service (Windows will ask for admin permission)...'
        $a = '-NoProfile -ExecutionPolicy Bypass -File "' + (Join-Path $dir 'uninstall.ps1') + '" -ServiceOnly'
        if ($KeepData) { $a += ' -KeepData' }
        try { Start-Process powershell.exe -Verb RunAs -ArgumentList $a -Wait } catch { Write-Host 'Admin permission was not given; the service stays installed.' }
    }
}

$managed = Join-Path $env:LOCALAPPDATA 'Programs\ntfs-mcp'
if (-not $KeepFiles -and $dir -and ((Resolve-Path $dir).Path -eq $managed)) {
    Set-Location $env:TEMP
    Remove-Item -Recurse -Force $managed -ErrorAction SilentlyContinue
    Write-Host "- removed $managed"
}
Write-Host 'ntfs-mcp removed. Restart Claude Code to drop the tools.'
