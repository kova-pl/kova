#Requires -Version 7.0
[CmdletBinding()]
param(
    [string] $BuildDir,
    [ValidateSet('0', '2', '3')]
    [string] $Optimization
)

$ErrorActionPreference = 'Stop'
# Check native exit codes explicitly, including when the caller enables this preference.
$PSNativeCommandUseErrorActionPreference = $false

function Invoke-CheckedNative {
    param([string] $Executable, [string[]] $ArgumentList)

    & $Executable @ArgumentList
    if ($LASTEXITCODE -ne 0) {
        throw "'$Executable' exited with code $LASTEXITCODE."
    }
}

function Assert-Hello {
    param([string] $Compiler, [string] $Source)

    $output = (Invoke-CheckedNative $Compiler @('run', $Source)) -join "`n"
    if ($output -cne 'Hello, World!') {
        throw "Unexpected hello output from '$Compiler': $output"
    }
}

function Assert-FixedPoint {
    param([string] $Stage2File, [string] $Stage3File)

    $stage2Hash = (Get-FileHash -LiteralPath $Stage2File -Algorithm SHA256).Hash
    $stage3Hash = (Get-FileHash -LiteralPath $Stage3File -Algorithm SHA256).Hash
    Write-Host "$stage2Hash  $Stage2File"
    Write-Host "$stage3Hash  $Stage3File"
    if ($stage2Hash -ne $stage3Hash) {
        throw "SHA-256 mismatch between '$Stage2File' and '$Stage3File'."
    }
    Invoke-CheckedNative 'fc.exe' @('/b', $Stage2File, $Stage3File)
}

function Build-Stage {
    param([string] $Compiler, [string] $Cbpir)

    $report = Invoke-CheckedNative $Compiler @('build', $compilerSource, '-o', $linkOutput,
        "--emit-cbpir=$Cbpir", "--keep-obj=$linkArchive", $optFlag, '--self-link', '--timings', '--format=json')
    $timings = @($report | Where-Object { $_ -match '^\{' } | ConvertFrom-Json |
        Where-Object { $null -ne $_.cgu_total })
    $members = @(Invoke-CheckedNative $archiver $archiveListArgs | Where-Object { $_ -cnotin @('__.SYMDEF', '__.SYMDEF SORTED', '__.SYMDEF_64', '__.SYMDEF_64 SORTED') }).Count
    if ($members -lt 1) {
        throw 'self-link archive contains no object members.'
    }
    if ($timings.Count -gt 0) {
        $total = $timings[0].cgu_total
        if ($members -ne [Math]::Max(1, $total)) {
            throw "Requested $cguCount CGUs, emitted $members archive members (cgu_total=$total)."
        }
        Write-Host "CGUs: $members, object cache hits: $($timings[0].cgu_hits)"
    }
    else {
        Write-Host "CGU timing record unavailable, archive members: $members"
    }
}

function Enter-BuildLock {
    param([string] $Path)

    $busyCodes = if ($IsWindows) { 32, 33 } else { 11, 35 }
    while ($true) {
        try {
            return [IO.File]::Open($Path, [IO.FileMode]::OpenOrCreate,
                [IO.FileAccess]::ReadWrite, [IO.FileShare]::None)
        }
        catch [IO.IOException] {
            if (($_.Exception.HResult -band 0xffff) -notin $busyCodes) {
                throw
            }
            Start-Sleep -Milliseconds 200
        }
    }
}

$rootDir = Split-Path -Parent $PSScriptRoot
if (-not $BuildDir) {
    $BuildDir = Join-Path $rootDir 'build/windows-x64-release'
    if (-not (Test-Path -LiteralPath (Join-Path $BuildDir 'kova.exe') -PathType Leaf)) {
        $BuildDir = Join-Path $rootDir 'build'
    }
}
$BuildDir = (Resolve-Path -LiteralPath $BuildDir).ProviderPath

