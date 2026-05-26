$ErrorActionPreference = "Stop"

$root = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$dist = Join-Path $root "dist"
$staging = Join-Path $dist "aviabz-parser"
$archive = Join-Path $dist "aviabz-parser.zip"

if (Test-Path $staging) {
    Remove-Item -LiteralPath $staging -Recurse -Force
}
New-Item -ItemType Directory -Path $staging -Force | Out-Null

$excludedDirNames = @(
    ".git",
    ".venv",
    "__pycache__",
    "generated",
    "dist",
    ".docx_inspect"
)

$excludedFilePatterns = @(
    ".env",
    "*.pyc",
    "*.pyo",
    "*.sqlite3",
    "*.sqlite3-*",
    ".DS_Store"
)

Get-ChildItem -LiteralPath $root -Recurse -Force -File | ForEach-Object {
    $relative = $_.FullName.Substring($root.Length).TrimStart("\", "/")
    $segments = $relative -split "[\\/]+"

    foreach ($dirName in $excludedDirNames) {
        if ($segments -contains $dirName) {
            return
        }
    }

    foreach ($pattern in $excludedFilePatterns) {
        if ($_.Name -like $pattern) {
            return
        }
    }

    $target = Join-Path $staging $relative
    $targetDir = Split-Path -Parent $target
    New-Item -ItemType Directory -Path $targetDir -Force | Out-Null
    Copy-Item -LiteralPath $_.FullName -Destination $target -Force
}

New-Item -ItemType Directory -Path (Join-Path $staging "data") -Force | Out-Null
New-Item -ItemType Directory -Path (Join-Path $staging "generated") -Force | Out-Null

if (Test-Path $archive) {
    Remove-Item -LiteralPath $archive -Force
}
Compress-Archive -Path (Join-Path $staging "*") -DestinationPath $archive -Force

Write-Host "Archive created: $archive"
