[CmdletBinding()]
param(
    [Parameter(Position = 0)]
    [string]$BuildDir,

    [Parameter(Position = 1)]
    [string]$Version = '0.4.3',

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
    $Target = if ($env:KOVA_TARGET) { $env:KOVA_TARGET } else { 'windows-x86_64' }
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
$dist = if ($env:KOVA_DIST_DIR) { $env:KOVA_DIST_DIR } else { Join-Path $root 'dist' }
$work = Join-Path $build ("kova-package-" + [guid]::NewGuid().ToString('N'))
$package = Join-Path $work $name
$archive = Join-Path $work $archiveName

try {
    $bin = Join-Path $package 'bin'
    $lib = Join-Path $package 'lib'
    New-Item -ItemType Directory -Path $bin, $lib | Out-Null

    $compiler = Join-Path $build 'kova.exe'
    if (-not (Test-Path -LiteralPath $compiler -PathType Leaf)) {
        throw "No kova.exe compiler found in $build."
    }
    Copy-Item -LiteralPath $compiler -Destination (Join-Path $bin 'kova.exe')

    $companion = Join-Path $build 'kova-obsd.exe'
    if (Test-Path -LiteralPath $companion -PathType Leaf) {
        Copy-Item -LiteralPath $companion -Destination (Join-Path $bin 'kova-obsd.exe')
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
    $coreArchive = Join-Path $build 'libkova_rt_core.a'
    if (Test-Path -LiteralPath $coreArchive -PathType Leaf) {
        & python (Join-Path $root 'scripts/package_sdk_runtime.py') $build (Join-Path $lib 'libkeel_rt.a') $coreArchive
        if ($LASTEXITCODE -ne 0) { throw "Failed to combine native runtime archives ($LASTEXITCODE)." }
    }
    foreach ($pattern in @('libkeel_rt_*_wasm*.a', 'libkova_rt_*_wasm*.a', 'libkeel_rt_wasip2.a', 'libkova_rt_wasip2.a')) {
        foreach ($wasmArchive in Get-ChildItem -LiteralPath $build -Filter $pattern -File) {
            $arch = if ($wasmArchive.Name -like '*_wasm64*.a') { 'wasm64' } else { 'wasm32' }
            $wasmLib = Join-Path $lib $arch
            New-Item -ItemType Directory -Force -Path $wasmLib | Out-Null
            Copy-Item -LiteralPath $wasmArchive.FullName -Destination $wasmLib
        }
    }
    $builtSysroot = Join-Path $build 'sysroot'
    if (Test-Path -LiteralPath $builtSysroot -PathType Container) {
        Copy-Item -LiteralPath $builtSysroot -Destination (Join-Path $lib 'sysroot') -Recurse
    }
    elseif ($env:KOVA_SKIP_SYSROOT_STUBS -ne '1' -and (Get-Command llvm-dlltool -ErrorAction SilentlyContinue)) {
        & python (Join-Path $root 'scripts/build_sysroot_stubs.py') --output-dir (Join-Path $lib 'sysroot') --target windows-x86_64
        if ($LASTEXITCODE -ne 0) { throw "Failed to populate Windows sysroot stubs ($LASTEXITCODE)." }
    }
    foreach ($asset in @('core', 'std', 'x', 'README.md', 'LICENSE', 'LICENSE-APACHE', 'LICENSE-MIT')) {
        $assetPath = Join-Path $root $asset
        if (Test-Path -LiteralPath $assetPath) {
            Copy-Item -LiteralPath $assetPath -Destination $package -Recurse
        }
    }
    # Keep the same runtime source surface as the CMake SDK install.
    $runtimeSources = Get-ChildItem -LiteralPath (Join-Path $root 'runtime') -Recurse -File |
        Where-Object { $_.Extension -in @('.kova', '.def', '.mjs') }
    foreach ($source in $runtimeSources) {
        $relative = $source.FullName.Substring($root.Length + 1)
        $destination = Join-Path $package $relative
        New-Item -ItemType Directory -Force -Path (Split-Path -Parent $destination) | Out-Null
        Copy-Item -LiteralPath $source.FullName -Destination $destination
    }
    Copy-Item -LiteralPath (Join-Path $build 'index') -Destination (Join-Path $package 'index') -Recurse
    $include = Join-Path $package 'include'
    New-Item -ItemType Directory -Force -Path $include | Out-Null
    Copy-Item -LiteralPath (Join-Path $root 'runtime/abi/include/keel') -Destination $include -Recurse

    $forbidden = Get-ChildItem -LiteralPath $package -Recurse -File | Where-Object {
        $_.Extension -in @('.dll', '.pdb', '.so', '.dylib', '.bc') -or $_.Name -like '*llvm_bridge*'
    }
    if ($forbidden) { throw "Forbidden non-whitelist artifact in Windows SDK package: $($forbidden[0].FullName)" }
    $debugName = "$name-debug"
    $debugArchiveName = "$debugName.zip"
    $debugArchive = Join-Path $work $debugArchiveName
    $hasDebugSidecar = $false
    if ($env:KOVA_SPLIT_DEBUGINFO -ne '0') {
        $debugBin = Join-Path $work "$debugName/bin"
        New-Item -ItemType Directory -Path $debugBin -Force | Out-Null
        $objcopy = Get-Command llvm-objcopy -ErrorAction Stop
        foreach ($nameRoot in @('kova', 'kova-obsd')) {
            $payload = Join-Path $bin "$nameRoot.exe"
            if (-not (Test-Path -LiteralPath $payload -PathType Leaf)) { continue }
            $pdbPath = Join-Path $build "$nameRoot.pdb"
            if (Test-Path -LiteralPath $pdbPath -PathType Leaf) {
                Copy-Item -LiteralPath $pdbPath -Destination $debugBin
            }
            else {
                # Self-links carry COFF/DWARF symbols without a PDB.
                & $objcopy.Source --only-keep-debug $payload (Join-Path $debugBin "$nameRoot.debug")
                if ($LASTEXITCODE -ne 0) { throw "Could not extract debug symbols from $payload." }
            }
            & $objcopy.Source --strip-debug $payload
            if ($LASTEXITCODE -ne 0) { throw "Could not strip debug symbols from $payload." }
            $hasDebugSidecar = $true
        }
        if ($hasDebugSidecar) {
            Compress-Archive -LiteralPath (Join-Path $work $debugName) -DestinationPath $debugArchive -CompressionLevel Optimal
        }
    }
    Compress-Archive -LiteralPath $package -DestinationPath $archive -CompressionLevel Optimal
    $maxMib = if ($env:KOVA_MAX_ARCHIVE_MIB) { [double]$env:KOVA_MAX_ARCHIVE_MIB } else { 80.0 }
    if ([double]::IsNaN($maxMib) -or $maxMib -le 0 -or $maxMib -gt 80) {
        throw "KOVA_MAX_ARCHIVE_MIB must be within (0, 80]."
    }
    $archiveMib = (Get-Item -LiteralPath $archive).Length / 1MB
    Write-Host ("[SDK Size Report] {0}: {1:N2} MiB (ceiling {2:N1} MiB)" -f $archiveName, $archiveMib, $maxMib)
    Get-ChildItem -LiteralPath $package -Recurse -File |
        Sort-Object Length -Descending |
        Select-Object -First 10 |
        ForEach-Object {
            $relative = $_.FullName.Substring($package.Length + 1)
            Write-Host ("  {0,6:N2} MiB  {1}" -f ($_.Length / 1MB), $relative)
        }
    if ($archiveMib -gt $maxMib) { throw "Windows release archive $archiveName ($archiveMib MiB) exceeds hard budget $maxMib MiB" }
    $unpacked = Join-Path $work 'unpacked'
    $clean = Join-Path $work 'clean'
    Expand-Archive -LiteralPath $archive -DestinationPath $unpacked
    New-Item -ItemType Directory -Path $clean | Out-Null

    $compiler = Join-Path $unpacked "$name/bin/kova.exe"
    if (Test-Path -LiteralPath (Join-Path $unpacked "$name/bin/keel-obsd.exe")) {
        throw 'Package archive must not contain legacy bin/keel-obsd.exe.'
    }

    $priorTmp = $env:TMP
    $priorTemp = $env:TEMP
    $env:TMP = $clean
    $env:TEMP = $clean
    Push-Location -LiteralPath $clean
    try {
        $versionLine = & $compiler --version
        if ($LASTEXITCODE -ne 0 -or $versionLine -cnotmatch '^kova [0-9]+\.[0-9]+\.[0-9]+([-+][A-Za-z0-9.+-]+)? \(stage1 self-hosted\)$') {
            throw "Package smoke expected Stage-1 kova, got '$versionLine'."
        }
        Write-Host $versionLine
        $obsdExe = Join-Path $unpacked "$name/bin/kova-obsd.exe"
        if (Test-Path -LiteralPath $obsdExe -PathType Leaf) {
            $obsdVer = & $obsdExe --version
            if ($LASTEXITCODE -ne 0 -or $obsdVer -cnotmatch '^kova-obsd [0-9]+\.[0-9]+\.[0-9]+') {
                throw "Package smoke expected kova-obsd version output, got '$obsdVer'."
            }
        }
        & $compiler init smoke
        if ($LASTEXITCODE -ne 0) { throw "Package smoke init failed ($LASTEXITCODE)." }
        & $compiler fetch smoke --offline
        if ($LASTEXITCODE -ne 0) { throw "Package smoke offline fetch failed ($LASTEXITCODE)." }
        @'
package smoke
import std.collections.resource.semantic
import std.mem
import std.sync

@io
pub fn main() -> i64 {
    let channel = Channel[i64].create(1)
    channel.destroy()
    return 0
}
'@ | Set-Content -LiteralPath 'smoke/src/main.kova' -Encoding ascii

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
        $sourceDir = Join-Path $clean 'smoke/src'
        $resolvedFiles = $snapshot.files | ForEach-Object {
            $path = $_.path
            if (-not [IO.Path]::IsPathRooted($path)) { $path = Join-Path $sourceDir $path }
            [IO.Path]::GetFullPath($path)
        }
        foreach ($path in @('std/sync/sync.kova', 'core/obs/ledger.kova', 'runtime/atomic.kova')) {
            $bundled = [IO.Path]::GetFullPath((Join-Path $unpacked "$name/$path"))
            if ($bundled -notin $resolvedFiles) {
                throw "Package smoke expected bundled $bundled in the semantic snapshot."
            }
        }
        & node (Join-Path $root 'editors/vscode/test_lsp_stdio.mjs') $compiler
        if ($LASTEXITCODE -ne 0) { throw "Package smoke LSP failed ($LASTEXITCODE)." }
    }
    finally {
        Pop-Location
        $env:TMP = $priorTmp
        $env:TEMP = $priorTemp
    }

    New-Item -ItemType Directory -Path $dist -Force | Out-Null
    $dist = (Resolve-Path -LiteralPath $dist).ProviderPath
    $lockPath = Join-Path $dist '.kova-package.lock'
    $lock = $null
    while ($null -eq $lock) {
        try {
            $lock = [IO.File]::Open($lockPath, 'OpenOrCreate', 'ReadWrite', 'None')
        }
        catch [IO.IOException] {
            if (($_.Exception.GetBaseException().HResult -band 0xffff) -ne 32) { throw }
            Start-Sleep -Milliseconds 100
        }
    }
    try {
        foreach ($file in @($archiveName, 'SHA256SUMS.txt')) {
            if (Test-Path -LiteralPath (Join-Path $dist $file) -PathType Container) {
                throw "Cannot publish release file to a directory: $file"
            }
        }
        $archives = [Collections.Generic.SortedDictionary[string, string]]::new([StringComparer]::Ordinal)
        foreach ($item in Get-ChildItem -LiteralPath $dist -File) {
            if ($item.Name -cmatch '^kova-v.+\.(?:tar\.gz|zip)$') {
                $archives[$item.Name] = $item.FullName
            }
        }
        $archives[$archiveName] = $archive
        if ($hasDebugSidecar -and (Test-Path -LiteralPath $debugArchive -PathType Leaf)) {
            $archives[$debugArchiveName] = $debugArchive
        }
        $lines = foreach ($item in $archives.GetEnumerator()) {
            $digest = (Get-FileHash -LiteralPath $item.Value -Algorithm SHA256).Hash.ToLowerInvariant()
            "$digest  $($item.Key)"
        }
        $checksum = Join-Path $work 'SHA256SUMS.txt'
        [IO.File]::WriteAllText($checksum, ($lines -join [char]10) + [char]10)
        Move-Item -LiteralPath $archive -Destination $dist -Force
        if ($hasDebugSidecar -and (Test-Path -LiteralPath $debugArchive -PathType Leaf)) {
            Move-Item -LiteralPath $debugArchive -Destination $dist -Force
        }
        $checksumPath = Join-Path $dist 'SHA256SUMS.txt'
        Move-Item -LiteralPath $checksum -Destination $checksumPath -Force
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
    Write-Output (Join-Path $dist $archiveName), (Join-Path $dist 'SHA256SUMS.txt')
}
finally {
    if (Test-Path -LiteralPath $work) {
        Remove-Item -LiteralPath $work -Recurse -Force -ErrorAction SilentlyContinue
    }
}
