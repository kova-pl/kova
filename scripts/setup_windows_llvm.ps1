#Requires -Version 7.4
$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $true

$version = '23.1.6'
$sha256 = '7623f582089983c1cb51030cf1996514b19464e5669099571b399e8543770155'
$sdkDir = Join-Path $env:RUNNER_TEMP 'keel-llvm-sdk'
$vcpkgInstalled = Join-Path $env:RUNNER_TEMP 'keel-vcpkg-installed'
$vcpkgToolchain = Join-Path $env:VCPKG_INSTALLATION_ROOT 'scripts/buildsystems/vcpkg.cmake'

if (-not (Test-Path -LiteralPath $sdkDir -PathType Container)) {
    $asset = "clang+llvm-$version-x86_64-pc-windows-msvc.tar.zst"
    $archive = Join-Path $env:RUNNER_TEMP $asset
    $url = "https://github.com/llvm/llvm-project/releases/download/llvmorg-$version/$asset"
    Write-Host "[$(Get-Date -Format o)] Downloading $asset"
    curl.exe --fail --silent --show-error --location --retry 3 --connect-timeout 30 --max-time 600 --output $archive $url
    Write-Host "[$(Get-Date -Format o)] Download complete"

    Write-Host "[$(Get-Date -Format o)] Verifying LLVM SDK SHA-256"
    if ((Get-FileHash -LiteralPath $archive -Algorithm SHA256).Hash -ne $sha256) {
        throw 'LLVM SDK archive SHA-256 mismatch.'
    }
    Write-Host "[$(Get-Date -Format o)] SHA-256 verified"

    New-Item -ItemType Directory -Path $sdkDir | Out-Null
    Write-Host "[$(Get-Date -Format o)] Extracting LLVM SDK"
    zstd --long=30 -dc $archive | tar.exe -xf - -C $sdkDir --strip-components 1
    Write-Host "[$(Get-Date -Format o)] Extraction complete"
    Remove-Item -LiteralPath $archive
}

foreach ($path in @('lib/cmake/llvm/LLVMConfig.cmake', 'lib/cmake/lld/LLDConfig.cmake',
                    'lib/LLVMCore.lib', 'lib/lldCOFF.lib', 'lib/lldCommon.lib', 'lib/lldWasm.lib')) {
    if (-not (Test-Path -LiteralPath (Join-Path $sdkDir $path) -PathType Leaf)) {
        throw "LLVM SDK is missing $path."
    }
}

$vcpkg = Join-Path $env:VCPKG_INSTALLATION_ROOT 'vcpkg.exe'
& $vcpkg install --classic zlib:x64-windows-static zstd:x64-windows-static libxml2:x64-windows-static `
    "--x-install-root=$vcpkgInstalled"

$llvmRoot = $sdkDir -replace '\\', '/'
Write-Host "Using LLVM and LLD SDK at $llvmRoot"
"LLVM_ROOT=$llvmRoot" >> $env:GITHUB_ENV
"$llvmRoot/bin" >> $env:GITHUB_PATH
"VCPKG_INSTALLED_DIR=$vcpkgInstalled" >> $env:GITHUB_ENV
"KEEL_VCPKG_TOOLCHAIN=$vcpkgToolchain" >> $env:GITHUB_ENV