# Keep CMake, the two self-builds, and the fixed-point comparison under one lock.
# Leave the lock file in place so waiters keep opening the same file.
$buildLock = Enter-BuildLock (Join-Path $BuildDir '.verify-bootstrap.lock')
try {
    $stage1 = Join-Path $BuildDir 'kova.exe'
    $alias = Join-Path $BuildDir 'stage1-bin/kova.exe'
    $stage2 = Join-Path $BuildDir 'kova-stage2.exe'
    $stage3 = Join-Path $BuildDir 'kova-stage3.exe'
    $cbpir2 = Join-Path $BuildDir 'stage2.cbpir'
    $cbpir3 = Join-Path $BuildDir 'stage3.cbpir'
    $archiveExtension = if ($IsWindows) { '.lib' } else { '.a' }
    $archive2 = Join-Path $BuildDir ("stage2$archiveExtension")
    $archive3 = Join-Path $BuildDir ("stage3$archiveExtension")
    $compilerSource = Join-Path $rootDir 'compiler/kova_s1.kova'
    $hello = Join-Path $rootDir 'examples/hello.kova'

    $optFlag = '--release'
    $cmakeCache = Join-Path $BuildDir 'CMakeCache.txt'
    $obsLite = Select-String -LiteralPath $cmakeCache -Pattern '^KOVA_COMPILER_OBS_LITE:BOOL=(ON|OFF)$'
    if ($obsLite -and $obsLite.Matches[0].Groups[1].Value -eq 'ON' -and
        (Test-Path -LiteralPath (Join-Path $BuildDir 'self-hosted-bin/kova.exe') -PathType Leaf)) {
        $alias = Join-Path $BuildDir 'self-hosted-bin/kova.exe'
    }
    $debugBuild = Select-String -LiteralPath $cmakeCache -Pattern '^CMAKE_BUILD_TYPE:STRING=Debug$' -Quiet
    if ($Optimization) {
        $optFlag = "--opt=$Optimization"
    }
    elseif ($debugBuild) {
        $optFlag = '--opt=0'
    }
    $cachedCount = Select-String -LiteralPath $cmakeCache -Pattern '^KOVA_BOOTSTRAP_CGU_COUNT:STRING=(.+)$'
    $cguCount = if ($env:KEEL_CGU_COUNT) { $env:KEEL_CGU_COUNT }
        elseif ($cachedCount) { $cachedCount.Matches[0].Groups[1].Value }
        else { '4' }
    if ($cguCount -cnotmatch '\A(auto|[1-9]|[1-5][0-9]|6[0-4])\z') {
        throw 'KEEL_CGU_COUNT must be an integer from 1 to 64 or auto.'
    }

    $usesDefaultSeed = Select-String -LiteralPath $cmakeCache -Pattern '^KOVA_BOOTSTRAP_USES_DEFAULT_SEED:INTERNAL=(ON|OFF)$'
    if ($usesDefaultSeed) {
        $usesSeed = $usesDefaultSeed.Matches[0].Groups[1].Value -eq 'ON'
    }
    else {
        $fromSeed = Select-String -LiteralPath $cmakeCache -Pattern '^KEEL_BOOTSTRAP_FROM_SEED:BOOL=(.+)$'
        $prebuiltStage1 = Select-String -LiteralPath $cmakeCache -Pattern '^KEEL_PREBUILT_STAGE1_COMPILER:FILEPATH=(.+)$'
        $prebuiltKova = Select-String -LiteralPath $cmakeCache -Pattern '^KOVA_PREBUILT_COMPILER:FILEPATH=(.+)$'
        $bootstrapCompiler = Select-String -LiteralPath $cmakeCache -Pattern '^KOVA_BOOTSTRAP:FILEPATH=(.+)$'
        $fromSeedVal = if ($fromSeed) { $fromSeed.Matches[0].Groups[1].Value.Trim() } else { 'ON' }
        $usesSeed = ($fromSeedVal -match '^(?i:1|ON|YES|TRUE|Y)$') -and
            (-not $prebuiltStage1 -or [string]::IsNullOrWhiteSpace($prebuiltStage1.Matches[0].Groups[1].Value)) -and
            (-not $prebuiltKova -or [string]::IsNullOrWhiteSpace($prebuiltKova.Matches[0].Groups[1].Value)) -and
            (-not $bootstrapCompiler -or [string]::IsNullOrWhiteSpace($bootstrapCompiler.Matches[0].Groups[1].Value))
    }
    if ($usesSeed) {
        $python = Get-Command python -ErrorAction SilentlyContinue
        if (-not $python) { $python = Get-Command python3 -ErrorAction SilentlyContinue }
        if (-not $python) { throw 'Python is required to verify bootstrap seeds.' }
        $seedFetcher = Join-Path $rootDir 'scripts/fetch_bootstrap_seeds.py'
        $seedManifest = Join-Path $rootDir 'bootstrap/SEED_MANIFEST.txt'
        Invoke-CheckedNative $python.Source @($seedFetcher, '--manifest', $seedManifest) | Out-Null
    }

    Write-Host '[1/5] Build public kova (Stage-1)'
    Invoke-CheckedNative 'cmake' @('--build', $BuildDir, '--target', 'kova')
    Assert-FixedPoint $stage1 $alias

    $linkArchive = $archive3
    $arCache = Select-String -LiteralPath $cmakeCache -Pattern '^CMAKE_AR:FILEPATH=(.+)$'
    if (-not $arCache) {
        throw 'CMake did not record an archiver for checking retained object archives.'
    }
    $archiver = $arCache.Matches[0].Groups[1].Value
    $archiveListArgs = if ((Split-Path -Leaf $archiver) -match '^(llvm-)?lib(\.exe)?$') {
        @('/nologo', '/list', $linkArchive)
    } else {
        @('t', $linkArchive)
    }
    # Self-build both stages from the checkout, even when a different SDK is
    # active in the shell. The Stage-2 executable lives outside the SDK tree.
    $rtLib = Join-Path $BuildDir 'kova_rt.lib'
    if (-not (Test-Path -LiteralPath $rtLib -PathType Leaf)) {
        $rtLib = Join-Path $BuildDir 'libkova_rt.a'
    }
    $rtLib = (Resolve-Path -LiteralPath $rtLib).ProviderPath
    $backend = (Resolve-Path -LiteralPath (Join-Path $BuildDir 'keel_backend_libs.rsp')).ProviderPath
    $workDir = Join-Path $BuildDir ('bootstrap-' + [guid]::NewGuid().ToString('N'))
    New-Item -ItemType Directory -Path $workDir | Out-Null
    $linkOutput = Join-Path $workDir 'kova.exe'
    $settings = @{
        KEEL_SOURCE_ROOT = $rootDir
        KEEL_INSTALLED_ROOT = $rootDir
        KOVA_STD_DIR = Join-Path $rootDir 'std'
        KEEL_STD_DIR = Join-Path $rootDir 'std'
        KOVA_RT_LIB = $rtLib
        KEEL_RT_LIB = $rtLib
        KEEL_BACKEND_RSP = $backend
        TMP = $workDir
        TEMP = $workDir
        KEEL_CGU_COUNT = $cguCount
        KOVA_KEEP_SELF_LINK_ARCHIVE = '1'
        KEEL_CGU_CACHE = '0'
        KEEL_FRONTEND_CACHE = '0'
    }
    # Lowering with an unoptimized compiler can exceed the worker stack. Keep
    # the requested CGU count and use the caller's stack by default.
    if (($optFlag -eq '--opt=0' -or $debugBuild) -and -not $env:KEEL_CGU_JOBS) {
        $settings.KEEL_CGU_JOBS = '1'
    }
    $priorSettings = @{}
    foreach ($name in $settings.Keys) {
        $priorSettings[$name] = [Environment]::GetEnvironmentVariable($name)
        [Environment]::SetEnvironmentVariable($name, $settings[$name])
    }
    Push-Location -LiteralPath $workDir
    try {
        Write-Host '[2/5] Functional check of public kova'
        $version = Invoke-CheckedNative $stage1 @('--version')
        if ($version -cnotmatch '^kova [0-9]+\.[0-9]+\.[0-9]+([-+][0-9A-Za-z.+-]+)? \(stage1 self-hosted\)$') {
            throw "Unexpected version from the public compiler: $version"
        }
        Write-Host $version
        $snapshot = Invoke-CheckedNative $stage1 @('check', $hello, '--emit-sema-json') | ConvertFrom-Json
        if ($snapshot.schema_version -ne 1 -or $snapshot.diagnostics.Count -ne 0 -or
            -not ($snapshot.symbols | Where-Object { $_.kind -ceq 'fn' -and $_.name -ceq 'main' })) {
            throw 'The public compiler did not emit the expected semantic snapshot.'
        }
        Assert-Hello $stage1 $hello

        Write-Host '[3/5] public kova (Stage-1) -> kova-stage2'
        Build-Stage $stage1 $cbpir2
        Move-Item -LiteralPath $linkOutput -Destination $stage2 -Force
        Move-Item -LiteralPath $linkArchive -Destination $archive2 -Force

        Write-Host '[4/5] kova-stage2 -> kova-stage3'
        Build-Stage $stage2 $cbpir3
        Move-Item -LiteralPath $linkOutput -Destination $stage3 -Force
        Move-Item -LiteralPath $linkArchive -Destination $archive3 -Force
        Assert-Hello $stage3 $hello

        Write-Host '[5/5] Fixed-point SHA-256 and byte comparison'
        Assert-FixedPoint $cbpir2 $cbpir3
        Assert-FixedPoint $archive2 $archive3
        Assert-FixedPoint $stage2 $stage3
    }
    finally {
        Pop-Location
        foreach ($name in $priorSettings.Keys) {
            [Environment]::SetEnvironmentVariable($name, $priorSettings[$name])
        }
        # A recently executed .exe may remain locked briefly. Never suppress
        # a permanent cleanup error or retry an unrelated failure.
        for ($retry = 0; ; $retry++) {
            try {
                Remove-Item -LiteralPath $workDir -Recurse -Force
                break
            }
            catch [IO.IOException] {
                if (-not $IsWindows -or $retry -ge 5 -or
                    ($_.Exception.HResult -band 0xffff) -notin 32, 33) { throw }
                Start-Sleep -Milliseconds 200
            }
        }
    }

    Write-Host 'Bootstrap fixed point verified: Stage-2 and Stage-3 CBPIR, object archives, and executables are byte-identical'
}
finally {
    $buildLock.Dispose()
}
