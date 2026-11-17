param(
    [Parameter(Mandatory)][string]$Kubeconfig,
    [string]$StateDirectory = 'output/k8s-kafka',
    [string]$Proxy
)
$ErrorActionPreference = 'Stop'
New-Item -ItemType Directory -Force $StateDirectory | Out-Null
$upstream = Join-Path $StateDirectory 'keda-2.21.0-core.yaml'
if (-not (Test-Path -LiteralPath $upstream)) {
    $download = @{
        Uri = 'https://github.com/kedacore/keda/releases/download/v2.21.0/keda-2.21.0-core.yaml'
        OutFile = $upstream
    }
    if ($Proxy) { $download.Proxy = $Proxy }
    Invoke-WebRequest @download
}

# 保留官方原文件；实验覆盖不复制一份上游控制器到公共仓库。
$rendered = (Get-Content -LiteralPath $upstream -Raw).Replace("`r`n", "`n")
$overrides = @(
    @('imagePullPolicy: Always', 'imagePullPolicy: IfNotPresent'),
    @("- name: WATCH_NAMESPACE`n          value: `"`"", "- name: WATCH_NAMESPACE`n          value: `"embedded-control-lab`""),
    @('memory: 1000Mi', 'memory: 256Mi')
)
foreach ($pair in $overrides) {
    if ([regex]::Matches($rendered, [regex]::Escape($pair[0])).Count -ne 2) {
        throw "Unexpected KEDA 2.21.0 manifest: $($pair[0])"
    }
    $rendered = $rendered.Replace($pair[0], $pair[1])
}
$labManifest = Join-Path $StateDirectory 'keda-lab.yaml'
$rendered | Set-Content -LiteralPath $labManifest -Encoding utf8NoBOM
& kubectl --kubeconfig $Kubeconfig apply --server-side -f $labManifest
if ($LASTEXITCODE -ne 0) { throw 'Cannot install KEDA into the lab cluster.' }
