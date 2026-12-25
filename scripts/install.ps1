<#
.SYNOPSIS
Installs the Windows x64 Kova SDK release.
.DESCRIPTION
Use -Version with vX.Y.Z, vX.Y.Z-preview.N, vX.Y.Z-nightly.YYYYMMDD[HHMM],
nightly, nightly-YYYYMMDD[HHMM], or rolling. The default is v0.4.3.
Nightly dates use UTC and years 1900 through 2099. All nightly tags select an exact
release by tag. The manifest supplies the semantic version used in the archive name.
KOVA_VERSION, KOVA_REPO, KOVA_PREFIX and KOVA_ASSET_DIR set defaults.
Set KOVA_REPO to the public distribution repository (owner/repo).
For local rolling installs, supply preview/index.json and a directory per release tag.
For an exact tag, the asset directory may also contain the release files directly.
#>
[CmdletBinding()]
param(
    [ValidateNotNullOrEmpty()]
    [string]$Version,

    [ValidateNotNullOrEmpty()]
    [string]$Prefix,

    [ValidateNotNullOrEmpty()]
    [string]$AssetDir
)

$ErrorActionPreference = 'Stop'

function Get-InstallDefault([string]$Name, [string]$Default) {
    $value = [Environment]::GetEnvironmentVariable("KOVA_$Name")
    if ($value) { return $value }
    return $Default
}

if (-not $Version) { $Version = Get-InstallDefault 'VERSION' 'v0.4.3' }
if (-not $Prefix) { $Prefix = Get-InstallDefault 'PREFIX' (Join-Path $HOME '.local') }
if (-not $AssetDir) {
    $defaultAssetDir = Get-InstallDefault 'ASSET_DIR'
    if ($defaultAssetDir) { $AssetDir = $defaultAssetDir }
}
$repo = Get-InstallDefault 'REPO' 'kova-pl/kova'
$component = '(0|[1-9][0-9]*)'
$tagPattern = "v$component\.$component\.$component"
$previewPattern = "\A$tagPattern-preview\.[1-9][0-9]*\z"
$nightlyDate = '(19|20)[0-9]{2}(0[1-9]|1[0-2])(0[1-9]|[12][0-9]|3[01])'
$nightlyTime = '([01][0-9]|2[0-3])[0-5][0-9]'
$nightlyStamp = "(($nightlyDate$nightlyTime)|$nightlyDate)"
$nightlyPattern = "\A$tagPattern-nightly\.$nightlyStamp\z"
$nightlyAlias = $Version -ceq 'nightly' -or $Version -cmatch '\Anightly-'
$rolling = $Version -ceq 'rolling'

function Assert-NightlyStamp([string]$Stamp) {
    $stampFormat = if ($Stamp.Length -eq 12) { 'yyyyMMddHHmm' } else { 'yyyyMMdd' }
    $parsed = [datetime]::MinValue
    if (-not [datetime]::TryParseExact($Stamp, $stampFormat,
            [Globalization.CultureInfo]::InvariantCulture,
            [Globalization.DateTimeStyles]::AssumeUniversal, [ref]$parsed)) {
        throw "Invalid version: nightly date stamp '$Stamp' is not a valid UTC calendar date and time."
    }
}

