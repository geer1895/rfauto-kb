# Example PowerShell post-run hook for rfauto workflows: increment design-kb after a run finishes.
param(
    [Parameter(Mandatory = $true)]
    [string]$HomeDir,
    [string]$Root = "",
    [switch]$Embed,
    [string]$DkbExe = "dkb"
)

$ErrorActionPreference = "Stop"
$argsList = @("--home", $HomeDir, "watch", "--once", "--json")
if ($Root) {
    $argsList += @("--root", $Root)
}
if ($Embed) {
    $argsList += "--embed"
}

& $DkbExe @argsList
if ($LASTEXITCODE -ne 0) {
    exit $LASTEXITCODE
}
