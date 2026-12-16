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
    param([string] $Kir)

    $priorRtLib = $env:KEEL_RT_LIB
    Push-Location -LiteralPath $rootDir
    try {
        $env:KEEL_INSTALLED_ROOT = $sources
        $env:KOVA_STD_DIR = Join-Path $sources 'std'
        $env:KEEL_STD_DIR = $env:KOVA_STD_DIR
        $env:KEEL_RT_LIB = $rtLib
        $report = Invoke-CheckedNative $stagedCompiler @('build', $stagedSource, '-o', $linkOutput,
            "--emit-kir=$Kir", "--keep-obj=$linkArchive", $optFlag, '--self-link', '--timings', '--format=json')
    }
    finally {
        $env:KEEL_INSTALLED_ROOT = $settings.KEEL_INSTALLED_ROOT
        $env:KOVA_STD_DIR = $settings.KOVA_STD_DIR
        $env:KEEL_STD_DIR = $settings.KEEL_STD_DIR
        $env:KEEL_RT_LIB = $priorRtLib
        Pop-Location
    }
    $timings = @($report | Where-Object { $_ -match '^\{' } | ConvertFrom-Json |
        Where-Object { $null -ne $_.cgu_total })
    if ($timings.Count -ne 1) {
        throw 'Expected one CGU timings record.'
    }
    $total = $timings[0].cgu_total
    $members = @(Invoke-CheckedNative $archiver $archiveListArgs | Where-Object { $_ -cnotin @('__.SYMDEF', '__.SYMDEF SORTED', '__.SYMDEF_64', '__.SYMDEF_64 SORTED') }).Count
    # Windows COFF coroutine codegen can emit one object (cgu_total=0) even
    # with an explicit CGU count. Only sharded builds must match that count.
    if ($members -ne [Math]::Max(1, $total) -or $members -lt 1 -or $members -gt 64 -or
        ($total -gt 0 -and $cguCount -cne 'auto' -and $members -ne [int]$cguCount)) {
        throw "Requested $cguCount CGUs, emitted $members archive members (cgu_total=$total)."
    }
    Write-Host "CGUs: $members, object cache hits: $($timings[0].cgu_hits)"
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
    $kir2 = Join-Path $BuildDir 'stage2.kir'
    $kir3 = Join-Path $BuildDir 'stage3.kir'
    $archive2 = Join-Path $BuildDir 'stage2.a'
    $archive3 = Join-Path $BuildDir 'stage3.a'
    $hello = Join-Path $rootDir 'examples/hello.kova'

    $optFlag = '--release'
    $cmakeCache = Join-Path $BuildDir 'CMakeCache.txt'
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

    Write-Host '[1/5] Build public kova (Stage-1)'
    Invoke-CheckedNative 'cmake' @('--build', $BuildDir, '--target', 'kova')
    Invoke-CheckedNative 'fc.exe' @('/b', $stage1, $alias)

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
    $workDir = Join-Path $BuildDir ('bootstrap-' + [guid]::NewGuid().ToString('N'))
    New-Item -ItemType Directory -Path $workDir | Out-Null
    $linkOutput = Join-Path $workDir 'kova.exe'
    $settings = @{
        TMP = $workDir
        TEMP = $workDir
        KEEL_SOURCE_ROOT = $rootDir
        KEEL_INSTALLED_ROOT = $null
        KOVA_STD_DIR = Join-Path $rootDir 'std'
        KEEL_STD_DIR = Join-Path $rootDir 'std'
        KEEL_BACKEND_RSP = Join-Path $BuildDir 'keel_backend_libs.rsp'
        KEEL_CGU_COUNT = $cguCount
        KEEL_KEEP_SELF_LINK_ARCHIVE = '1'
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

        # The compiler still uses handle-backed stage0-std. Keep both self-builds
        # in one distribution so they see identical compiler and source paths.
        $sources = Join-Path $workDir 'sources'
        $stagedCompiler = Join-Path $sources 'bin/kova.exe'
        $stagedSource = Join-Path $sources 'compiler/kova_s1.kova'
        $rtLib = Join-Path $BuildDir 'keel_rt.lib'
        if (-not (Test-Path -LiteralPath $rtLib -PathType Leaf)) {
            $rtLib = Join-Path $BuildDir 'libkeel_rt.a'
        }
        $pythonArgs = @('-B', (Join-Path $rootDir 'tests/stage_stage1_test_harness.py'),
            '--stage1-compiler', $stage1, '--keep-main', $sources)
        # A Windows app execution alias can exist without a Python installation.
        $launcher = $null
        foreach ($python in 'python', 'py', 'python3') {
            if (-not (Get-Command $python -CommandType Application -ErrorAction SilentlyContinue)) {
                continue
            }
            $prefix = @()
            if ($python -eq 'py') { $prefix = @('-3') }
            $version = & $python @prefix --version 2>$null
            if ($LASTEXITCODE -eq 0 -and $version -match '^Python 3\.') {
                $launcher = $python
                break
            }
        }
        if (-not $launcher) {
            throw 'Python 3 is required to stage the bootstrap compiler.'
        }
        Invoke-CheckedNative $launcher ($prefix + $pythonArgs)

        Write-Host '[3/5] public kova (Stage-1) -> kova-stage2'
        Build-Stage $kir2
        Move-Item -LiteralPath $linkOutput -Destination $stage2 -Force
        Move-Item -LiteralPath $linkArchive -Destination $archive2 -Force

        Copy-Item -LiteralPath $stage2 -Destination "$stagedCompiler.next"
        Move-Item -LiteralPath "$stagedCompiler.next" -Destination $stagedCompiler -Force
        Write-Host '[4/5] kova-stage2 -> kova-stage3'
        Build-Stage $kir3
        Move-Item -LiteralPath $linkOutput -Destination $stage3 -Force
        Assert-Hello $stage3 $hello

        Write-Host '[5/5] Fixed-point SHA-256 and byte comparison'
        Assert-FixedPoint $kir2 $kir3
        Assert-FixedPoint $archive2 $archive3
        Assert-FixedPoint $stage2 $stage3
    }
    finally {
        Pop-Location
        foreach ($name in $priorSettings.Keys) {
            [Environment]::SetEnvironmentVariable($name, $priorSettings[$name])
        }
        # Defender can briefly hold a newly executed compiler open.
        for ($retry = 0; ; $retry++) {
            try {
                Remove-Item -LiteralPath $workDir -Recurse -Force
                break
            }
            catch {
                if ($retry -ge 5) { throw }
                Start-Sleep -Milliseconds 200
            }
        }
    }

    Write-Host 'Bootstrap fixed point verified: Stage-2 and Stage-3 KIR, object archives, and executables are byte-identical'
}
finally {
    $buildLock.Dispose()
}
