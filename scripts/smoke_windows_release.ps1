#Requires -Version 7.0
<#
.SYNOPSIS
Smoke tests a published Kova Windows x64 release on a Windows host.

.DESCRIPTION
Downloads a versioned kova-v<Version>-windows-x86_64.zip archive and its
SHA256SUMS.txt, verifies the archive digest, extracts the SDK, then compiles,
executes, and unit-tests a small Kova program natively. The script writes a
JSON receipt to smoke-summary.json in -WorkDir and emits the same JSON object
to stdout.

.PARAMETER Version
Release version with or without a leading v, for example 0.4.3 or v0.4.3.

.PARAMETER WorkDir
Dedicated working directory for downloads, the extracted SDK, smoke sources,
and the JSON receipt.

.PARAMETER ExpectedSha256
Optional independently pinned lowercase SHA-256 digest. When supplied, it must
agree with the digest recorded in SHA256SUMS.txt.
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory)]
    [string] $Version,

    [Parameter(Mandatory)]
    [string] $WorkDir,

    [string] $ExpectedSha256
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'

$script:Checks = [System.Collections.Generic.List[object]]::new()
$runWatch = [System.Diagnostics.Stopwatch]::StartNew()
$startedAt = [DateTimeOffset]::UtcNow.ToString('o', [Globalization.CultureInfo]::InvariantCulture)
$exitCode = 0
$receiptPath = $null
$extractDir = $null
$archivePath = $null
$checksumPath = $null

$summary = [ordered]@{
    schema_version = 1
    status = 'running'
    started_at_utc = $startedAt
    finished_at_utc = $null
    duration_ms = $null
    host = [ordered]@{
        machine_name = [Environment]::MachineName
        os_version = [Environment]::OSVersion.VersionString
        architecture = [System.Runtime.InteropServices.RuntimeInformation]::OSArchitecture.ToString()
        processor_architecture = $env:PROCESSOR_ARCHITECTURE
        logical_processors = [Environment]::ProcessorCount
        powershell_version = $PSVersionTable.PSVersion.ToString()
    }
    release = [ordered]@{
        repository = 'kova-pl/kova'
        tag = $null
        platform = 'windows-x86_64'
        base_url = $null
        archive_name = $null
        checksum_asset = 'SHA256SUMS.txt'
        expected_sha256 = $null
        checksum_record_sha256 = $null
        archive_sha256 = $null
        sha256_verified = $false
    }
    paths = [ordered]@{
        work_dir = $WorkDir
        archive = $null
        checksums = $null
        sdk = $null
        compiler = $null
        root_compiler = $null
        smoke_dir = $null
        hello_source = $null
        hello_executable = $null
        unit_test_source = $null
        receipt = $null
    }
    version = [ordered]@{
        command = $null
        compiler_version = $null
        release_tag_matches_compiler_version = $null
        release_tag_match_note = 'informational: release tags and compiler train versions may differ'
    }
    hello = [ordered]@{
        source = $null
        expected_stdout = 'Hello from Kova on Windows'
        build = $null
        executable = $null
        run = $null
        stdout_matched = $false
    }
    unit_test = [ordered]@{
        source = $null
        expected_marker = '[PASS] addition works'
        command = $null
        marker_matched = $false
    }
    checks = @()
    error = $null
}

function Add-SmokeCheck {
    param(
        [string] $Name,
        [bool] $Passed,
        [double] $DurationMilliseconds,
        [AllowNull()]
        [string] $Detail = ''
    )

    $script:Checks.Add([ordered]@{
        name = $Name
        status = if ($Passed) { 'passed' } else { 'failed' }
        duration_ms = [Math]::Round($DurationMilliseconds, 3)
        detail = $Detail
    })
}

function Write-Utf8File {
    param(
        [string] $Path,
        [string] $Text
    )

    $parent = Split-Path -Parent $Path
    [IO.Directory]::CreateDirectory($parent) | Out-Null
    [IO.File]::WriteAllText($Path, $Text, [Text.UTF8Encoding]::new($false))
}

