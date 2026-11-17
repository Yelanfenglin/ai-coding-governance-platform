param(
    [Parameter(Mandatory)][string]$Kubeconfig,
    [string]$StateDirectory = 'output/k8s-kafka'
)
$ErrorActionPreference = 'Stop'

# 账号权限由已有 0012..0014 迁移授予；不把管理连接交给消息 Worker。
$ns = 'embedded-control-lab'
$existing = & kubectl --kubeconfig $Kubeconfig -n $ns get secret kafka-workers --ignore-not-found -o name
if ($LASTEXITCODE -ne 0) { throw 'Cannot read lab Secret state.' }
if ($existing) {
    Write-Output 'kafka-workers already exists; keeping its credentials.'
    return
}

$relayPassword = [Convert]::ToHexString([Security.Cryptography.RandomNumberGenerator]::GetBytes(24)).ToLowerInvariant()
$statsPassword = [Convert]::ToHexString([Security.Cryptography.RandomNumberGenerator]::GetBytes(24)).ToLowerInvariant()
New-Item -ItemType Directory -Force $StateDirectory | Out-Null
$secretFile = Join-Path $StateDirectory 'kafka-workers.env'
@(
    "CONTROL_KAFKA_RELAY_DATABASE_URL=postgresql+psycopg://control_relay:${relayPassword}@postgres:5432/control_lab",
    "CONTROL_KAFKA_STATS_DATABASE_URL=postgresql+psycopg://kafka_stats:${statsPassword}@postgres:5432/control_lab"
) | Set-Content -LiteralPath $secretFile -Encoding utf8NoBOM

$sql = @"
alter role control_relay password '$relayPassword';
alter role kafka_stats password '$statsPassword';
"@
$sql | & kubectl --kubeconfig $Kubeconfig -n $ns exec -i postgres-0 -- psql -U control_owner -d control_lab -q -v ON_ERROR_STOP=1
if ($LASTEXITCODE -ne 0) { throw 'Cannot initialize lab worker passwords.' }

& kubectl --kubeconfig $Kubeconfig -n $ns create secret generic kafka-workers "--from-env-file=$secretFile"
if ($LASTEXITCODE -ne 0) { throw 'Cannot create kafka-workers Secret.' }
