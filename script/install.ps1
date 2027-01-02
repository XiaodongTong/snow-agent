param(
    [string]$Version = '@SNOW_RELEASE_TAG@',
    [string]$InstallDir = (Join-Path $env:LOCALAPPDATA 'Programs\SnowAgent')
)

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
if ($Version -cnotmatch '^v[0-9]+\.[0-9]+\.[0-9]+$') {
    throw 'Specify a release tag such as v1.2.3.'
}

$architecture = $env:PROCESSOR_ARCHITEW6432
if (!$architecture) { $architecture = $env:PROCESSOR_ARCHITECTURE }
if ($architecture -ne 'AMD64') {
    throw "Snow has no Windows standalone bundle for $architecture. Windows x64 is required."
}

$prefix = [IO.Path]::GetFullPath($InstallDir)
$versions = Join-Path $prefix 'versions'
$bin = Join-Path $prefix 'bin'
$stage = Join-Path $prefix ('.install-' + [Guid]::NewGuid())
$null = [IO.Directory]::CreateDirectory($versions)
$null = [IO.Directory]::CreateDirectory($bin)
$null = [IO.Directory]::CreateDirectory($stage)

try {
    $stem = "snow-agent-$Version-windows-x86_64"
    $archive = "$stem.zip"
    $zipFile = Join-Path $stage $archive
    $checksums = Join-Path $stage 'SHA256SUMS.txt'
    $url = "https://github.com/snow-ai-labs/snow-agent/releases/download/$Version"
    Invoke-WebRequest -UseBasicParsing -Uri "$url/SHA256SUMS.txt" -OutFile $checksums
    Invoke-WebRequest -UseBasicParsing -Uri "$url/$archive" -OutFile $zipFile
    $rows = @([IO.File]::ReadAllLines($checksums) | ForEach-Object {
        $parts = $_.Trim() -split '\s+'
        if ($parts.Count -eq 2 -and $parts[1] -ceq $archive) { $parts[0] }
    })
    $sha256 = [Security.Cryptography.SHA256]::Create()
    $stream = [IO.File]::OpenRead($zipFile)
    try {
        $actual = [BitConverter]::ToString($sha256.ComputeHash($stream)).Replace('-', '').ToLowerInvariant()
    } finally {
        $stream.Dispose()
        $sha256.Dispose()
    }
    if ($rows.Count -ne 1 -or $rows[0] -cne $actual) {
        throw "SHA-256 verification failed for $archive."
    }

    if (!('System.IO.Compression.ZipFile' -as [type])) {
        Add-Type -AssemblyName System.IO.Compression.FileSystem
    }
    $unpacked = Join-Path $stage 'unpacked'
    [IO.Compression.ZipFile]::ExtractToDirectory($zipFile, $unpacked)
    $key = "$Version-$($actual.Substring(0, 20))"
    $installed = Join-Path $versions $key
    if (![IO.Directory]::Exists($installed)) {
        try {
            [IO.Directory]::Move((Join-Path $unpacked $stem), $installed)
        } catch [IO.IOException] {
            if (![IO.Directory]::Exists($installed)) { throw }
        }
    }
    $reported = & (Join-Path $installed 'snow.exe') --version
    if ($LASTEXITCODE -ne 0 -or $reported -cne "snow-agent $($Version.Substring(1))" -or
        ![IO.Directory]::Exists((Join-Path $installed '_internal'))) {
        throw 'The downloaded Snow installation could not be started.'
    }

    $launcher = @'
@echo off
setlocal DisableDelayedExpansion
set "snow_bundle="
set /p "snow_bundle="<"%~dp0..\current"
if not defined snow_bundle exit /b 1
"%~dp0..\versions\%snow_bundle%\snow.exe" %*
exit /b %errorlevel%
'@
    $stagedLauncher = Join-Path $stage 'snow.cmd'
    $launcher = ($launcher -replace '\r?\n', [Environment]::NewLine) + [Environment]::NewLine
    [IO.File]::WriteAllText($stagedLauncher, $launcher, [Text.Encoding]::ASCII)
    Copy-Item -LiteralPath $stagedLauncher -Destination (Join-Path $bin 'snow.cmd') -Force
    Copy-Item -LiteralPath $stagedLauncher -Destination (Join-Path $bin 'snow-agent.cmd') -Force

    $userPath = [Environment]::GetEnvironmentVariable('Path', 'User')
    if (($userPath -split ';') -notcontains $bin) {
        $userPath = (@($bin, $userPath) | Where-Object { $_ }) -join ';'
        [Environment]::SetEnvironmentVariable('Path', $userPath, 'User')
    }

    $stagedCurrent = Join-Path $stage 'current'
    $current = Join-Path $prefix 'current'
    [IO.File]::WriteAllText($stagedCurrent, "$key" + [Environment]::NewLine, [Text.Encoding]::ASCII)
    if ([IO.File]::Exists($current)) {
        [IO.File]::Replace($stagedCurrent, $current, (Join-Path $stage 'previous'))
    } else {
        [IO.File]::Move($stagedCurrent, $current)
    }
    if (($env:Path -split ';') -notcontains $bin) { $env:Path = "$bin;$env:Path" }
    Write-Output "Installed Snow $Version in $bin."
} finally {
    Remove-Item -LiteralPath $stage -Recurse -Force
}
