# Assemble (and optionally upload) the Steam Workshop item for SpireMentor.
#
# Output: workshop-workspace/, a workspace for Mega Crit's uploader
# (https://github.com/megacrit/sts2-mod-uploader):
#
#   content/          what Steam ships: SpireMentor.dll, SpireMentor.json,
#                     SpireMentor.conf.template, SimAdvisor/ (packaged advisor).
#                     The game reads it recursively from the Workshop folder.
#   workshop.json     packaging/workshop/workshop.json + description.bbcode
#                     + -ChangeNote / -Visibility
#   image.png         packaging/workshop/image.png if present, else the web
#                     app icon (Steam caps it at 1 MB)
#   mod_id.txt        the Workshop item id, kept in packaging/workshop/ so every
#                     release updates the same item instead of creating a new one
#   uploaded_content.txt  the hash of the files last uploaded (uploader 0.3.0),
#                     kept next to mod_id.txt: `status` asks Mega Crit's
#                     review service about that upload
#
# BaseLib is NOT bundled: workshop.json lists Alchyr's Workshop item
# (3737335127) as a required item, so Steam installs it alongside.
#
# The staging itself is package.ps1 -NoZip (same build, same advisor checks).
#
#   ./workshop.ps1                          # assemble only, inspect the workspace
#   ./workshop.ps1 -Upload -ChangeNote "…"  # assemble + upload
#   ./workshop.ps1 -Status                  # was the last upload approved, and
#                                             which rule did it break if not
#                                             (https://megacrit.com/sts2-mod-rules/);
#                                             builds nothing
#   ./workshop.ps1 -Beta -Upload …          # the separate beta item
#                                             (packaging/workshop-beta/: its own
#                                             title, description and mod_id.txt,
#                                             the regular image)
#
# -Upload needs Steam running, logged in as the item's owner, and the uploader
# (0.3.0 or later for -Status): -Uploader <path to ModUploader.exe> or
# $env:STS2_MOD_UPLOADER.
param(
    # Rebuild the advisor exe first (passed through to package.ps1).
    [switch]$BuildAdvisor,
    # Run ModUploader.exe on the assembled workspace.
    [switch]$Upload,
    # Ask the review service about the last upload of this item (no build).
    [switch]$Status,
    [string]$Uploader = $env:STS2_MOD_UPLOADER,
    # Shown to subscribers on the item's change notes tab.
    [string]$ChangeNote = "",
    # Omitted: a first upload is private, later uploads keep what the item has
    # (set on the Workshop page or here), so a re-upload never hides a public item.
    [ValidateSet("private", "unlisted", "friends_only", "public")]
    [string]$Visibility,
    # The beta item (packaging/workshop-beta/) instead of the regular one.
    [switch]$Beta
)
$ErrorActionPreference = "Stop"
$bridge = $PSScriptRoot
$repo = Split-Path -Parent $bridge
$regular = Join-Path $bridge "packaging/workshop"
$source = if ($Beta) { Join-Path $bridge "packaging/workshop-beta" } else { $regular }
$workspace = Join-Path $bridge "workshop-workspace"
$modIdFile = Join-Path $source "mod_id.txt"
$uploadedFile = Join-Path $source "uploaded_content.txt"

if (($Upload -or $Status) -and -not ($Uploader -and (Test-Path $Uploader))) {
    throw "ModUploader.exe not found ('$Uploader') -- download it from " +
          "https://github.com/megacrit/sts2-mod-uploader/releases and pass -Uploader " +
          "or set STS2_MOD_UPLOADER."
}

# Runs the uploader from its own folder, as its README says: Steamworks looks
# for steam_appid.txt in the working directory, and the log lands there too.
function Invoke-Uploader([string[]]$UploaderArgs) {
    $exe = (Resolve-Path $Uploader).Path
    Push-Location (Split-Path -Parent $exe)
    try {
        # Out-Host: the function returns the exit code alone, not the output.
        & $exe @UploaderArgs | Out-Host
        return $LASTEXITCODE
    } finally {
        Pop-Location
    }
}

# --- status -------------------------------------------------------------------
# The review service files an upload under a hash of its files, so the status
# is looked up from a workspace that holds mod_id.txt and uploaded_content.txt
# and nothing else: no build, and the last assembled workspace stays as it is.
if ($Status) {
    if (-not ((Test-Path $modIdFile) -and (Test-Path $uploadedFile))) {
        throw "no $modIdFile and $uploadedFile -- nothing was uploaded with uploader 0.3.0 or later yet"
    }
    $statusWorkspace = Join-Path ([IO.Path]::GetTempPath()) "spire-mentor-workshop-status"
    if (Test-Path $statusWorkspace) { Remove-Item -Recurse -Force $statusWorkspace }
    New-Item -ItemType Directory -Path $statusWorkspace | Out-Null
    Copy-Item $modIdFile, $uploadedFile $statusWorkspace
    $code = Invoke-Uploader @("status", "-w", $statusWorkspace)
    Remove-Item -Recurse -Force $statusWorkspace
    exit $code
}