function Receive-RemoteAsset {
    param(
        [string] $Uri,
        [string] $Destination
    )

    $partial = "$Destination.part"
    $lastError = $null
    for ($attempt = 1; $attempt -le 3; $attempt++) {
        try {
            Remove-Item -LiteralPath $partial -Force -ErrorAction SilentlyContinue
            Invoke-WebRequest -Uri $Uri -OutFile $partial -UseBasicParsing `
                -MaximumRedirection 10 -TimeoutSec 600
            Move-Item -LiteralPath $partial -Destination $Destination -Force
            return
        }
        catch {
            $lastError = $_
            Remove-Item -LiteralPath $partial -Force -ErrorAction SilentlyContinue
            if ($attempt -lt 3) {
                Start-Sleep -Seconds (2 * $attempt)
            }
        }
    }
    throw "Failed to download '$Uri': $($lastError.Exception.Message)"
}

function Invoke-NativeCapture {
    param(
        [string] $FilePath,
        [string[]] $Arguments,
        [string] $WorkingDirectory = '',
        [int] $TimeoutSeconds = 600
    )

    $watch = [System.Diagnostics.Stopwatch]::StartNew()
    $startInfo = [System.Diagnostics.ProcessStartInfo]::new()
    $startInfo.FileName = $FilePath
    foreach ($argument in $Arguments) {
        [void] $startInfo.ArgumentList.Add($argument)
    }
    if ($WorkingDirectory) {
        $startInfo.WorkingDirectory = $WorkingDirectory
    }
    $startInfo.UseShellExecute = $false
    $startInfo.RedirectStandardOutput = $true
    $startInfo.RedirectStandardError = $true
    $startInfo.StandardOutputEncoding = [Text.UTF8Encoding]::new($false)
    $startInfo.StandardErrorEncoding = [Text.UTF8Encoding]::new($false)
    $startInfo.CreateNoWindow = $true

    $process = [System.Diagnostics.Process]::new()
    $process.StartInfo = $startInfo
    try {
        if (-not $process.Start()) {
            throw "Could not start '$FilePath'."
        }
        $stdoutTask = $process.StandardOutput.ReadToEndAsync()
        $stderrTask = $process.StandardError.ReadToEndAsync()
        $timedOut = -not $process.WaitForExit($TimeoutSeconds * 1000)
        if ($timedOut) {
            try {
                $process.Kill($true)
            }
            catch {
                $process.Kill()
            }
            $process.WaitForExit()
        }
        $stdout = $stdoutTask.GetAwaiter().GetResult()
        $stderr = $stderrTask.GetAwaiter().GetResult()
        $processExitCode = if ($timedOut) { 124 } else { $process.ExitCode }
        $watch.Stop()
        return [ordered]@{
            command = @($FilePath) + @($Arguments)
            working_directory = $WorkingDirectory
            exit_code = $processExitCode
            timed_out = $timedOut
            duration_ms = [Math]::Round($watch.Elapsed.TotalMilliseconds, 3)
            stdout = $stdout
            stderr = $stderr
        }
    }
    finally {
        $process.Dispose()
    }
}

function Complete-CommandCheck {
    param(
        [string] $Name,
        [System.Collections.Specialized.OrderedDictionary] $Result
    )

    $passed = -not $Result.timed_out -and $Result.exit_code -eq 0
    Add-SmokeCheck -Name $Name -Passed $passed -DurationMilliseconds $Result.duration_ms
    if (-not $passed) {
        $stderr = ([string] $Result.stderr).Trim()
        $detail = if ($Result.timed_out) { 'command timed out' } else { "exit code $($Result.exit_code)" }
        if ($stderr) {
            $detail = "$detail; stderr: $stderr"
        }
        throw "'$($Result.command[0])' failed: $detail"
    }
}

try {
    $Version = $Version.Trim()
    if ($Version.StartsWith('v', [StringComparison]::Ordinal)) {
        $Version = $Version.Substring(1)
    }
    if ($Version -cnotmatch '\A(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)(-[0-9A-Za-z.-]+)?\z') {
        throw "Invalid release version '$Version'."
    }
    $releaseTag = "v$Version"

    $ExpectedSha256 = if ($null -eq $ExpectedSha256) { '' } else { $ExpectedSha256.Trim() }
    if ($ExpectedSha256 -and $ExpectedSha256 -cnotmatch '\A[0-9a-f]{64}\z') {
        throw '-ExpectedSha256 must be exactly 64 lowercase hexadecimal characters.'
    }

    if ([Environment]::OSVersion.Platform -ne [PlatformID]::Win32NT) {
        throw 'This smoke test must run on a Windows host.'
    }
    if ([System.Runtime.InteropServices.RuntimeInformation]::OSArchitecture -ne
        [System.Runtime.InteropServices.Architecture]::X64) {
        throw 'This smoke test requires an x64 Windows host.'
    }

    $WorkDir = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($WorkDir)
    $receiptPath = Join-Path $WorkDir 'smoke-summary.json'
    $packageName = "kova-$releaseTag-windows-x86_64"
    $archiveName = "$packageName.zip"
    $baseUrl = "https://github.com/kova-pl/kova/releases/download/$releaseTag"
    $checksumUrl = "$baseUrl/SHA256SUMS.txt"
    $archiveUrl = "$baseUrl/$archiveName"
    $checksumPath = Join-Path $WorkDir 'SHA256SUMS.txt'
    $archivePath = Join-Path $WorkDir $archiveName
    $sdkRoot = Join-Path $WorkDir $packageName
    $smokeDir = Join-Path $WorkDir 'smoke'

    $summary.release.tag = $releaseTag
    $summary.release.base_url = $baseUrl
    $summary.release.archive_name = $archiveName
    $summary.release.expected_sha256 = if ($ExpectedSha256) { $ExpectedSha256 } else { $null }
    $summary.paths.work_dir = $WorkDir
    $summary.paths.archive = $archivePath
    $summary.paths.checksums = $checksumPath
    $summary.paths.sdk = $sdkRoot
    $summary.paths.smoke_dir = $smokeDir
    $summary.paths.receipt = $receiptPath

    $watch = [System.Diagnostics.Stopwatch]::StartNew()
    New-Item -ItemType Directory -Path $WorkDir -Force | Out-Null
    $watch.Stop()
    Add-SmokeCheck -Name 'prepare-work-directory' -Passed $true `
        -DurationMilliseconds $watch.Elapsed.TotalMilliseconds -Detail $WorkDir

    $watch = [System.Diagnostics.Stopwatch]::StartNew()
    Receive-RemoteAsset -Uri $checksumUrl -Destination $checksumPath
    $watch.Stop()
    Add-SmokeCheck -Name 'download-sha256sums' -Passed $true `
        -DurationMilliseconds $watch.Elapsed.TotalMilliseconds -Detail $checksumUrl

    $watch = [System.Diagnostics.Stopwatch]::StartNew()
    $records = [System.Collections.Generic.Dictionary[string, string]]::new(
        [StringComparer]::Ordinal)
    $lineNumber = 0
    foreach ($line in [IO.File]::ReadAllLines($checksumPath)) {
        $lineNumber++
        if ($line -cnotmatch '\A([0-9a-f]{64})  ([A-Za-z0-9._+-]+)\z') {
            throw "Malformed SHA256SUMS.txt record on line $lineNumber."
        }
        $name = $Matches[2]
        if ($records.ContainsKey($name)) {
            throw "Duplicate SHA256SUMS.txt record for '$name'."
        }
        $records.Add($name, $Matches[1])
    }
    if ($lineNumber -eq 0) {
        throw 'SHA256SUMS.txt is empty.'
    }
    if (-not $records.ContainsKey($archiveName)) {
        throw "SHA256SUMS.txt does not contain '$archiveName'."
    }
    $checksumRecord = $records[$archiveName]
    if ($ExpectedSha256 -and $checksumRecord -cne $ExpectedSha256) {
        throw "SHA256SUMS.txt digest '$checksumRecord' does not match -ExpectedSha256 '$ExpectedSha256'."
    }
    $summary.release.checksum_record_sha256 = $checksumRecord
    $watch.Stop()
    Add-SmokeCheck -Name 'verify-sha256sums' -Passed $true `
        -DurationMilliseconds $watch.Elapsed.TotalMilliseconds `
        -Detail "$lineNumber records; selected $archiveName"

    $watch = [System.Diagnostics.Stopwatch]::StartNew()
    Receive-RemoteAsset -Uri $archiveUrl -Destination $archivePath
    $watch.Stop()
    Add-SmokeCheck -Name 'download-archive' -Passed $true `
        -DurationMilliseconds $watch.Elapsed.TotalMilliseconds -Detail $archiveUrl

    $watch = [System.Diagnostics.Stopwatch]::StartNew()
    $actualDigest = (Get-FileHash -LiteralPath $archivePath -Algorithm SHA256).Hash.ToLowerInvariant()
    $summary.release.archive_sha256 = $actualDigest
    if ($actualDigest -cne $checksumRecord) {
        $watch.Stop()
        Add-SmokeCheck -Name 'verify-archive-sha256' -Passed $false `
            -DurationMilliseconds $watch.Elapsed.TotalMilliseconds `
            -Detail "expected $checksumRecord, got $actualDigest"
        throw "SHA-256 mismatch for '$archiveName'."
    }
    if ($ExpectedSha256 -and $actualDigest -cne $ExpectedSha256) {
        $watch.Stop()
        Add-SmokeCheck -Name 'verify-archive-sha256' -Passed $false `
            -DurationMilliseconds $watch.Elapsed.TotalMilliseconds `
            -Detail "expected $ExpectedSha256, got $actualDigest"
        throw "SHA-256 mismatch against -ExpectedSha256 for '$archiveName'."
    }
    $summary.release.sha256_verified = $true
    $watch.Stop()
    Add-SmokeCheck -Name 'verify-archive-sha256' -Passed $true `
        -DurationMilliseconds $watch.Elapsed.TotalMilliseconds -Detail $actualDigest

    $watch = [System.Diagnostics.Stopwatch]::StartNew()
    $extractDir = Join-Path $WorkDir ('.smoke-extract-' + [guid]::NewGuid().ToString('N'))
    New-Item -ItemType Directory -Path $extractDir | Out-Null
    Expand-Archive -LiteralPath $archivePath -DestinationPath $extractDir -ErrorAction Stop
    # Compress-Archive stores the SDK directory and its root-level runtime
    # libraries as sibling entries, so gather only known package members.
    $stagedSdk = Join-Path $extractDir $packageName
    $stagedSdkEntry = Get-Item -LiteralPath $stagedSdk -Force -ErrorAction SilentlyContinue
    if (-not $stagedSdkEntry -or -not $stagedSdkEntry.PSIsContainer -or
        $stagedSdkEntry.Attributes -band [IO.FileAttributes]::ReparsePoint) {
        throw "Archive is missing the '$packageName' SDK directory."
    }
    if (Test-Path -LiteralPath $sdkRoot) {
        Remove-Item -LiteralPath $sdkRoot -Recurse -Force
    }
    Move-Item -LiteralPath $stagedSdk -Destination $sdkRoot
    $relocatedRootFiles = [System.Collections.Generic.List[string]]::new()
    foreach ($item in Get-ChildItem -LiteralPath $extractDir -File -Force) {
        if ($item.Name -ceq 'kova.exe' -or
            $item.Name -cmatch '\Alib(?:keel|kova)[A-Za-z0-9_.-]*\.a\z' -or
            $item.Name -in @('LICENSE', 'LICENSE-APACHE', 'LICENSE-MIT', 'README.md')) {
            Move-Item -LiteralPath $item.FullName -Destination (Join-Path $sdkRoot $item.Name)
            $relocatedRootFiles.Add($item.Name)
        }
    }
    $watch.Stop()
    Add-SmokeCheck -Name 'extract-archive' -Passed $true `
        -DurationMilliseconds $watch.Elapsed.TotalMilliseconds `
        -Detail "$sdkRoot; relocated $($relocatedRootFiles.Count) archive-root files"

    $watch = [System.Diagnostics.Stopwatch]::StartNew()
    $rootCompiler = Join-Path $sdkRoot 'kova.exe'
    $compiler = Join-Path $sdkRoot 'bin/kova.exe'
    $requiredFiles = @(
        'kova.exe',
        'bin/kova.exe',
        'bin/keelc.exe',
        'lib/libkeel_rt.a',
        'lib/libkeel_crypto_rt.a',
        'lib/libkeel_rt_compact.a',
        'lib/libkeel_rt_obs_stub.a'
    )
    foreach ($relative in $requiredFiles) {
        $path = Join-Path $sdkRoot $relative
        $entry = Get-Item -LiteralPath $path -Force -ErrorAction SilentlyContinue
        if (-not $entry -or $entry.PSIsContainer -or
            $entry.Attributes -band [IO.FileAttributes]::ReparsePoint) {
            throw "Extracted SDK is missing regular file '$relative'."
        }
    }
    foreach ($relative in @('std', 'include')) {
        $path = Join-Path $sdkRoot $relative
        $entry = Get-Item -LiteralPath $path -Force -ErrorAction SilentlyContinue
        if (-not $entry -or -not $entry.PSIsContainer -or
            $entry.Attributes -band [IO.FileAttributes]::ReparsePoint) {
            throw "Extracted SDK is missing directory '$relative'."
        }
    }
    $compilerHash = (Get-FileHash -LiteralPath $compiler -Algorithm SHA256).Hash
    $rootCompilerHash = (Get-FileHash -LiteralPath $rootCompiler -Algorithm SHA256).Hash
    if ($compilerHash -cne $rootCompilerHash) {
        throw 'Root kova.exe and bin/kova.exe are not byte-identical.'
    }
    $summary.paths.compiler = $compiler
    $summary.paths.root_compiler = $rootCompiler
    $watch.Stop()
    Add-SmokeCheck -Name 'verify-package-layout' -Passed $true `
        -DurationMilliseconds $watch.Elapsed.TotalMilliseconds `
        -Detail 'required Windows payload is present; root and bin compilers match'

    $watch = [System.Diagnostics.Stopwatch]::StartNew()
    $helloSource = Join-Path $smokeDir 'hello.keel'
    $helloExecutable = Join-Path $smokeDir 'hello.exe'
    $unitTestSource = Join-Path $smokeDir 'tests/unit_test.keel'
    $summary.paths.hello_source = $helloSource
    $summary.paths.hello_executable = $helloExecutable
    $summary.paths.unit_test_source = $unitTestSource
    if (Test-Path -LiteralPath $smokeDir) {
        Remove-Item -LiteralPath $smokeDir -Recurse -Force
    }
    New-Item -ItemType Directory -Path $smokeDir, (Join-Path $smokeDir 'tests') -Force | Out-Null
    $helloText = @"
package smoke

fn main() -> i64 {
    println("$($summary.hello.expected_stdout)")
    return 0
}
"@ + [Environment]::NewLine
    $unitTestText = @'
package smoke

@test("addition works")
fn addition_works() -> void {
    assert_eq(1 + 1, 2)
}
'@ + [Environment]::NewLine
    Write-Utf8File -Path $helloSource -Text $helloText
    Write-Utf8File -Path $unitTestSource -Text $unitTestText
    $summary.hello.source = $helloSource
    $summary.unit_test.source = $unitTestSource
    $watch.Stop()
    Add-SmokeCheck -Name 'write-smoke-sources' -Passed $true `
        -DurationMilliseconds $watch.Elapsed.TotalMilliseconds -Detail $smokeDir

    $summary.version.command = Invoke-NativeCapture -FilePath $compiler `
        -Arguments @('--version') -WorkingDirectory $WorkDir
    Complete-CommandCheck -Name 'compiler-version-command' -Result $summary.version.command

    $versionLine = ([string] $summary.version.command.stdout).Trim()
    if ($versionLine -cnotmatch '\A(kova) ([0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.-]+)?) \((stage1 self-hosted)\)\z') {
        Add-SmokeCheck -Name 'compiler-version-format' -Passed $false `
            -DurationMilliseconds 0 -Detail $versionLine
        throw "Unexpected --version output: '$versionLine'."
    }
    $summary.version.compiler_version = $Matches[2]
    $summary.version.release_tag_matches_compiler_version = $Matches[2] -ceq $Version
    Add-SmokeCheck -Name 'compiler-version-format' -Passed $true `
        -DurationMilliseconds 0 -Detail $versionLine

    $summary.hello.build = Invoke-NativeCapture -FilePath $compiler `
        -Arguments @('build', 'hello.keel', '-O0', '-o', 'hello.exe') `
        -WorkingDirectory $smokeDir
    Complete-CommandCheck -Name 'hello-build-command' -Result $summary.hello.build

    $helloEntry = Get-Item -LiteralPath $helloExecutable -Force -ErrorAction SilentlyContinue
    if (-not $helloEntry -or $helloEntry.PSIsContainer -or $helloEntry.Length -eq 0) {
        Add-SmokeCheck -Name 'hello-build-artifact' -Passed $false `
            -DurationMilliseconds 0 -Detail $helloExecutable
        throw "Compiled executable '$helloExecutable' is missing or empty."
    }
    $summary.hello.executable = [ordered]@{
        path = $helloExecutable
        bytes = $helloEntry.Length
        sha256 = (Get-FileHash -LiteralPath $helloExecutable -Algorithm SHA256).Hash.ToLowerInvariant()
    }
    Add-SmokeCheck -Name 'hello-build-artifact' -Passed $true `
        -DurationMilliseconds 0 -Detail "$($helloEntry.Length) bytes"

    $summary.hello.run = Invoke-NativeCapture -FilePath $helloExecutable `
        -Arguments @() -WorkingDirectory $smokeDir
    Complete-CommandCheck -Name 'hello-run-command' -Result $summary.hello.run

    $helloOutput = ([string] $summary.hello.run.stdout).TrimEnd("`r", "`n")
    if ($helloOutput -cne $summary.hello.expected_stdout) {
        Add-SmokeCheck -Name 'hello-output' -Passed $false `
            -DurationMilliseconds 0 -Detail $helloOutput
        throw "Unexpected hello executable output: '$helloOutput'."
    }
    $summary.hello.stdout_matched = $true
    Add-SmokeCheck -Name 'hello-output' -Passed $true `
        -DurationMilliseconds 0 -Detail $helloOutput

    $summary.unit_test.command = Invoke-NativeCapture -FilePath $compiler `
        -Arguments @('test', 'tests/unit_test.keel') -WorkingDirectory $smokeDir
    Complete-CommandCheck -Name 'unit-test-command' -Result $summary.unit_test.command

    $testOutput = [string] $summary.unit_test.command.stdout
    if ($testOutput -cnotmatch '\[PASS\] addition works' -or $testOutput -cmatch '\[FAIL\]') {
        Add-SmokeCheck -Name 'unit-test-output' -Passed $false `
            -DurationMilliseconds 0 -Detail $testOutput
        throw "The unit test did not report the expected PASS marker: '$testOutput'."
    }
    $summary.unit_test.marker_matched = $true
    Add-SmokeCheck -Name 'unit-test-output' -Passed $true `
        -DurationMilliseconds 0 -Detail $summary.unit_test.expected_marker

    $summary.status = 'passed'
}
catch {
    $summary.status = 'failed'
    $summary.error = [ordered]@{
        message = $_.Exception.Message
        error_id = $_.FullyQualifiedErrorId
    }
    $exitCode = 1
}
finally {
    if ($extractDir -and (Test-Path -LiteralPath $extractDir)) {
        Remove-Item -LiteralPath $extractDir -Recurse -Force -ErrorAction SilentlyContinue
    }
    foreach ($partial in @("$archivePath.part", "$checksumPath.part")) {
        if ($partial -and (Test-Path -LiteralPath $partial)) {
            Remove-Item -LiteralPath $partial -Force -ErrorAction SilentlyContinue
        }
    }

    $runWatch.Stop()
    $summary.finished_at_utc = [DateTimeOffset]::UtcNow.ToString(
        'o', [Globalization.CultureInfo]::InvariantCulture)
    $summary.duration_ms = [Math]::Round($runWatch.Elapsed.TotalMilliseconds, 3)
    $summary.checks = @($script:Checks)
    $json = $summary | ConvertTo-Json -Depth 12

    if ($receiptPath) {
        try {
            Write-Utf8File -Path $receiptPath -Text ($json + [Environment]::NewLine)
        }
        catch {
            [Console]::Error.WriteLine("Could not write '$receiptPath': $($_.Exception.Message)")
        }
    }
    [Console]::Out.WriteLine($json)
}

exit $exitCode
