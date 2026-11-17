param([Parameter(Mandatory = $true)][string]$Kubeconfig)
$ErrorActionPreference = 'Stop'
$namespace = 'embedded-control-lab'
$base = Join-Path $PSScriptRoot '../../monitoring/compose.yaml'
$bridge = Join-Path $PSScriptRoot 'compose.bridge.yaml'

docker compose -f $base -f $bridge up -d --no-deps prometheus
if ($LASTEXITCODE -ne 0) { throw 'Cannot start the existing Prometheus service' }

$resources = @()
foreach ($upstream in @(
    @{ Service = 'prometheus'; Name = 'monitor-prometheus'; Port = 9090 },
    @{ Service = 'loki'; Name = 'monitor-loki'; Port = 3100 }
)) {
    $container = docker compose -f $base ps -q $upstream.Service
    if ($LASTEXITCODE -ne 0 -or -not $container) { throw "Missing monitoring service: $($upstream.Service)" }
    $networks = docker inspect --format '{{json .NetworkSettings.Networks}}' $container | ConvertFrom-Json
    if (-not $networks.kind) {
        docker network connect kind $container
        if ($LASTEXITCODE -ne 0) { throw 'Cannot attach monitoring service to the kind network' }
        $networks = docker inspect --format '{{json .NetworkSettings.Networks}}' $container | ConvertFrom-Json
    }
    $address = $networks.kind.IPAddress
    if (-not $address) { throw 'Missing Docker network address' }
    $resources += @{
        apiVersion = 'v1'; kind = 'Service'
        metadata = @{ name = $upstream.Name; namespace = $namespace }
        spec = @{ ports = @(@{ name = 'http'; port = $upstream.Port; protocol = 'TCP' }) }
    }
    $resources += @{
        apiVersion = 'discovery.k8s.io/v1'; kind = 'EndpointSlice'
        metadata = @{
            name = $upstream.Name; namespace = $namespace
            labels = @{ 'kubernetes.io/service-name' = $upstream.Name; 'endpointslice.kubernetes.io/managed-by' = 'local-kind-bridge' }
        }
        addressType = 'IPv4'
        ports = @(@{ name = 'http'; protocol = 'TCP'; port = $upstream.Port })
        endpoints = @(@{ addresses = @($address); conditions = @{ ready = $true } })
    }
}
@{ apiVersion = 'v1'; kind = 'List'; items = $resources } | ConvertTo-Json -Depth 12 |
    kubectl --kubeconfig $Kubeconfig apply -f -
if ($LASTEXITCODE -ne 0) { throw 'Cannot configure the cluster-to-monitoring bridge' }
