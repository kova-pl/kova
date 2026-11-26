[CmdletBinding()]
param(
    [Parameter(Position = 0)]
    [string]$BuildDir,

    [Parameter(Position = 1)]
    [string]$Version = '0.1.0'
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
if (-not $BuildDir) {
    $BuildDir = Join-Path $root 'build/windows-x64-release'
}
$build = (Resolve-Path -LiteralPath $BuildDir).ProviderPath
$Version = $Version -creplace '^v', ''
if ($Version -cnotmatch '\A[0-9]+\.[0-9]+\.[0-9]+([-+][A-Za-z0-9.+-]+)?\z') {
    throw 'Usage: package_release.ps1 [build_dir] [version]'
}

$name = "keel-v$Version-windows-x86_64"
$archiveName = "$name.zip"
$dist = if ($env:KEEL_DIST_DIR) { $env:KEEL_DIST_DIR } else { Join-Path $root 'dist' }
$work = Join-Path ([System.IO.Path]::GetTempPath()) ("keel-package-" + [guid]::NewGuid().ToString('N'))
$package = Join-Path $work $name
$archive = Join-Path $work $archiveName

try {
    $bin = Join-Path $package 'bin'
    $lib = Join-Path $package 'lib'
    New-Item -ItemType Directory -Path $bin, $lib | Out-Null

    Copy-Item -LiteralPath (Join-Path $build 'keelc.exe') -Destination $bin
    foreach ($stage1 in @('keelc-stage1.exe', 'keelc-s1.exe')) {
        $candidate = Join-Path $build $stage1
        if (Test-Path -LiteralPath $candidate -PathType Leaf) {
            Copy-Item -LiteralPath $candidate -Destination (Join-Path $bin 'keelc-stage1.exe')
            break
        }
    }

    $runtime = Join-Path $build 'keel_rt.lib'
    if (-not (Test-Path -LiteralPath $runtime -PathType Leaf)) {
        $runtime = Join-Path $build 'libkeel_rt.a'
    }
    # The compiler's relocatable runtime lookup uses this name on every platform.
    Copy-Item -LiteralPath $runtime -Destination (Join-Path $lib 'libkeel_rt.a')
    foreach ($asset in @('std', 'include', 'README.md')) {
        Copy-Item -LiteralPath (Join-Path $root $asset) -Destination $package -Recurse
    }

    Compress-Archive -LiteralPath $package -DestinationPath $archive -CompressionLevel Optimal
    $unpacked = Join-Path $work 'unpacked'
    $clean = Join-Path $work 'clean'
    Expand-Archive -LiteralPath $archive -DestinationPath $unpacked
    New-Item -ItemType Directory -Path $clean | Out-Null

    $compiler = Join-Path $unpacked "$name/bin/keelc.exe"
    Push-Location -LiteralPath $clean
    try {
        & $compiler init smoke
        if ($LASTEXITCODE -ne 0) { throw "Package smoke init failed ($LASTEXITCODE)." }
        @'
package smoke
import std.sync

pub fn main() -> i64 {
    let channel = Channel.create(1)
    channel.destroy()
    return 0
}
'@ | Set-Content -LiteralPath 'smoke/src/main.keel' -Encoding ascii

        foreach ($command in @('build', 'run', 'test')) {
            & $compiler $command smoke
            if ($LASTEXITCODE -ne 0) { throw "Package smoke $command failed ($LASTEXITCODE)." }
        }
    }
    finally {
        Pop-Location
    }

    $checksum = Join-Path $work 'SHA256SUMS.txt'
    $hash = (Get-FileHash -LiteralPath $archive -Algorithm SHA256).Hash.ToLowerInvariant()
    [System.IO.File]::WriteAllText($checksum, "$hash  $archiveName" + [char]10)
    New-Item -ItemType Directory -Path $dist -Force | Out-Null
    Move-Item -LiteralPath $archive -Destination (Join-Path $dist $archiveName) -Force
    Move-Item -LiteralPath $checksum -Destination (Join-Path $dist 'SHA256SUMS.txt') -Force
    Write-Output (Join-Path $dist $archiveName), (Join-Path $dist 'SHA256SUMS.txt')
}
finally {
    if (Test-Path -LiteralPath $work) {
        Remove-Item -LiteralPath $work -Recurse -Force -ErrorAction SilentlyContinue
    }
}
