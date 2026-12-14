param(
    [string]$EditorDir = "",
    [switch]$Uninstall
)

$ErrorActionPreference = "Stop"

$ScriptRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$SourcePlugin = Join-Path $ScriptRoot "editor_plugin\MC_MCP_Bridge"
$AppJsonDir = Join-Path $env:LOCALAPPDATA "Netease\MCEditor"
$AppJsonPath = Join-Path $AppJsonDir "app.json"
$PluginName = "MC_MCP_Bridge"
$Utf8NoBom = New-Object System.Text.UTF8Encoding($false)

function Find-MCEditorDir {
    param([string]$Requested)
    if (-not [string]::IsNullOrWhiteSpace($Requested)) {
        return $Requested
    }
    if (-not [string]::IsNullOrWhiteSpace($env:MCSTUDIO_EDITOR_DIR)) {
        if (Test-Path (Join-Path $env:MCSTUDIO_EDITOR_DIR "MC_Editor.exe")) {
            return $env:MCSTUDIO_EDITOR_DIR
        }
    }
    foreach ($letter in [char[]]([int][char]'C'..[int][char]'Z')) {
        if (-not (Test-Path -LiteralPath "${letter}:\")) {
            continue
        }
        $cand = "${letter}:\MCStudioDownload\MCX64Editor"
        if (Test-Path -LiteralPath ([System.IO.Path]::Combine($cand, "MC_Editor.exe"))) {
            return $cand
        }
    }
    return "E:\MCStudioDownload\MCX64Editor"
}

function Update-AppJsonExtPlugins {
    param(
        [string]$Path,
        [ValidateSet("add", "remove")][string]$Mode
    )

    $data = $null
    if (Test-Path -LiteralPath $Path) {
        $raw = [System.IO.File]::ReadAllText($Path, [System.Text.Encoding]::UTF8)
        if (-not [string]::IsNullOrWhiteSpace($raw)) {
            try {
                $data = $raw | ConvertFrom-Json
            } catch {
                Write-Error "[ERROR] Refusing to overwrite unparseable app.json ($Path): $_"
            }
            if ($null -eq $data -or ($data -isnot [System.Management.Automation.PSCustomObject])) {
                Write-Error "[ERROR] Refusing to overwrite non-object app.json ($Path)"
            }
        }
    }
    if ($null -eq $data) {
        $data = New-Object PSObject
    }

    $extProp = $data.PSObject.Properties["ExtPlugins"]
    $items = New-Object System.Collections.ArrayList
    if ($null -ne $extProp -and $null -ne $extProp.Value) {
        if ($extProp.Value -is [string] -or $extProp.Value -isnot [System.Collections.IEnumerable]) {
            Write-Error "[ERROR] Refusing to overwrite app.json: 'ExtPlugins' is not an array."
        }
        foreach ($x in $extProp.Value) {
            [void]$items.Add([string]$x)
        }
    }

    $changed = $false
    if ($Mode -eq "add") {
        if (-not $items.Contains($PluginName)) {
            [void]$items.Add($PluginName)
            $changed = $true
        } elseif ($null -eq $extProp) {
            $changed = $true
        }
    } elseif ($Mode -eq "remove") {
        if ($items.Contains($PluginName)) {
            while ($items.Contains($PluginName)) {
                $items.Remove($PluginName)
            }
            $changed = $true
        }
    }

    if (-not $changed -and (Test-Path -LiteralPath $Path)) {
        Write-Host "[OK] app.json already up to date: $Path" -ForegroundColor Green
        return
    }

    # Always keep ExtPlugins as a JSON array even when 0 or 1 element
    [string[]]$arrVal = @($items.ToArray())
    if ($null -ne $extProp) {
        $data.ExtPlugins = $arrVal
    } else {
        $data | Add-Member -MemberType NoteProperty -Name "ExtPlugins" -Value $arrVal
    }

    $jsonText = ($data | ConvertTo-Json -Depth 32) + "`n"
    # Verify round-trip JSON validity before touching disk
    $null = $jsonText | ConvertFrom-Json

    $parentDir = Split-Path -Parent $Path
    if (-not (Test-Path -LiteralPath $parentDir)) {
        New-Item -ItemType Directory -Path $parentDir -Force | Out-Null
    }
    $tmpPath = "$Path.$PID.tmp"
    [System.IO.File]::WriteAllText($tmpPath, $jsonText, $Utf8NoBom)
    Move-Item -LiteralPath $tmpPath -Destination $Path -Force

    if ($Mode -eq "add") {
        Write-Host "[OK] Updated ExtPlugins auto-load in $Path" -ForegroundColor Green
    } else {
        Write-Host "[OK] Removed $PluginName from $Path" -ForegroundColor Green
    }
}

$EditorDir = Find-MCEditorDir -Requested $EditorDir
$ExtPluginsDir = Join-Path $EditorDir "ExtPlugins"
$TargetPlugin = Join-Path $ExtPluginsDir $PluginName
$StaleCorePlugin = Join-Path $EditorDir "Plugins\$PluginName"

if (-not (Test-Path (Join-Path $EditorDir "MC_Editor.exe"))) {
    Write-Error "MC_Editor.exe not found under '$EditorDir'. Pass -EditorDir <path> to specify your MCX64Editor folder."
}

if ($Uninstall) {
    $removed = $false
    if (Test-Path $TargetPlugin) {
        Remove-Item -Path $TargetPlugin -Recurse -Force
        Write-Host "[OK] Uninstalled $PluginName from $TargetPlugin" -ForegroundColor Green
        $removed = $true
    }
    if (Test-Path $StaleCorePlugin) {
        Remove-Item -Path $StaleCorePlugin -Recurse -Force
        Write-Host "[OK] Removed stale Plugins copy from $StaleCorePlugin" -ForegroundColor Green
        $removed = $true
    }
    Update-AppJsonExtPlugins -Path $AppJsonPath -Mode "remove"
    if (-not $removed) {
        Write-Host "[INFO] $PluginName is not installed." -ForegroundColor Yellow
    }
    exit 0
}

if (-not (Test-Path $SourcePlugin)) {
    Write-Error "Source plugin directory missing: $SourcePlugin"
}

# Remove any stale Plugins/MC_MCP_Bridge copy so ExtPlugins loader has zero name conflict
if (Test-Path $StaleCorePlugin) {
    Remove-Item -Path $StaleCorePlugin -Recurse -Force
    Write-Host "[INFO] Removed stale Plugins folder: $StaleCorePlugin" -ForegroundColor Yellow
}

if (-not (Test-Path $ExtPluginsDir)) {
    New-Item -ItemType Directory -Path $ExtPluginsDir -Force | Out-Null
}
if (Test-Path $TargetPlugin) {
    Remove-Item -Path $TargetPlugin -Recurse -Force
}
New-Item -ItemType Directory -Path $TargetPlugin -Force | Out-Null

Get-ChildItem -Path $SourcePlugin -Filter "*.py" | ForEach-Object {
    Copy-Item -Path $_.FullName -Destination (Join-Path $TargetPlugin $_.Name) -Force
}

# Write ExtPluginProperty saved property.json (UTF-8 WITHOUT BOM!) and register in %LOCALAPPDATA%\Netease\MCEditor\app.json
[System.IO.File]::WriteAllText((Join-Path $TargetPlugin "property.json"), '{"auto": true}' + "`n", $Utf8NoBom)
Update-AppJsonExtPlugins -Path $AppJsonPath -Mode "add"

Write-Host "[OK] Installed $PluginName ExtPlugin into $TargetPlugin" -ForegroundColor Green
Write-Host "     Restart MC_Editor (via MCStudio) to activate MCP Bridge." -ForegroundColor Cyan
