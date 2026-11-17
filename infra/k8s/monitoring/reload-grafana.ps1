param([string]$PasswordFile = 'output/monitoring_secrets/grafana_password')
$ErrorActionPreference = 'Stop'
$secret = (Get-Content -LiteralPath $PasswordFile -Raw).Trim() | ConvertTo-SecureString -AsPlainText -Force
$credential = [pscredential]::new('admin', $secret)
foreach ($area in @('alerting', 'dashboards')) {
    Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:3000/api/admin/provisioning/$area/reload" `
        -Authentication Basic -Credential $credential -AllowUnencryptedAuthentication | Out-Null
    Write-Output "Grafana $area configuration reloaded"
}
