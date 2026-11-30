[CmdletBinding()]
param(
    [Parameter(Position = 0)]
    [string]$BuildDir,

    [Parameter(Position = 1)]
    [string]$Version = '0.2.0'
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
$work = Join-Path $build ("keel-package-" + [guid]::NewGuid().ToString('N'))
$package = Join-Path $work $name
$archive = Join-Path $work $archiveName

try {
    $bin = Join-Path $package 'bin'
    $lib = Join-Path $package 'lib'
    New-Item -ItemType Directory -Path $bin, $lib | Out-Null

    Copy-Item -LiteralPath (Join-Path $build 'keelc.exe') -Destination $bin
    Copy-Item -LiteralPath (Join-Path $bin 'keelc.exe') -Destination (Join-Path $bin 'keelc-stage1.exe')
    $obsd = Join-Path $build 'keel-obsd.exe'
    if (Test-Path -LiteralPath $obsd -PathType Leaf) {
        Copy-Item -LiteralPath $obsd -Destination $bin
    }

    # The compiler's relocatable runtime lookup uses this name on every platform.
    foreach ($runtimeName in @('keel_rt', 'keel_crypto_rt', 'keel_rt_compact', 'keel_rt_obs_stub')) {
        $runtimeArchive = Join-Path $build "$runtimeName.lib"
        if (-not (Test-Path -LiteralPath $runtimeArchive -PathType Leaf)) {
            $runtimeArchive = Join-Path $build "lib$runtimeName.a"
        }
        if ($runtimeName -in @('keel_rt', 'keel_crypto_rt') -or (Test-Path -LiteralPath $runtimeArchive -PathType Leaf)) {
            Copy-Item -LiteralPath $runtimeArchive -Destination (Join-Path $lib "lib$runtimeName.a")
        }
    }
    # Include all WASM packs, including the standalone and PIC math archives.
    foreach ($wasmArchive in Get-ChildItem -LiteralPath $build -Filter 'libkeel_rt_*_wasm*.a' -File) {
        Copy-Item -LiteralPath $wasmArchive.FullName -Destination $lib
    }
    $wasiArchive = Join-Path $build 'libkeel_rt_wasip2.a'
    if (Test-Path -LiteralPath $wasiArchive -PathType Leaf) {
        Copy-Item -LiteralPath $wasiArchive -Destination $lib
    }
    foreach ($asset in @('std', 'include', 'README.md')) {
        Copy-Item -LiteralPath (Join-Path $root $asset) -Destination $package -Recurse
    }

    Compress-Archive -LiteralPath $package -DestinationPath $archive -CompressionLevel Optimal
    $unpacked = Join-Path $work 'unpacked'
    $clean = Join-Path $work 'clean'
    Expand-Archive -LiteralPath $archive -DestinationPath $unpacked
    New-Item -ItemType Directory -Path $clean | Out-Null

    $compiler = Join-Path $unpacked "$name/bin/keelc.exe"
    $priorTmp = $env:TMP
    $priorTemp = $env:TEMP
    $env:TMP = $clean
    $env:TEMP = $clean
    Push-Location -LiteralPath $clean
    try {
        $versionLine = & $compiler --version
        if ($LASTEXITCODE -ne 0 -or $versionLine -cnotmatch '^keelc [0-9]+\.[0-9]+\.[0-9]+ \(stage1 self-hosted\)$') {
            throw "Package smoke expected Stage-1 keelc, got '$versionLine'."
        }
        Write-Host $versionLine
        & $compiler init smoke
        if ($LASTEXITCODE -ne 0) { throw "Package smoke init failed ($LASTEXITCODE)." }
        & $compiler fetch smoke --offline
        if ($LASTEXITCODE -ne 0) { throw "Package smoke offline fetch failed ($LASTEXITCODE)." }
        @'
package smoke
import std.sync

pub fn main() -> i64 {
    let channel = Channel.create(1)
    channel.destroy()
    return 0
}
'@ | Set-Content -LiteralPath 'smoke/src/main.keel' -Encoding ascii

        foreach ($mode in @('-O0', '--release')) {
            foreach ($command in @('build', 'run')) {
                & $compiler $command smoke $mode
                if ($LASTEXITCODE -ne 0) { throw "Package smoke $command $mode failed ($LASTEXITCODE)." }
            }
        }
        & $compiler test smoke
        if ($LASTEXITCODE -ne 0) { throw "Package smoke test failed ($LASTEXITCODE)." }
        $snapshot = & $compiler check smoke --emit-sema-json | ConvertFrom-Json
        if ($LASTEXITCODE -ne 0 -or $snapshot.schema_version -ne 1 -or $snapshot.diagnostics.Count -ne 0) {
            throw 'Package smoke semantic check failed.'
        }
        $bundledSync = [IO.Path]::GetFullPath((Join-Path $unpacked "$name/std/sync/sync.keel"))
        # Snapshot paths are relative to the entry file's directory.
        $sourceDir = Join-Path $clean 'smoke/src'
        $bundledFile = $snapshot.files | Where-Object {
            $path = $_.path
            if (-not [IO.Path]::IsPathRooted($path)) { $path = Join-Path $sourceDir $path }
            [IO.Path]::GetFullPath($path) -eq $bundledSync
        }
        if (-not $bundledFile) {
            throw "Package smoke expected bundled $bundledSync in the semantic snapshot."
        }
        & node (Join-Path $root 'editors/vscode/test_lsp_stdio.mjs') $compiler
        if ($LASTEXITCODE -ne 0) { throw "Package smoke LSP failed ($LASTEXITCODE)." }
    }
    finally {
        Pop-Location
        $env:TMP = $priorTmp
        $env:TEMP = $priorTemp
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
