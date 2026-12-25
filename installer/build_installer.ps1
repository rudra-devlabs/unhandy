# Build standalone dist\UnhandySetup.exe with PyInstaller
$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
$Stage = Join-Path $Root "build\app_payload"
$Dist = Join-Path $Root "dist"
$Ico = Join-Path $PSScriptRoot "unhandy.ico"

# 1. Generate multi-size Windows .ico from chrome-512.png
python -c "from PIL import Image; im = Image.open(r'$Root\unhandy_assets\art\chrome-512.png').convert('RGBA'); im.save(r'$Ico', format='ICO', sizes=[(16,16),(24,24),(32,32),(48,48),(64,64),(128,128),(256,256)])"

# 2. Stage clean allow-listed app payload (never .env, logs, edit, or experiments)
if (Test-Path $Stage) { Remove-Item $Stage -Recurse -Force }
New-Item -ItemType Directory -Path $Stage -Force | Out-Null

$Files = @(
  "actions.py","agent_input.py","chotu_tts_fallback.py","decision_verifier.py","desktop_tools.py","free_drive_cli.py",
  "hybrid_engine.py","live_client.py","live_grounder.py","live_ledger.py","live_tts.py","live_web.py",
  "local_matcher.py","local_verify.py","loop_manager.py","main.py","memory_store.py","overlay_ui.py","qwen_client.py",
  "request_control.py","requirements.txt","README.md","screen_capture.py","screen_space.py","selection_overlay.py",
  "session_logger.py","session_report.py","stt_vocab.py","task_ledger.py","terminal_tui.py",
  "transcribe_client.py","ui_grounding.py","viewer.py","windows_cursor.py",".env.example"
)
foreach ($f in $Files) {
  $src = Join-Path $Root $f
  if (Test-Path $src) { Copy-Item $src (Join-Path $Stage $f) -Force }
}

foreach ($d in @("chotu_assets","unhandy_assets","viewer_static")) {
  $src = Join-Path $Root $d
  $dst = Join-Path $Stage $d
  if (Test-Path $src) {
    Copy-Item $src $dst -Recurse -Force
    Get-ChildItem $dst -Recurse -Include "__pycache__",".cursor_backup.json","Thumbs.db",".DS_Store" -Force | Remove-Item -Recurse -Force -ErrorAction SilentlyContinue
  }
}

# 3. Compile standalone GUI uninstaller first so Setup bundles it
if (-not (Test-Path "$Dist\UnhandyUninstall.exe")) {
  & "$PSScriptRoot\build_uninstaller.ps1"
}

# 4. Compile standalone GUI installer executable
pyinstaller `
  --noconfirm --clean --onefile --windowed `
  --name "UnhandySetup" `
  --icon "$Ico" `
  --distpath "$Dist" `
  --workpath "$Root\build\pyi" `
  --specpath "$Root\build" `
  --add-data "$PSScriptRoot\setup_ui.html;installer" `
  --add-data "$Ico;installer" `
  --add-data "$Dist\UnhandyUninstall.exe;installer" `
  --add-data "$Stage;app_payload" `
  "$PSScriptRoot\unhandy_setup.py"

Write-Host "BUILT: $Dist\UnhandySetup.exe"
