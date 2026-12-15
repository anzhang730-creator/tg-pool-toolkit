# install.ps1 — 一键部署 tg-pool-toolkit
# 用法（任选其一）：
#   powershell -ExecutionPolicy Bypass -File install.ps1
#   右键 install.ps1 -> 使用 PowerShell 运行
#   双击 install.bat

$ErrorActionPreference = "Continue"
$WarningPreference = "SilentlyContinue"
[Console]::OutputEncoding = [Text.Encoding]::UTF8

$root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $root

function Step($n, $msg) { Write-Host "`n[$n] $msg" -ForegroundColor Cyan }
function Ok($msg)        { Write-Host "    OK  $msg" -ForegroundColor Green }
function Warn($msg)      { Write-Host "    !!  $msg" -ForegroundColor Yellow }
function Fail($msg)      { Write-Host "    XX  $msg" -ForegroundColor Red; exit 1 }

Step 1 "查找 Python 3.12+"

$py = $null
$pyArgs = @()
foreach ($c in @("python", "python3", "py")) {
    $cmd = Get-Command $c -ErrorAction SilentlyContinue
    if (-not $cmd) { continue }
    $cand = @()
    if ($c -eq "py") { $cand = @("-3", "-c", "import sys;print(sys.version_info[:2])") }
    else             { $cand = @("-c", "import sys;print(sys.version_info[:2])") }
    try {
        $out = & $c @cand 2>$null
        if ($LASTEXITCODE -eq 0 -and $out) {
            $ver = ($out | Select-Object -First 1).ToString()
            if ($ver -match '\((\d+),\s*(\d+)\)') {
                $maj = [int]$Matches[1]; $min = [int]$Matches[2]
                if ($maj -gt 3 -or ($maj -eq 3 -and $min -ge 12)) {
                    $py = $c
                    if ($c -eq "py") { $pyArgs = @("-3") }
                    break
                }
            }
        }
    } catch { }
}

if (-not $py) {
    Fail "缺少 Python 3.12+。请先安装 https://www.python.org/downloads/ ，安装时勾选 Add python.exe to PATH，然后重新运行本脚本"
}
Ok ("python = " + $py)

Step 2 "创建虚拟环境 .venv"

$vpy = Join-Path $root ".venv\Scripts\python.exe"
if (-not (Test-Path $vpy)) {
    & $py @pyArgs -m venv .venv
    if ($LASTEXITCODE -ne 0) { Fail "venv 创建失败，请检查 Python 安装是否完整" }
}
if (-not (Test-Path $vpy)) { Fail ".venv 创建后未找到 python.exe" }
Ok ("venv ready: " + $vpy)

Step 3 "安装依赖"

& $vpy -m pip install --upgrade pip --quiet
& $vpy -m pip install -r requirements.txt
if ($LASTEXITCODE -ne 0) { Fail "依赖安装失败：检查网络/代理设置，或手动执行 .venv\Scripts\python.exe -m pip install -r requirements.txt" }
Ok "requirements installed"

Step 4 "准备 .env"

if (-not (Test-Path ".env")) {
    Copy-Item ".env.example" ".env"
    Warn "已生成 .env，请填入 HERO_KEY / DELIVER_SECRET 等字段后再跑业务命令"
} else {
    Ok ".env 已存在，保持原样"
}

Step 5 "运行自检 smoke.py"

& $vpy smoke.py
if ($LASTEXITCODE -ne 0) { Fail "自检失败，按上面报错信息排查（多数是 .env 缺字段）" }
Ok "SMOKE OK"

Step 6 "完成"

Write-Host ""
Write-Host "    部署完成。常用命令：" -ForegroundColor Green
Write-Host "        .venv\Scripts\activate"
Write-Host "        python run.py init --recheck"
Write-Host "        python run.py stats"
Write-Host "        python smoke.py"
Write-Host ""
Write-Host "    使用说明：README.md   |   常见问题：README.md 的 FAQ 章节" -ForegroundColor Green
Write-Host ""
