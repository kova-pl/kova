[CmdletBinding()]
param(
    [Parameter(Position = 0)]
    [string]$BuildDir,

    [Parameter(Position = 1)]
    [string]$Version = '0.2.0',

    [Parameter(Position = 2)]
    [string]$Target
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
if (-not $BuildDir) {
    $BuildDir = Join-Path $root 'build/windows-x64-release'
}
$build = (Resolve-Path -LiteralPath $BuildDir).ProviderPath

if (-not $Target) {
    $Target = if ($env:KOVA_TARGET) {
        $env:KOVA_TARGET
    }
    elseif ($env:KEEL_TARGET) {
        $env:KEEL_TARGET
    }
    else {
        'windows-x86_64'
    }
}
if ($Target -ceq 'windows-x64') { $Target = 'windows-x86_64' }
if ($Target -cne 'windows-x86_64') {
    throw "package_release.ps1 packages only windows-x86_64, not $Target."
}

$Version = $Version -creplace '^release/', ''
$Version = $Version -creplace '^v', ''
if ($Version -cnotmatch '\A[0-9]+\.[0-9]+\.[0-9]+([-+][A-Za-z0-9.+-]+)?\z') {
    throw 'Usage: package_release.ps1 [build_dir] [version] [target]'
}

$name = "kova-v$Version-windows-x86_64"
$archiveName = "$name.zip"
$legacyName = "keel-v$Version-windows-x86_64"
$legacyArchiveName = "$legacyName.zip"
$dist = if ($env:KOVA_DIST_DIR) {
    $env:KOVA_DIST_DIR
}
elseif ($env:KOVAR_DIST_DIR) {
    $env:KOVAR_DIST_DIR
}
elseif ($env:KEEL_DIST_DIR) {
    $env:KEEL_DIST_DIR
}
else {
    Join-Path $root 'dist'
}
$work = Join-Path $build ("kova-package-" + [guid]::NewGuid().ToString('N'))
$package = Join-Path $work $name
$archive = Join-Path $work $archiveName
$legacyArchive = Join-Path $work $legacyArchiveName

try {
    $bin = Join-Path $package 'bin'
    $lib = Join-Path $package 'lib'
    New-Item -ItemType Directory -Path $bin, $lib | Out-Null

    # KOV-836 renames the driver to kova. Keep packaging usable on both sides of
    # that cut-over, while publishing the final bin/kova.exe entry point.
    $compiler = $null
    foreach ($candidate in @('kova.exe', 'keelc.exe', 'kovar.exe')) {
        $path = Join-Path $build $candidate
        if (Test-Path -LiteralPath $path -PathType Leaf) {
            $compiler = $path
            break
        }
    }
    if (-not $compiler) {
        throw "No kova, keelc or kovar compiler found in $build."
    }
    Copy-Item -LiteralPath $compiler -Destination (Join-Path $bin 'kova.exe')
    Copy-Item -LiteralPath (Join-Path $bin 'kova.exe') -Destination (Join-Path $bin 'keelc.exe')
    Copy-Item -LiteralPath (Join-Path $bin 'kova.exe') -Destination (Join-Path $bin 'kova-stage1.exe')
    Copy-Item -LiteralPath (Join-Path $bin 'kova.exe') -Destination (Join-Path $bin 'keelc-stage1.exe')

    # Keep the root compiler byte-identical to the relocatable entry point.
    $rootExecutable = Join-Path $work 'kova.exe'
    Copy-Item -LiteralPath (Join-Path $bin 'kova.exe') -Destination $rootExecutable
    foreach ($companion in @('kova-obsd.exe', 'keel-obsd.exe', 'kovar-obsd.exe')) {
        $executable = Join-Path $build $companion
        if (Test-Path -LiteralPath $executable -PathType Leaf) {
            Copy-Item -LiteralPath $executable -Destination $bin
        }
    }

    # The compiler's relocatable runtime lookup uses these names on every platform.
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
    foreach ($pattern in @('libkeel_rt_*_wasm*.a', 'libkova_rt_*_wasm*.a')) {
        foreach ($wasmArchive in Get-ChildItem -LiteralPath $build -Filter $pattern -File) {
            Copy-Item -LiteralPath $wasmArchive.FullName -Destination $lib
        }
    }
    foreach ($wasiName in @('libkeel_rt_wasip2.a', 'libkova_rt_wasip2.a')) {
        $wasiArchive = Join-Path $build $wasiName
        if (Test-Path -LiteralPath $wasiArchive -PathType Leaf) {
            Copy-Item -LiteralPath $wasiArchive -Destination $lib
        }
    }
    foreach ($asset in @('std', 'x', 'include', 'README.md', 'LICENSE', 'LICENSE-APACHE', 'LICENSE-MIT')) {
        $assetPath = Join-Path $root $asset
        if (Test-Path -LiteralPath $assetPath) {
            Copy-Item -LiteralPath $assetPath -Destination $package -Recurse
        }
    }

    $rootMembers = @($package, $rootExecutable)
    foreach ($library in Get-ChildItem -LiteralPath $lib -File) {
        $path = Join-Path $work $library.Name
        Copy-Item -LiteralPath $library.FullName -Destination $path
        $rootMembers += $path
    }
    Compress-Archive -LiteralPath $rootMembers -DestinationPath $archive -CompressionLevel Optimal
    $unpacked = Join-Path $work 'unpacked'
    $clean = Join-Path $work 'clean'
    Expand-Archive -LiteralPath $archive -DestinationPath $unpacked
    New-Item -ItemType Directory -Path $clean | Out-Null

    $compiler = Join-Path $unpacked "$name/bin/kova.exe"
    $rootCompiler = Join-Path $unpacked 'kova.exe'
    if (-not (Test-Path -LiteralPath $rootCompiler -PathType Leaf)) {
        throw 'Package archive is missing the root kova.exe executable.'
    }
    if ((Get-FileHash -LiteralPath $rootCompiler -Algorithm SHA256).Hash -cne
        (Get-FileHash -LiteralPath $compiler -Algorithm SHA256).Hash) {
        throw 'Package archive root kova.exe does not match bin/kova.exe.'
    }
    $priorTmp = $env:TMP
    $priorTemp = $env:TEMP
    $env:TMP = $clean
    $env:TEMP = $clean
    Push-Location -LiteralPath $clean
    try {
        $versionLine = & $compiler --version
        if ($LASTEXITCODE -ne 0 -or $versionLine -cnotmatch '^(kova|keelc|kovar) [0-9]+\.[0-9]+\.[0-9]+ \(stage1 self-hosted\)$') {
            throw "Package smoke expected Stage-1 kova, keelc or kovar, got '$versionLine'."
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

        Copy-Item -LiteralPath 'smoke' -Destination 'root-smoke' -Recurse
        $priorStd = $env:KEEL_STD_DIR
        try {
            $env:KEEL_STD_DIR = Join-Path $unpacked "$name/std"
            & $rootCompiler build root-smoke -O0
            if ($LASTEXITCODE -ne 0) { throw "Package smoke root build failed ($LASTEXITCODE)." }
        }
        finally {
            $env:KEEL_STD_DIR = $priorStd
        }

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

    $legacyPackage = Join-Path $work $legacyName
    Move-Item -LiteralPath $package -Destination $legacyPackage
    Compress-Archive -LiteralPath $legacyPackage -DestinationPath $legacyArchive -CompressionLevel Optimal

    New-Item -ItemType Directory -Path $dist -Force | Out-Null
    $dist = (Resolve-Path -LiteralPath $dist).ProviderPath
    # Share the Win32 lock with the Git Bash packager. Keep the lock file in place.
    $lockPath = Join-Path $dist '.kova-package.lock'
    $lock = $null
    while ($null -eq $lock) {
        try {
            $lock = [IO.File]::Open($lockPath, 'OpenOrCreate', 'ReadWrite', 'None')
        }
        catch [IO.IOException] {
            # ERROR_SHARING_VIOLATION
            if (($_.Exception.GetBaseException().HResult -band 0xffff) -ne 32) { throw }
            Start-Sleep -Milliseconds 100
        }
    }
    try {
        foreach ($file in @($archiveName, $legacyArchiveName, 'SHA256SUMS.txt')) {
            if (Test-Path -LiteralPath (Join-Path $dist $file) -PathType Container) {
                throw "Cannot publish release file to a directory: $file"
            }
        }
        $archives = [Collections.Generic.SortedDictionary[string, string]]::new([StringComparer]::Ordinal)
        foreach ($item in Get-ChildItem -LiteralPath $dist -File) {
            if ($item.Name -cmatch '^(?:kova|keel)-v.+\.(?:tar\.gz|zip)$') {
                $archives[$item.Name] = $item.FullName
            }
        }
        $archives[$archiveName] = $archive
        $archives[$legacyArchiveName] = $legacyArchive
        $lines = foreach ($item in $archives.GetEnumerator()) {
            $digest = (Get-FileHash -LiteralPath $item.Value -Algorithm SHA256).Hash.ToLowerInvariant()
            "$digest  $($item.Key)"
        }
        $checksum = Join-Path $work 'SHA256SUMS.txt'
        [IO.File]::WriteAllText($checksum, ($lines -join [char]10) + [char]10)
        Move-Item -LiteralPath $archive, $legacyArchive -Destination $dist -Force
        $checksumPath = Join-Path $dist 'SHA256SUMS.txt'
        Move-Item -LiteralPath $checksum -Destination $checksumPath -Force
        # Re-read every published archive instead of trusting the staged bytes.
        foreach ($line in [IO.File]::ReadAllLines($checksumPath)) {
            if ($line -cnotmatch '^([a-f0-9]{64})  ([A-Za-z0-9._+-]+)$') {
                throw 'Publish wrote a malformed SHA256SUMS.txt record.'
            }
            $expectedDigest = $Matches[1]
            $name = $Matches[2]
            $actualDigest = (Get-FileHash -LiteralPath (Join-Path $dist $name) -Algorithm SHA256).Hash.ToLowerInvariant()
            if ($actualDigest -cne $expectedDigest) {
                throw "Final archive checksum mismatch for $name."
            }
        }
    }
    finally {
        $lock.Dispose()
    }
    Write-Output (Join-Path $dist $archiveName), (Join-Path $dist $legacyArchiveName), (Join-Path $dist 'SHA256SUMS.txt')
}
finally {
    if (Test-Path -LiteralPath $work) {
        Remove-Item -LiteralPath $work -Recurse -Force -ErrorAction SilentlyContinue
    }
}
