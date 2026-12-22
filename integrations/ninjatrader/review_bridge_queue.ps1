[CmdletBinding()]
param([switch]$PreserveOriginal)

$ErrorActionPreference = 'Stop'
$bridgeDirectory = Join-Path ([Environment]::GetFolderPath('MyDocuments')) 'JournalMe'
$queue = Join-Path $bridgeDirectory 'bridge-queue-v2.txt'
$review = Join-Path $bridgeDirectory 'bridge-reconciliation'
$original = Join-Path $review 'bridge-queue-v2.original.txt'
$pending = 0
if (Test-Path -LiteralPath $queue -PathType Leaf) {
    # A captured copy is evidence only. This script never rewrites the live queue.
    $snapshot = [IO.File]::ReadAllBytes($queue)
    $pending = ([Text.Encoding]::UTF8.GetString($snapshot) -split '\r?\n' |
        Where-Object { -not [string]::IsNullOrWhiteSpace($_) } | Measure-Object).Count
    if ($PreserveOriginal -and !(Test-Path -LiteralPath $original)) {
        New-Item -ItemType Directory -Path $review -Force | Out-Null
        $staging = Join-Path $review ("queue-" + [Guid]::NewGuid().ToString('N') + ".tmp")
        $stream = [IO.File]::Open($staging, [IO.FileMode]::CreateNew, [IO.FileAccess]::Write)
        try {
            $stream.Write($snapshot, 0, $snapshot.Length)
            $stream.Flush($true)
        } finally { $stream.Dispose() }
        [IO.File]::Move($staging, $original)
    }
}
$records = if (Test-Path -LiteralPath $review -PathType Container) {
    Get-ChildItem -LiteralPath $review -File -Filter '*.record'
}
$allowed = @('foreign_installation', 'invalid_queue_record', 'source_identity_unverified',
    'execution_conflict', 'source_mismatch', 'invalid_payload')
$reasons = foreach ($record in $records) {
    $reason = Get-Content -LiteralPath $record.FullName -TotalCount 1
    if ($allowed -contains $reason) { $reason } else { 'unknown' }
}
[pscustomobject]@{
    PendingDeliveryRecords = $pending
    ReconciliationRecords = @($records | Where-Object { $_ }).Count
    OriginalCopyPresent = Test-Path -LiteralPath $original -PathType Leaf
    Reasons = @($reasons | Group-Object | ForEach-Object { "$($_.Name) ($($_.Count))" })
}
