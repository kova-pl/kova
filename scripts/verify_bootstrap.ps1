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
    param([string] $Compiler, [string] $Program, [string] $Stage)

    Invoke-CheckedNative $Compiler @('build', 'examples/hello.keel', '-o', $Program)
    $output = (Invoke-CheckedNative $Program) -join "`n"
    if ($output.TrimEnd("`r`n".ToCharArray()) -cne 'Hello, World!') {
        throw "Unexpected $Stage hello output: $output"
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

$stage0 = Join-Path $BuildDir 'keelc.exe'
$stage1 = Join-Path $BuildDir 'keelc-stage1.exe'
$stage2 = Join-Path $BuildDir 'keelc-stage2.exe'
$stage3 = Join-Path $BuildDir 'keelc-stage3.exe'
$hello1 = Join-Path $BuildDir '.s1_hello.exe'
$hello3 = Join-Path $BuildDir '.s3_hello.exe'
$kir2 = Join-Path $BuildDir 'stage2.kir'
$kir3 = Join-Path $BuildDir 'stage3.kir'
$obj2 = Join-Path $BuildDir 'stage2.o'
$obj3 = Join-Path $BuildDir 'stage3.o'
$compilerSource = 'stage1/keelc_s1.keel'

Push-Location -LiteralPath $rootDir
try {
    # CMake's Windows Ninja link line contains backslashes, which POSIX shlex treats as escapes.
    $generateResponseFile = @'
import runpy
import shlex
import sys

split = shlex.split
shlex.split = lambda line: split(line.replace('\\', '/'))
runpy.run_path(sys.argv.pop(1), run_name='__main__')
'@
    Invoke-CheckedNative 'python' @('-c', $generateResponseFile, 'scripts/gen_backend_rsp.py', $BuildDir)
    $linkArgs = @(foreach ($entry in (Get-Content -LiteralPath (Join-Path $BuildDir 'keel_backend_libs.rsp'))) {
        if ($entry.Length -gt 0) {
            "--link-lib=$entry"
        }
    })

    Write-Host '[1/5] Stage-0 (C++) -> Stage-1 (Pure Keel)'
    Invoke-CheckedNative $stage0 (@('build', $compilerSource, '-o', $stage1) + $linkArgs)

    Write-Host '[2/5] Functional check: Stage-1 -> examples/hello.keel'
    Assert-Hello $stage1 $hello1 'Stage-1'

    Write-Host '[3/5] Stage-1 -> Stage-2 (self-hosting)'
    Invoke-CheckedNative $stage1 @('build', $compilerSource, '-o', $stage2,
        "--emit-kir=$kir2", "--keep-obj=$obj2", '--self-link')

    Write-Host '[4/5] Stage-2 -> Stage-3 (fixed point)'
    Invoke-CheckedNative $stage2 @('build', $compilerSource, '-o', $stage3,
        "--emit-kir=$kir3", "--keep-obj=$obj3", '--self-link')

    Write-Host '[5/5] Fixed-Point SHA-256 and byte-for-byte verification'
    Assert-FixedPoint $kir2 $kir3
    Assert-FixedPoint $obj2 $obj3
    Assert-Hello $stage3 $hello3 'Stage-3'
}
finally {
    Pop-Location
    foreach ($program in @($hello1, $hello3)) {
        if (Test-Path -LiteralPath $program -PathType Leaf) {
            Remove-Item -LiteralPath $program -Force
        }
    }
}

Write-Host 'Bootstrap fixed point verified: stage2.kir == stage3.kir and stage2.o == stage3.o!'
