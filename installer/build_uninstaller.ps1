# Build standalone dist\UnhandyUninstall.exe with PyInstaller
$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
$Dist = Join-Path $Root "dist"
$Ico = Join-Path $PSScriptRoot "unhandy.ico"

if (-not (Test-Path $Ico)) {
  python -c "from PIL import Image; im = Image.open(r'$Root\unhandy_assets\art\chrome-512.png').convert('RGBA'); im.save(r'$Ico', format='ICO', sizes=[(16,16),(24,24),(32,32),(48,48),(64,64),(128,128),(256,256)])"
}

pyinstaller `
  --noconfirm --clean --onefile --windowed `
  --name "UnhandyUninstall" `
  --icon "$Ico" `
  --distpath "$Dist" `
  --workpath "$Root\build\pyi_uninst" `
  --specpath "$Root\build" `
  --add-data "$PSScriptRoot\uninstall_ui.html;installer" `
  --add-data "$Root\unhandy_assets\art\chrome-32.png;installer" `
  --add-data "$Root\unhandy_assets\art\chrome-512.png;installer" `
  "$PSScriptRoot\unhandy_uninstall.py"

Write-Host "BUILT: $Dist\UnhandyUninstall.exe"
