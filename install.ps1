# PowerShell 5.1 and newer. Run the installer from the ZERO release assets.
[CmdletBinding()]
param([string]$Version, [string]$Bin, [string]$Dir)
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$architecture = if ($env:PROCESSOR_ARCHITEW6432) { $env:PROCESSOR_ARCHITEW6432 } else { $env:PROCESSOR_ARCHITECTURE }
if ($architecture -ne 'AMD64') { throw "ZERO requires x86_64 Windows. Found $architecture." }
$source = if ($env:ZERO_RELEASES_URL) { $env:ZERO_RELEASES_URL.TrimEnd('/') } else { 'https://github.com/jody0731/zero' }
$modulus = '@ZERO_PUBLISHER_MODULUS@'
if ($modulus.StartsWith('@')) { throw 'Use install.ps1 from the release assets. This template has no publisher key.' }
$web = New-Object Net.WebClient
$work = Join-Path ([IO.Path]::GetTempPath()) ("zero-" + [guid]::NewGuid().ToString('N'))
$null = New-Item -ItemType Directory -Path $work
try {
    if (!$Version) {
        $request = [Net.WebRequest]::Create("$source/releases/latest")
        $response = $request.GetResponse()
        try { $Version = $response.ResponseUri.AbsolutePath -replace '^.*/releases/tag/v','' }
        finally { $response.Dispose() }
    }
    if ($Version -cnotmatch '\A(0|[1-9][0-9]{0,8})(\.(0|[1-9][0-9]{0,8})){2,3}\z') { throw 'Invalid release version.' }
    $url = "$source/releases/download/v$Version"
    $name = "zero-$Version-x86_64-windows"
    $manifest = $web.DownloadData("$url/$name.manifest")
    $signature = $web.DownloadData("$url/$name.manifest.sig")
    $parameters = New-Object Security.Cryptography.RSAParameters
    $parameters.Modulus = [Convert]::FromBase64String($modulus)
    $parameters.Exponent = [byte[]]@(1,0,1)
    $rsa = [Security.Cryptography.RSA]::Create()
    try {
        $rsa.ImportParameters($parameters)
        $ok = $rsa.VerifyData($manifest, $signature, [Security.Cryptography.HashAlgorithmName]::SHA256,
                             [Security.Cryptography.RSASignaturePadding]::Pkcs1)
        if (!$ok) { throw 'Invalid release manifest signature.' }
    } finally { $rsa.Dispose() }
    $lines = [Text.Encoding]::ASCII.GetString($manifest).Split([char]10)
    if ($lines[0] -cne "ZERO $Version x86_64-windows") { throw 'Wrong release or platform.' }
    $archive = Join-Path $work "$name.tar.gz"
    $web.DownloadFile("$url/$name.tar.gz", $archive)
    $sha = (Get-FileHash -Algorithm SHA256 -LiteralPath $archive).Hash.ToLowerInvariant()
    $actual = "$sha  $name.tar.gz"
    if ($lines -cnotcontains $actual -or $web.DownloadString("$url/$name.tar.gz.sha256") -cne "$actual`n") {
        throw 'Archive differs from the signed release manifest.'
    }
    & tar.exe -xzf $archive -C $work
    if ($LASTEXITCODE) { throw 'Could not extract the release.' }
    $options = @('install')
    if ($Bin) { $options += @('--bin', $Bin) }
    if ($Dir) { $options += @('--dir', $Dir) }
    & (Join-Path $work "zero-$Version\bin\zero.exe") @options
    if ($LASTEXITCODE) { throw 'Could not install ZERO.' }
} finally {
    $web.Dispose()
    Remove-Item -LiteralPath $work -Recurse -Force
}