# --- build + stage (package.ps1 checks the DLL and the packaged advisor) ------
$packageArgs = @{ NoZip = $true }
if ($BuildAdvisor) { $packageArgs.BuildAdvisor = $true }
& (Join-Path $bridge "package.ps1") @packageArgs
$staged = Join-Path $bridge "staging/mods/SpireMentor"
if (-not (Test-Path (Join-Path $staged "SimAdvisor/SimAdvisor.exe"))) {
    throw "package.ps1 did not stage $staged\SimAdvisor\SimAdvisor.exe"
}

# --- workspace ----------------------------------------------------------------
if (Test-Path $workspace) { Remove-Item -Recurse -Force $workspace }
$content = New-Item -ItemType Directory -Path (Join-Path $workspace "content") -Force
Copy-Item -Recurse (Join-Path $staged "*") $content

$image = Join-Path $source "image.png"
if (-not (Test-Path $image)) { $image = Join-Path $regular "image.png" }
if (-not (Test-Path $image)) {
    $image = Join-Path $repo "sts2-pycli/web/public/icons/icon-512.png"
    Write-Warning "no packaging/workshop/image.png -- using the web app icon as the Workshop preview"
}
if ((Get-Item $image).Length -ge 1MB) { throw "$image is 1 MB or more; Steam rejects it" }
Copy-Item $image (Join-Path $workspace "image.png")

$config = Get-Content (Join-Path $source "workshop.json") -Raw | ConvertFrom-Json
# UTF-8 explicitly: Windows PowerShell 5.1 reads a BOM-less file as ANSI and
# turns every arrow into mojibake (3 chars, 6+ bytes). LF explicitly: a
# core.autocrlf checkout has CRLF, which adds a byte per line. This measures
# what tests/test_workshop_description.py measures, and what Steam is sent.
$description = (Get-Content (Join-Path $source "description.bbcode") -Raw -Encoding UTF8).Replace("`r`n", "`n").TrimEnd()
# Steam rejects a longer one at the very end of the upload (k_EResultInvalidParam),
# after the item is created and the content is sent.
$descriptionBytes = [Text.Encoding]::UTF8.GetByteCount($description)
if ($descriptionBytes -gt 8000) {
    throw "$source\description.bbcode is $descriptionBytes bytes; Steam caps a description at 8000"
}
$config | Add-Member description $description
$version = (Get-Content (Join-Path $bridge "SpireMentor.json") | ConvertFrom-Json).version
$config | Add-Member changeNote $(if ($ChangeNote) { "v${version}: $ChangeNote" } else { "v$version" })
if ($Visibility) {
    $config | Add-Member visibility $Visibility
} elseif (-not (Test-Path $modIdFile)) {
    $config | Add-Member visibility "private"
}
# The uploader parses with System.Text.Json: write UTF-8 without a BOM.
[IO.File]::WriteAllText((Join-Path $workspace "workshop.json"),
    ($config | ConvertTo-Json -Depth 5), [Text.UTF8Encoding]::new($false))

if (Test-Path $modIdFile) { Copy-Item $modIdFile $workspace }

$sizeMB = [math]::Round((Get-ChildItem $content -Recurse | Measure-Object Length -Sum).Sum / 1MB)
Write-Host "OK: $workspace (content $sizeMB MB, v$version)"
if (-not $Upload) { return }

# --- upload -------------------------------------------------------------------
if ((Invoke-Uploader @("upload", "-w", $workspace)) -ne 0) {
    throw "upload failed -- see mod-uploader.log next to $Uploader"
}
# A first upload creates the item and writes its id into the workspace; keep
# it in packaging/ (committed) so the next release updates the same item.
$newId = Join-Path $workspace "mod_id.txt"
if ((Test-Path $newId) -and -not (Test-Path $modIdFile)) {
    Copy-Item $newId $modIdFile
    Write-Host "New Workshop item $((Get-Content $newId).Trim()) -- commit packaging/workshop/mod_id.txt"
}
# The uploader (0.3.0) writes the hash of what it sent; the workspace is
# rebuilt on every run, so keep it with the item for -Status. Commit it.
$newUploaded = Join-Path $workspace "uploaded_content.txt"
if (Test-Path $newUploaded) {
    Copy-Item $newUploaded $uploadedFile -Force
    Write-Host "Uploaded. Mega Crit reviews every upload before players get it: ./workshop.ps1 $(if ($Beta) { '-Beta ' })-Status"
} else {
    Write-Warning "the uploader wrote no uploaded_content.txt -- update it to 0.3.0 or later for -Status"
}
