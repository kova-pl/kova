#Requires -Version 7.0
[CmdletBinding()]
param(
    [string] $BuildDir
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

$rootDir = Split-Path -Parent $PSScriptRoot
if (-not $BuildDir) {
    $BuildDir = Join-Path $rootDir 'build/windows-x64-release'
    if (-not (Test-Path -LiteralPath (Join-Path $BuildDir 'keelc.exe') -PathType Leaf)) {
        $BuildDir = Join-Path $rootDir 'build'
    }
}
$BuildDir = (Resolve-Path -LiteralPath $BuildDir).ProviderPath

$stage1 = Join-Path $BuildDir 'keelc.exe'
$alias = Join-Path $BuildDir 'keelc-stage1.exe'
$stage2 = Join-Path $BuildDir 'keelc-stage2.exe'
$stage3 = Join-Path $BuildDir 'keelc-stage3.exe'
$kir2 = Join-Path $BuildDir 'stage2.kir'
$kir3 = Join-Path $BuildDir 'stage3.kir'
$obj2 = Join-Path $BuildDir 'stage2.o'
$obj3 = Join-Path $BuildDir 'stage3.o'
$compilerSource = Join-Path $rootDir 'stage1/keelc_s1.keel'
$hello = Join-Path $rootDir 'examples/hello.keel'

Write-Host '[1/5] Build public keelc (Stage-1)'
Invoke-CheckedNative 'cmake' @('--build', $BuildDir, '--target', 'keelc')
Invoke-CheckedNative 'fc.exe' @('/b', $stage1, $alias)

$workDir = Join-Path $BuildDir ('bootstrap-' + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $workDir | Out-Null
$linkOutput = Join-Path $workDir 'keelc.exe'
$linkObject = Join-Path $workDir 'keelc.o'
$optFlag = '--release'
if (Select-String -LiteralPath (Join-Path $BuildDir 'CMakeCache.txt') -Pattern '^CMAKE_BUILD_TYPE:STRING=Debug$') {
    $optFlag = '--opt=0'
}
$priorTmp = $env:TMP
$priorTemp = $env:TEMP
$env:TMP = $workDir
$env:TEMP = $workDir
Push-Location -LiteralPath $workDir
try {
    Write-Host '[2/5] Functional check of public keelc'
    $version = Invoke-CheckedNative $stage1 @('--version')
    if ($version -cnotmatch '^kova [0-9]+\.[0-9]+\.[0-9]+ \(stage1 self-hosted\)$') {
        throw "Unexpected version from the public compiler: $version"
    }
    Write-Host $version
    $snapshot = Invoke-CheckedNative $stage1 @('check', $hello, '--emit-sema-json') | ConvertFrom-Json
    if ($snapshot.schema_version -ne 1 -or $snapshot.diagnostics.Count -ne 0 -or
        -not ($snapshot.symbols | Where-Object { $_.kind -ceq 'fn' -and $_.name -ceq 'main' })) {
        throw 'The public compiler did not emit the expected semantic snapshot.'
    }
    Assert-Hello $stage1 $hello

    Write-Host '[3/5] public keelc (Stage-1) -> keelc-stage2'
    Invoke-CheckedNative $stage1 @('build', $compilerSource, '-o', $linkOutput,
        "--emit-kir=$kir2", "--keep-obj=$linkObject", $optFlag, '--self-link')
    Move-Item -LiteralPath $linkOutput -Destination $stage2 -Force
    Move-Item -LiteralPath $linkObject -Destination $obj2 -Force

    Write-Host '[4/5] keelc-stage2 -> keelc-stage3'
    Invoke-CheckedNative $stage2 @('build', $compilerSource, '-o', $linkOutput,
        "--emit-kir=$kir3", "--keep-obj=$linkObject", $optFlag, '--self-link')
    Move-Item -LiteralPath $linkOutput -Destination $stage3 -Force
    Move-Item -LiteralPath $linkObject -Destination $obj3 -Force
    Assert-Hello $stage3 $hello

    Write-Host '[5/5] Fixed-point SHA-256 and byte comparison'
    Assert-FixedPoint $kir2 $kir3
    Assert-FixedPoint $obj2 $obj3
    Assert-FixedPoint $stage2 $stage3
}
finally {
    Pop-Location
    $env:TMP = $priorTmp
    $env:TEMP = $priorTemp
    Remove-Item -LiteralPath $workDir -Recurse -Force
}

Write-Host 'Bootstrap fixed point verified: Stage-2 and Stage-3 KIR, objects, and executables are byte-identical'
