<#
.SYNOPSIS
  Read one Vault field on Windows with the otto-pete-ai AppRole (PET-1228). Needs no Vault CLI.

.DESCRIPTION
  Logs in with .secrets\otto.role_id and .secrets\otto.secret_id, reads one kv-v2 field, and either
  sets an environment variable for this process or prints the field's length. It never prints a value.
  curl.exe (in Windows 10 and later) does the HTTPS calls, because Windows PowerShell cannot take a
  private CA file. The login body travels on stdin, so no secret reaches an argument list.

  .\vault-read.ps1 -Path kv/services/llm-gateway-coder -Field token -EnvVar LLM_GATEWAY_TOKEN
  .\vault-read.ps1 -Proof        # logs in, checks the policy and the denials, prints lengths only

  Exit 0 only when every check passed. Each run prints what it examined.
#>
[CmdletBinding()]
param(
  [string]$Path,
  [string]$Field,
  [string]$EnvVar,
  [switch]$Proof,
  [string]$SecretsDir = $(if ($env:PETEDIO_SECRETS) { $env:PETEDIO_SECRETS } else { Join-Path $HOME 'petedio\.secrets' }),
  [string]$VaultAddr  = $(if ($env:VAULT_ADDR) { $env:VAULT_ADDR } else { 'https://192.168.50.223:8200' }),
  [string]$CaCert     = $(if ($env:VAULT_CACERT) { $env:VAULT_CACERT } else { Join-Path $HOME 'petedio\iac\environments\homelab\vault-ca.crt' })
)
$ErrorActionPreference = 'Stop'
function Fail($m) { [Console]::Error.WriteLine("ABORT: $m"); exit 1 }

foreach ($f in @($CaCert, (Join-Path $SecretsDir 'otto.role_id'), (Join-Path $SecretsDir 'otto.secret_id'))) {
  if (-not (Test-Path -LiteralPath $f)) { Fail "missing $f. Run scripts/seed-otto-approle.sh from the Mac, or set PETEDIO_SECRETS and VAULT_CACERT." }
}
if (-not (Get-Command curl.exe -ErrorAction SilentlyContinue)) { Fail 'curl.exe not found' }

# Run curl.exe with a stdin body; return the parsed JSON and the HTTP status.
function Call([string]$Method, [string]$Url, [string]$Token, [string]$Body) {
  $args = @('-sS', '--cacert', $CaCert, '-X', $Method, '-w', "`n%{http_code}")
  if ($Token) { $args += @('-H', "X-Vault-Token: $Token") }
  if ($Body)  { $args += @('--data-binary', '@-') }
  $args += $Url
  $out = if ($Body) { $Body | & curl.exe @args } else { & curl.exe @args }
  $text = ($out -join "`n")
  $i = $text.LastIndexOf("`n")
  $code = [int]$text.Substring($i + 1).Trim()
  $json = $null
  if ($i -gt 0) { try { $json = $text.Substring(0, $i) | ConvertFrom-Json } catch { $json = $null } }
  return @{ code = $code; json = $json }
}

$rid = (Get-Content -LiteralPath (Join-Path $SecretsDir 'otto.role_id') -Raw).Trim()
$sid = (Get-Content -LiteralPath (Join-Path $SecretsDir 'otto.secret_id') -Raw).Trim()
$login = Call 'POST' "$VaultAddr/v1/auth/approle/login" '' (@{ role_id = $rid; secret_id = $sid } | ConvertTo-Json -Compress)
$rid = $null; $sid = $null
if ($login.code -ne 200 -or -not $login.json.auth.client_token) { Fail "AppRole login refused (HTTP $($login.code))" }
$token = $login.json.auth.client_token
$pols = ($login.json.auth.policies | Sort-Object) -join ','
Write-Output "login=ok policies=$pols"

function Read-Field([string]$kvPath, [string]$name) {
  $mount, $rest = $kvPath -split '/', 2
  $r = Call 'GET' "$VaultAddr/v1/$mount/data/$rest" $token ''
  if ($r.code -ne 200) { return @{ code = $r.code; value = $null } }
  return @{ code = 200; value = $r.json.data.data.$name }
}

$failed = $false
try {
  if ($Proof) {
    $coder  = Read-Field 'kv/services/llm-gateway-coder' 'token'
    $shared = Read-Field 'kv/callers/internal/llm-gateway-shared' 'token'
    $deny   = Read-Field 'kv/services/llm-gateway' 'ask_token'
    $admin  = Call 'GET' "$VaultAddr/v1/kv/data/admin/probe" $token ''
    $put    = Call 'POST' "$VaultAddr/v1/kv/data/services/llm-gateway-coder" $token '{"data":{"token":"x"}}'
    Write-Output ("coder:  HTTP {0}, token {1} characters" -f $coder.code, ([string]$coder.value).Length)
    Write-Output ("shared: HTTP {0}, token {1} characters" -f $shared.code, ([string]$shared.value).Length)
    Write-Output ("kv/services/llm-gateway: HTTP {0} (want 403)" -f $deny.code)
    Write-Output ("kv/admin/probe: HTTP {0} (want 403)" -f $admin.code)
    Write-Output ("write to coder path: HTTP {0} (want 403)" -f $put.code)
    if ($pols -ne 'default,otto-pete-ai') { $failed = $true; Write-Output "FAIL: policies are $pols, want default,otto-pete-ai" }
    if ($coder.code -ne 200 -or -not $coder.value)   { $failed = $true; Write-Output 'FAIL: the coder bearer did not read' }
    if ($shared.code -ne 200 -or -not $shared.value) { $failed = $true; Write-Output 'FAIL: the shared bearer did not read' }
    foreach ($d in @($deny, $admin, $put)) { if ($d.code -ne 403) { $failed = $true; Write-Output 'FAIL: a path outside the scope did not return 403' } }
    Write-Output 'examined: 5 paths (2 reads, 3 denials)'
  } else {
    if (-not $Path -or -not $Field) { Fail 'give -Path and -Field, or -Proof' }
    $r = Read-Field $Path $Field
    if ($r.code -ne 200 -or -not $r.value) { Fail "read of $Path field $Field returned HTTP $($r.code) or no value" }
    if ($EnvVar) {
      [Environment]::SetEnvironmentVariable($EnvVar, [string]$r.value, 'Process')
      Write-Output "$Path/${Field}: $(([string]$r.value).Length) characters, set in `$env:$EnvVar for this process only"
    } else {
      Write-Output "$Path/${Field}: $(([string]$r.value).Length) characters (pass -EnvVar to use it)"
    }
  }
} finally {
  $rv = Call 'POST' "$VaultAddr/v1/auth/token/revoke-self" $token ''
  if ($rv.code -ne 204) { Write-Output "WARN: token revoke-self returned HTTP $($rv.code)"; $failed = $true }
}
if ($failed) { exit 1 }
