# 一键构建脚本：测试 -> PyInstaller 独立桌面程序 -> 内置精简 Node/LibreDWG -> Inno Setup 标准 Windows 安装包
# 用法（在项目根目录执行）：
#   powershell -ExecutionPolicy Bypass -File packaging/build_release.ps1

param(
    [switch]$SkipTests
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
Set-Location $RepoRoot

Write-Host "=== [1/5] 生成桌面应用图标 ===" -ForegroundColor Cyan
python packaging/make_icon.py

if (-not $SkipTests) {
    Write-Host "=== [2/5] 运行全部自动化回归测试 ===" -ForegroundColor Cyan
    python -m unittest discover -s tests -v
    if ($LASTEXITCODE -ne 0) { throw "单元测试未通过，已中止打包！" }
}

Write-Host "=== [3/5] 使用 PyInstaller 构建独立桌面程序 (--onedir --noconsole) ===" -ForegroundColor Cyan
$WorkDir = Join-Path $RepoRoot "build\pyinstaller_work"
$DistDir = Join-Path $RepoRoot "build\dist"
if (Test-Path $DistDir) { Remove-Item -Recurse -Force $DistDir }
python -m PyInstaller --noconfirm --clean --workpath $WorkDir --distpath $DistDir packaging/steel_opening_audit.spec
if ($LASTEXITCODE -ne 0) { throw "PyInstaller 构建失败！" }

$AppDist = Join-Path $DistDir "钢结构开口审查软件"
if (-not (Test-Path (Join-Path $AppDist "钢结构开口审查软件.exe"))) {
    throw "未生成目标可执行文件: $AppDist\钢结构开口审查软件.exe"
}

Write-Host "=== [4/5] 嵌入独立 Node 运行时与精简 LibreDWG WASM 抽取器 ===" -ForegroundColor Cyan
$NodeExe = (Get-Command node -ErrorAction Stop).Source
$NodeTargetDir = Join-Path $AppDist "runtime\node"
New-Item -ItemType Directory -Force -Path $NodeTargetDir | Out-Null
Copy-Item -Force $NodeExe (Join-Path $NodeTargetDir "node.exe")

$ProbeSrc = Join-Path $RepoRoot "tools\libredwg_probe"
$ProbeDst = Join-Path $AppDist "tools\libredwg_probe"
New-Item -ItemType Directory -Force -Path $ProbeDst | Out-Null
Copy-Item -Force (Join-Path $ProbeSrc "package.json") $ProbeDst
Copy-Item -Force (Join-Path $ProbeSrc "extract_dwg.mjs") $ProbeDst
Copy-Item -Force (Join-Path $ProbeSrc "probe_dwg.mjs") $ProbeDst

$PkgSrc = Join-Path $ProbeSrc "node_modules\@mlightcad\libredwg-web"
$PkgDst = Join-Path $ProbeDst "node_modules\@mlightcad\libredwg-web"
New-Item -ItemType Directory -Force -Path $PkgDst | Out-Null
Copy-Item -Force (Join-Path $PkgSrc "package.json") $PkgDst
Copy-Item -Recurse -Force (Join-Path $PkgSrc "dist") (Join-Path $PkgDst "dist")
Copy-Item -Recurse -Force (Join-Path $PkgSrc "wasm") (Join-Path $PkgDst "wasm")

Write-Host "=== [5/5] 使用 Inno Setup 6 编译标准 Windows 安装包 ===" -ForegroundColor Cyan
$IsccCands = @(
    "$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe",
    "C:\Program Files (x86)\Inno Setup 6\ISCC.exe",
    "C:\Program Files\Inno Setup 6\ISCC.exe"
)
$IsccExe = $IsccCands | Where-Object { Test-Path $_ } | Select-Object -First 1
if (-not $IsccExe) {
    throw "未找到 Inno Setup 6 (ISCC.exe)，请先执行 winget install JRSoftware.InnoSetup --scope user"
}

# Write UTF-8 with BOM temporary .iss inside packaging/ so Inno Setup 6 renders Chinese wizard text cleanly
$IsccDir = Split-Path $IsccExe -Parent
$CnIsl = Join-Path $IsccDir "Languages\ChineseSimplified.isl"
$IssSrc = Join-Path $RepoRoot "packaging\installer.iss"
$TempIss = Join-Path $RepoRoot "packaging\_installer_utf8bom.iss"
$IssContent = Get-Content $IssSrc -Raw -Encoding UTF8
if (-not (Test-Path $CnIsl)) {
    Write-Host "提示：当前 Inno Setup 未附带官方 ChineseSimplified.isl，使用内置默认语言包 + 中文自定义文本编译..." -ForegroundColor Yellow
    $IssContent = $IssContent -replace 'Name: "chinesesimp";[^\r\n]+\r?\n', ''
}
[System.IO.File]::WriteAllText($TempIss, $IssContent, [System.Text.UTF8Encoding]::new($true))
try {
    & $IsccExe $TempIss
    if ($LASTEXITCODE -ne 0) { throw "Inno Setup 编译安装包失败！" }
} finally {
    if (Test-Path $TempIss) { Remove-Item -Force $TempIss }
}

$SetupExe = Join-Path $RepoRoot "release\SteelOpeningAudit_Setup_v1.0.0.exe"
$SizeMB = [math]::Round((Get-Item $SetupExe).Length / 1MB, 1)
Write-Host "`n构建完成！" -ForegroundColor Green
Write-Host "独立桌面程序目录：$AppDist"
Write-Host "标准 Windows 安装包：$SetupExe ($SizeMB MB)"
