#Requires -RunAsAdministrator
# Removes the NtfsMcpIndex service and its code. -KeepData keeps C:\ProgramData\ntfs-mcp (config, snapshots, log).
param([switch]$KeepData)
$Name = 'NtfsMcpIndex'
if (Get-Service $Name -ErrorAction SilentlyContinue) {
    Stop-Service $Name -Force -ErrorAction SilentlyContinue
    & sc.exe delete $Name | Out-Null
}
Remove-Item -Recurse -Force "$env:ProgramFiles\ntfs-mcp" -ErrorAction SilentlyContinue
if (-not $KeepData) { Remove-Item -Recurse -Force "$env:ProgramData\ntfs-mcp" -ErrorAction SilentlyContinue }
Write-Host 'removed'