if ($nightlyAlias) {
    if ($Version -cne 'nightly') {
        if ($Version -cnotmatch "\Anightly-$nightlyStamp\z") {
            throw "Invalid version '$Version'."
        }
        Assert-NightlyStamp ($Version.Substring('nightly-'.Length))
    }
}
elseif (-not $rolling) {
    $Version = 'v' + ($Version -creplace '^v', '')
    if ($Version -cnotmatch "\A$tagPattern(-preview\.[1-9][0-9]*|-nightly\.$nightlyStamp)?\z") {
        throw "Invalid version '$Version'."
    }
    if ($Version -cmatch $nightlyPattern) {
        Assert-NightlyStamp (($Version -split '-nightly\.', 2)[1])
    }
}
if (-not $AssetDir) {
    if ($repo -cnotmatch '\A[A-Za-z0-9-]+/[A-Za-z0-9_.-]+\z' -or $repo -match '/\.{1,2}$') {
        throw "Invalid repository '$repo' (expected owner/repo)."
    }
}
$isWindowsHost = [Environment]::OSVersion.Platform -eq [PlatformID]::Win32NT
if (($isWindowsHost -and [System.Runtime.InteropServices.RuntimeInformation]::OSArchitecture -ne 'X64') -or
    (-not $isWindowsHost -and -not $AssetDir)) {
    throw 'This installer requires Windows x64. Local Windows archives can also be staged from other platforms.'
}

function Read-ReleaseJson([string]$Path) {
    $options = @{ InputObject = Get-Content -LiteralPath $Path -Raw -Encoding UTF8 }
    if (-not $options.InputObject -or -not $options.InputObject.TrimStart().StartsWith('{')) {
        throw "Expected a JSON object in '$Path'."
    }
    $hasDateKind = (Get-Command ConvertFrom-Json).Parameters.ContainsKey('DateKind')
    if ($hasDateKind) {
        $options.DateKind = 'String'
    }
    $data = ConvertFrom-Json @options
    if (-not $hasDateKind -and $data.published_at -is [datetime]) {
        $jsonDocument = 'System.Text.Json.JsonDocument' -as [type]
        if ($null -eq $jsonDocument) {
            throw "The installed PowerShell cannot preserve release timestamps as strings in '$Path'."
        }
        $document = $jsonDocument::Parse($options.InputObject)
        try {
            $data.published_at = $document.RootElement.GetProperty('published_at').GetString()
        }
        finally {
            $document.Dispose()
        }
    }
    if (($data.schema_version -isnot [int] -and $data.schema_version -isnot [long]) -or
        $data.schema_version -ne 1) {
        throw "Unsupported release metadata schema in '$Path'."
    }
    return $data
}

function Receive-Asset([string]$Name) {
    $destination = Join-Path $work $Name
    if ($AssetDir) {
        Copy-Item -LiteralPath (Join-Path $AssetDir $Name) -Destination $destination
    } else {
        Invoke-WebRequest -Uri "$base/$Name" -UseBasicParsing -OutFile $destination
    }
}

function Test-RealDirectory($Entry) {
    return $Entry.PSIsContainer -and -not ($Entry.Attributes -band [IO.FileAttributes]::ReparsePoint)
}

function Assert-SharedEntry($Staged, [string]$Destination, $Existing) {
    if ($Existing) {
        if ((Test-RealDirectory $Staged) -and -not (Test-RealDirectory $Existing)) {
            throw "Expected a directory at '$Destination'."
        }
        if (-not (Test-RealDirectory $Staged) -and (Test-RealDirectory $Existing)) {
            throw "Expected a file at '$Destination' (found a directory)."
        }
    }
}

function Assert-SharedTree($Staged, [string]$Destination) {
    $existing = Get-Item -LiteralPath $Destination -Force -ErrorAction SilentlyContinue
    Assert-SharedEntry $Staged $Destination $existing
    if ((Test-RealDirectory $Staged) -and $existing) {
        foreach ($entry in Get-ChildItem -LiteralPath $Staged.FullName -Force) {
            Assert-SharedTree $entry (Join-Path $Destination $entry.Name)
        }
    }
}

function Move-InstallEntry([string]$Staged, [string]$Destination, [string]$Backup) {
    $attempted.Push(@{ Staged = $Staged; Destination = $Destination; Backup = $Backup })
    if (Get-Item -LiteralPath $Destination -Force -ErrorAction SilentlyContinue) {
        $backupParent = Split-Path -LiteralPath $Backup
        [IO.Directory]::CreateDirectory($backupParent) | Out-Null
        Move-Item -LiteralPath $Destination -Destination $backupParent
    }
    Move-Item -LiteralPath $Staged -Destination (Split-Path -LiteralPath $Destination)
}

