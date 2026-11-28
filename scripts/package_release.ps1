[CmdletBinding()]
param(
    [Parameter(Position = 0)]
    [string]$BuildDir,

    [Parameter(Position = 1)]
    [string]$Version = '0.3.0'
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

$name = "kovar-v$Version-windows-x86_64"
$archiveName = "$name.zip"
$dist = if ($env:KOVAR_DIST_DIR) { $env:KOVAR_DIST_DIR } else { Join-Path $root 'dist' }
$work = Join-Path $build ("kovar-package-" + [guid]::NewGuid().ToString('N'))
$package = Join-Path $work $name
$archive = Join-Path $work $archiveName

try {
    $bin = Join-Path $package 'bin'
    $lib = Join-Path $package 'lib'
    New-Item -ItemType Directory -Path $bin, $lib | Out-Null

    foreach ($executable in @('kovar.exe', 'keelc.exe', 'keel-llvm-compile-worker.exe')) {
        Copy-Item -LiteralPath (Join-Path $build $executable) -Destination $bin
    }
    Copy-Item -LiteralPath (Join-Path $bin 'kovar.exe') -Destination (Join-Path $bin 'kovar-stage1.exe')
    foreach ($companion in @('kovar-ui.exe', 'kovar-obsd.exe', 'kovar-seed-boot.exe')) {
        $executable = Join-Path $build $companion
        if (Test-Path -LiteralPath $executable -PathType Leaf) {
            Copy-Item -LiteralPath $executable -Destination $bin
        }
    }

    # Bridge compilers and programs use both archive spellings.
    foreach ($runtimeName in @('kovar_rt', 'kovar_crypto_rt', 'kovar_rt_compact', 'kovar_rt_obs_stub',
                               'keel_rt', 'keel_crypto_rt', 'keel_rt_compact', 'keel_rt_obs_stub')) {
        $runtimeArchive = Join-Path $build "$runtimeName.lib"
        if (-not (Test-Path -LiteralPath $runtimeArchive -PathType Leaf)) {
            $runtimeArchive = Join-Path $build "lib$runtimeName.a"
        }
        Copy-Item -LiteralPath $runtimeArchive -Destination (Join-Path $lib "lib$runtimeName.a")
    }
    foreach ($shared in @('keel_rt_shared.dll', 'keel_rt_shared.lib', 'libkeel_rt_shared.dll.a')) {
        $runtime = Join-Path $build $shared
        if (Test-Path -LiteralPath $runtime -PathType Leaf) {
            Copy-Item -LiteralPath $runtime -Destination $lib
        }
    }
    # Include all WASM packs, including the standalone and PIC math archives.
    foreach ($pattern in @('libkovar_rt_*_wasm*.a', 'libkeel_rt_*_wasm*.a', 'libkovar_rt_wasip2.a', 'libkeel_rt_wasip2.a')) {
        foreach ($wasmArchive in Get-ChildItem -LiteralPath $build -Filter $pattern -File) {
            Copy-Item -LiteralPath $wasmArchive.FullName -Destination $lib
        }
    }
    foreach ($asset in @('std', 'include', 'README.md')) {
        Copy-Item -LiteralPath (Join-Path $root $asset) -Destination $package -Recurse
    }
    foreach ($seed in @('stage1_seed.ll', 'stage1_seed.kir')) {
        $seedPath = Join-Path $root "bootstrap/$seed"
        if (Test-Path -LiteralPath $seedPath -PathType Leaf) {
            $bootstrap = Join-Path $package 'bootstrap'
            New-Item -ItemType Directory -Path $bootstrap | Out-Null
            Copy-Item -LiteralPath $seedPath -Destination $bootstrap
            break
        }
    }

    Compress-Archive -LiteralPath $package -DestinationPath $archive -CompressionLevel Optimal
    $unpacked = Join-Path $work 'unpacked'
    $clean = Join-Path $work 'clean'
    Expand-Archive -LiteralPath $archive -DestinationPath $unpacked
    New-Item -ItemType Directory -Path $clean | Out-Null

    $compiler = Join-Path $unpacked "$name/bin/kovar.exe"
    $priorTmp = $env:TMP
    $priorTemp = $env:TEMP
    $env:TMP = $clean
    $env:TEMP = $clean
    Push-Location -LiteralPath $clean
    try {
        $versionLine = & $compiler --version
        if ($LASTEXITCODE -ne 0 -or $versionLine -cnotmatch '^kovar [0-9]+\.[0-9]+\.[0-9]+$') {
            throw "Package smoke expected Stage-1 kovar, got '$versionLine'."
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
'@ | Set-Content -LiteralPath 'smoke/src/main.kova' -Encoding ascii

        foreach ($command in @('build', 'run', 'test')) {
            & $compiler $command smoke
            if ($LASTEXITCODE -ne 0) { throw "Package smoke $command failed ($LASTEXITCODE)." }
        }
        $snapshot = & $compiler check smoke --emit-sema-json | ConvertFrom-Json
        if ($LASTEXITCODE -ne 0 -or $snapshot.schema_version -ne 1 -or $snapshot.diagnostics.Count -ne 0) {
            throw 'Package smoke semantic check failed.'
        }
        if (-not ($snapshot.files | Where-Object { $_.path -match '/unpacked/.*/std/sync/sync\.(keel|kova)$' })) {
            throw 'Package smoke expected bundled std.sync in the semantic snapshot.'
        }
        & node (Join-Path $root 'tests/test_bridge_lsp.mjs') $compiler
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
