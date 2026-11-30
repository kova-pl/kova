<#
.SYNOPSIS
Installs the Windows x64 Keel release.
.DESCRIPTION
Use -Version with vX.Y.Z, vX.Y.Z-preview.N, or rolling. The default is v0.2.0.
KEEL_VERSION, KEEL_REPO, KEEL_PREFIX and KEEL_ASSET_DIR set defaults.
Set KEEL_REPO to the public distribution repository (owner/repo).
For local rolling installs, supply preview/index.json and a directory per release tag.
For an exact tag, the asset directory may also contain the release files directly.
#>
[CmdletBinding()]
param(
    [ValidateNotNullOrEmpty()]
    [string]$Version = $(if ($env:KEEL_VERSION) { $env:KEEL_VERSION } else { 'v0.2.0' }),

    [ValidateNotNullOrEmpty()]
    [string]$Prefix = $(if ($env:KEEL_PREFIX) { $env:KEEL_PREFIX } else { Join-Path $HOME '.local' }),

    [ValidateNotNullOrEmpty()]
    [string]$AssetDir = $env:KEEL_ASSET_DIR
)

$ErrorActionPreference = 'Stop'
$repo = if ($env:KEEL_REPO) { $env:KEEL_REPO } else { 'jihuayu/keel' }
$component = '(0|[1-9][0-9]*)'
$tagPattern = "v$component\.$component\.$component"
$previewPattern = "\A$tagPattern-preview\.[1-9][0-9]*\z"
$rolling = $Version -ceq 'rolling'
if (-not $rolling) {
    $Version = 'v' + ($Version -creplace '^v', '')
    if ($Version -cnotmatch "\A$tagPattern(-preview\.[1-9][0-9]*)?\z") {
        throw "Invalid version '$Version'."
    }
}
if (-not $AssetDir) {
    if ($repo -cnotmatch '\A[A-Za-z0-9-]+/[A-Za-z0-9_.-]+\z' -or $repo -match '/\.{1,2}$') {
        throw "Invalid repository '$repo' (expected owner/repo)."
    }
    if ($env:OS -ne 'Windows_NT' -or
        [System.Runtime.InteropServices.RuntimeInformation]::OSArchitecture -ne 'X64') {
        throw 'Remote installations require Windows x64.'
    }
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

$platform = 'windows-x86_64'
$work = Join-Path ([System.IO.Path]::GetTempPath()) ("keel-install-" + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $work | Out-Null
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

    $name = "keel-$Version-$platform"
    $archiveName = "$name.zip"
    $base = "https://github.com/$repo/releases/download/$Version"
    if ($AssetDir) {
        $releaseDir = Join-Path $AssetDir $Version
        if ($rolling -or (Test-Path -LiteralPath $releaseDir -PathType Container)) {
            $AssetDir = $releaseDir
        }
    }

    $channel = if ($Version -cmatch $previewPattern) { 'preview' } else { 'stable' }
    $manifestDigest = $null
    # Local assets and current remote releases must provide a manifest. Only the
    # source repository's pre-manifest stable tags may use checksum-only installs.
    $manifestRequired = $true
    if (-not $AssetDir -and -not $rolling -and $repo -ieq 'jihuayu/keel' -and
        @('v0.1.0', 'v0.2.0') -ccontains $Version) {
        $manifestRequired = $false
    }
    if ($manifestRequired) {
        Receive-Asset 'manifest.json'
        $manifest = Read-ReleaseJson (Join-Path $work 'manifest.json')
        if ($manifest.version -isnot [string] -or $manifest.version -cne $Version -or
            $manifest.channel -isnot [string] -or $manifest.channel -cne $channel -or
            $manifest.source_commit -isnot [string] -or $manifest.source_commit -cnotmatch '\A[0-9a-f]{40}\z' -or
            $manifest.published_at -isnot [string] -or
            $manifest.published_at -cnotmatch '\A[0-9]{4}(-[0-9]{2}){2}T[0-9]{2}(:[0-9]{2}){2}Z\z' -or
            $manifest.artifacts -isnot [pscustomobject]) {
            throw "Invalid manifest.json for $channel release $Version."
        }
        $artifact = $manifest.artifacts.$platform
        if ($artifact.filename -isnot [string] -or $artifact.filename -cne $archiveName -or
            $artifact.sha256 -isnot [string] -or $artifact.sha256 -cnotmatch '\A[0-9a-f]{64}\z') {
            throw "Invalid manifest artifact entry for $platform."
        }
        $manifestDigest = $artifact.sha256
    }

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
    if ($manifestDigest -and $expected -cne $manifestDigest) {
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
    foreach ($required in @('bin/keelc.exe', 'lib/libkeel_rt.a')) {
        if (-not (Test-Path -LiteralPath (Join-Path $package $required) -PathType Leaf)) {
            throw "Archive is missing $required."
        }
    }
    if (-not (Test-Path -LiteralPath (Join-Path $package 'std') -PathType Container)) {
        throw 'Archive is missing std/.'
    }

    foreach ($directory in @('bin', 'lib', 'include')) {
        $source = Join-Path $package $directory
        if (-not (Test-Path -LiteralPath $source -PathType Container)) { continue }
        $destination = Join-Path $Prefix $directory
        New-Item -ItemType Directory -Path $destination -Force | Out-Null
        foreach ($entry in Get-ChildItem -LiteralPath $source -Force) {
            Copy-Item -LiteralPath $entry.FullName -Destination $destination -Recurse -Force
        }
    }
    foreach ($directory in @('std', 'x')) {
        $source = Join-Path $package $directory
        if (-not (Test-Path -LiteralPath $source -PathType Container)) { continue }
        $destination = Join-Path $Prefix $directory
        if (Test-Path -LiteralPath $destination) {
            Remove-Item -LiteralPath $destination -Recurse -Force
        }
        Copy-Item -LiteralPath $source -Destination $destination -Recurse
    }

    $bin = (Resolve-Path -LiteralPath (Join-Path $Prefix 'bin')).ProviderPath
    Write-Host "Installed keelc $($Version.TrimStart('v')) into $(Join-Path $bin 'keelc.exe')"
    if (($env:PATH -split [System.IO.Path]::PathSeparator) -notcontains $bin) {
        $escapedBin = $bin.Replace("'", "''")
        Write-Host "Add the compiler to PATH in this session with `$env:PATH = '$escapedBin' + [IO.Path]::PathSeparator + `$env:PATH"
    }
}
finally {
    Remove-Item -LiteralPath $work -Recurse -Force
}