function Install-SharedTree($Staged, [string]$Destination, [string]$Backup) {
    $existing = Get-Item -LiteralPath $Destination -Force -ErrorAction SilentlyContinue
    Assert-SharedEntry $Staged $Destination $existing
    if (Test-RealDirectory $Staged) {
        if (-not $existing) {
            New-Item -ItemType Directory -Path $Destination | Out-Null
            $attempted.Push(@{ Destination = $Destination })
        }
        foreach ($entry in Get-ChildItem -LiteralPath $Staged.FullName -Force) {
            Install-SharedTree $entry (Join-Path $Destination $entry.Name) (Join-Path $Backup $entry.Name)
        }
    } else {
        Move-InstallEntry $Staged.FullName $Destination $Backup
    }
}

$platform = 'windows-x86_64'
$work = Join-Path ([System.IO.Path]::GetTempPath()) ("kova-install-" + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $work | Out-Null
$committed = $false
try {
    if ($rolling) {
        if ($AssetDir) {
            $indexPath = Join-Path $AssetDir 'preview/index.json'
        } else {
            $indexPath = Join-Path $work 'index.json'
            Invoke-WebRequest -Uri "https://api.github.com/repos/$repo/contents/preview/index.json" `
                -Headers @{ Accept = 'application/vnd.github.raw+json' } -UseBasicParsing -OutFile $indexPath
        }
        $index = Read-ReleaseJson $indexPath
        if ($index.versions -isnot [array] -or $index.versions.Count -eq 0 -or
            $index.latest -isnot [string] -or $index.latest -cne $index.versions[0]) {
            throw 'The preview index must have its latest tag at the start of a nonempty versions array.'
        }
        $previousBuild = $null
        foreach ($tag in $index.versions) {
            if ($tag -isnot [string] -or $tag -cnotmatch $previewPattern) {
                throw "Invalid preview tag '$tag' in the index."
            }
            $build = [bigint]::Parse(($tag -split '\.')[-1])
            if ($null -ne $previousBuild -and $build -ge $previousBuild) {
                throw 'Preview build numbers must decrease in the index.'
            }
            $previousBuild = $build
        }
        $Version = $index.latest
    }

    $releaseTag = $Version
    $base = "https://github.com/$repo/releases/download/$releaseTag"
    if ($AssetDir) {
        $releaseDir = Join-Path $AssetDir $releaseTag
        if ($rolling -or (Test-Path -LiteralPath $releaseDir -PathType Container)) {
            $AssetDir = $releaseDir
        }
    }

    if ($Version -cmatch $previewPattern) {
        $channel = 'preview'
    }
    elseif ($nightlyAlias -or $Version -cmatch $nightlyPattern) {
        $channel = 'nightly'
    }
    else {
        $channel = 'stable'
    }
    Receive-Asset 'manifest.json'
    $manifest = Read-ReleaseJson (Join-Path $work 'manifest.json')
    if ($nightlyAlias) {
        if ($manifest.version -isnot [string] -or $manifest.version -cnotmatch $nightlyPattern) {
            throw "Invalid nightly version for $releaseTag in manifest.json."
        }
        $stamp = ($manifest.version -split '-nightly\.', 2)[1]
        Assert-NightlyStamp $stamp
        if ($releaseTag -cne 'nightly' -and $releaseTag -cne "nightly-$stamp") {
            throw "Expected nightly version matching $releaseTag in manifest.json."
        }
        $Version = $manifest.version
    }
    if ($manifest.version -isnot [string] -or $manifest.version -cne $Version -or
        $manifest.channel -isnot [string] -or $manifest.channel -cne $channel -or
        $manifest.source_commit -isnot [string] -or $manifest.source_commit -cnotmatch '\A[0-9a-f]{40}\z' -or
        $manifest.published_at -isnot [string] -or
        $manifest.published_at -cnotmatch '\A[0-9]{4}(-[0-9]{2}){2}T[0-9]{2}(:[0-9]{2}){2}Z\z' -or
        $manifest.artifacts -isnot [pscustomobject]) {
        throw "Invalid manifest.json for $channel release $Version."
    }
    $name = "kova-$Version-$platform"
    $archiveName = "$name.zip"
    $artifact = $manifest.artifacts.$platform
    if ($artifact.filename -isnot [string] -or $artifact.filename -cne $archiveName -or
        $artifact.sha256 -isnot [string] -or $artifact.sha256 -cnotmatch '\A[0-9a-f]{64}\z') {
        throw "Invalid manifest artifact entry for $platform."
    }
    $manifestDigest = $artifact.sha256

    Receive-Asset 'SHA256SUMS.txt'
    $records = [System.Collections.Generic.Dictionary[string, string]]::new([StringComparer]::Ordinal)
    foreach ($line in Get-Content -LiteralPath (Join-Path $work 'SHA256SUMS.txt')) {
        if ($line -cnotmatch '\A([0-9a-f]{64})  ([A-Za-z0-9._+-]+)\z' -or $records.ContainsKey($Matches[2])) {
            throw 'Invalid or duplicate record in SHA256SUMS.txt.'
        }
        $records.Add($Matches[2], $Matches[1])
    }
    $expected = $records[$archiveName]
    if (-not $expected) { throw "Missing checksum for $archiveName." }
    if ($expected -cne $manifestDigest) {
        throw "manifest.json and SHA256SUMS.txt disagree for $archiveName."
    }

    Write-Host "Reading $archiveName for $Version"
    Receive-Asset $archiveName
    $archive = Join-Path $work $archiveName
    $actual = (Get-FileHash -LiteralPath $archive -Algorithm SHA256).Hash.ToLowerInvariant()
    if ($actual -cne $expected) {
        throw "SHA-256 mismatch for $archiveName (expected $expected, got $actual)."
    }

    $unpacked = Join-Path $work 'unpacked'
    Expand-Archive -LiteralPath $archive -DestinationPath $unpacked
    $package = Join-Path $unpacked $name
    $runtimeObs = @(
        'runtime/obs/event_ring.kova',
        'runtime/obs/events.kova',
        'runtime/obs/incident_sink.kova',
        'runtime/obs/ledger.kova',
        'runtime/obs/log_anchor.kova',
        'runtime/obs/log_export.kova'
    )
    foreach ($required in @('bin/kova.exe', 'lib/libkova_rt.a') + $runtimeObs) {
        $entry = Get-Item -LiteralPath (Join-Path $package $required) -Force -ErrorAction SilentlyContinue
        if (-not $entry -or $entry.PSIsContainer -or $entry.Attributes -band [IO.FileAttributes]::ReparsePoint) {
            throw "Archive is missing $required."
        }
    }
    $binDir = Join-Path $package 'bin'
    foreach ($legacy in Get-ChildItem -LiteralPath $binDir -Force -ErrorAction SilentlyContinue) {
        if ($legacy.Name -match '^keel-obsd') {
            throw "Archive contains legacy compatibility binary $($legacy.Name)."
        }
    }
    if (-not (Test-Path -LiteralPath (Join-Path $package 'std') -PathType Container)) {
        throw 'Archive is missing std/.'
    }

    $Prefix = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($Prefix)
    [IO.Directory]::CreateDirectory($Prefix) | Out-Null
    $lock = Join-Path $Prefix '.kova-install.lock'
    New-Item -ItemType Directory -Path $lock | Out-Null
    $attempted = [System.Collections.Generic.Stack[hashtable]]::new()
    $transaction = $null
    try {
        $transaction = Join-Path $Prefix ('.kova-install.' + [guid]::NewGuid().ToString('N'))
        New-Item -ItemType Directory -Path $transaction | Out-Null
        $new = Join-Path $transaction 'new'
        $old = Join-Path $transaction 'old'
        [IO.Directory]::CreateDirectory($new) | Out-Null
        $directories = @('bin', 'lib', 'include', 'runtime', 'std', 'x', 'index')
        $sharedDirectories = @('bin', 'lib', 'include', 'runtime')
        foreach ($directory in $directories) {
            $source = Get-Item -LiteralPath (Join-Path $package $directory) -Force -ErrorAction SilentlyContinue
            if (-not $source.PSIsContainer) { continue }
            if ($source.Attributes -band [IO.FileAttributes]::ReparsePoint) {
                throw "Archive contains a link in place of $directory/."
            }
            $staged = Join-Path $new $directory
            Copy-Item -LiteralPath $source.FullName -Destination $staged -Recurse -Force
            if ($directory -in $sharedDirectories) {
                Assert-SharedTree (Get-Item -LiteralPath $staged -Force) (Join-Path $Prefix $directory)
            }
        }

        foreach ($directory in $directories) {
            $staged = Get-Item -LiteralPath (Join-Path $new $directory) -Force -ErrorAction SilentlyContinue
            if (-not $staged) { continue }
            $destination = Join-Path $Prefix $directory
            $backup = Join-Path $old $directory
            if ($directory -in $sharedDirectories) {
                Install-SharedTree $staged $destination $backup
            } else {
                Move-InstallEntry $staged.FullName $destination $backup
            }
        }
        $committed = $true
    }
    finally {
        $keepRecovery = $false
        if (-not $committed) {
            foreach ($entry in $attempted) {
                $destination = $entry.Destination
                if (-not $entry.Staged) {
                    # A nonempty directory may contain another tool's files.
                    try { [IO.Directory]::Delete($destination) }
                    catch [IO.IOException] { }
                    catch [UnauthorizedAccessException] { }
                    continue
                }
                try {
                    # A missing staged entry means its rename to the prefix succeeded.
                    if (-not (Get-Item -LiteralPath $entry.Staged -Force -ErrorAction SilentlyContinue)) {
                        Move-Item -LiteralPath $destination -Destination (Split-Path -LiteralPath $entry.Staged)
                    }
                    if (Get-Item -LiteralPath $entry.Backup -Force -ErrorAction SilentlyContinue) {
                        if (Get-Item -LiteralPath $destination -Force -ErrorAction SilentlyContinue) {
                            throw "Restore path '$destination' is occupied."
                        }
                        Move-Item -LiteralPath $entry.Backup -Destination (Split-Path -LiteralPath $destination)
                    }
                }
                catch {
                    $keepRecovery = $true
                    Write-Warning "Could not restore '$destination': $_"
                }
            }
        }
        if ($keepRecovery) {
            Write-Warning "Installation rollback incomplete. Recovery files are in '$transaction'."
        } else {
            try { [IO.Directory]::Delete($lock) }
            catch { Write-Warning "Could not release installation lock '$lock'. $_" }
            if ($transaction -and (Test-Path -LiteralPath $transaction)) {
                try { Remove-Item -LiteralPath $transaction -Recurse -Force }
                catch { Write-Warning "Could not remove installation staging or backups at '$transaction'. $_" }
            }
        }
    }

    $bin = (Resolve-Path -LiteralPath (Join-Path $Prefix 'bin')).ProviderPath
    Write-Host "Installed kova $($Version.TrimStart('v')) into $(Join-Path $bin 'kova.exe')"
    if (($env:PATH -split [System.IO.Path]::PathSeparator) -notcontains $bin) {
        $escapedBin = $bin.Replace("'", "''")
        Write-Host "Add the compiler to PATH in this session with `$env:PATH = '$escapedBin' + [IO.Path]::PathSeparator + `$env:PATH"
    }
}
finally {
    try { Remove-Item -LiteralPath $work -Recurse -Force }
    catch { Write-Warning "Could not remove downloaded assets at '$work'. $_" }
}
