# KAIST 스택 Windows 설치 (WSL2 + Ubuntu + Docker Engine + NVIDIA GPU)
#
# 관리자 PowerShell에서 실행합니다(여러 번 실행해도 안전). 자세한 내용: documents/install-windows.md
#   powershell -ExecutionPolicy Bypass -File install.ps1
#   powershell -ExecutionPolicy Bypass -File install.ps1 -NasExport 192.168.0.20:/volume1/kaist-data
#
# 하는 일
#   1) Windows 11 22H2 이상·NVIDIA 드라이버 확인, WSL2 설치/업데이트 (처음이면 재부팅 후 다시 실행)
#   2) %USERPROFILE%\.wslconfig: mirrored 네트워크(다른 PC가 이 PC 주소로 UI 접속), 메모리, 유휴 종료 끔
#   3) Ubuntu 배포판 설치, systemd 켬, (선택) NAS NFS 마운트를 /etc/fstab에 등록
#   4) 저장소를 WSL 안(~/Kaist)에 받고 ./start.sh --install-docker (Docker Engine·NVIDIA Container Toolkit)
#   5) 방화벽 허용(UI·Airflow 포트), 로그인 때 WSL을 켜 두는 작업 스케줄러 항목, 바탕화면 kaist.cmd
# 끝나면 바탕화면 kaist.cmd 로  kaist.cmd --weights D:\weights  처럼 리눅스와 같은 옵션으로 실행합니다.
[CmdletBinding()]
param(
    [string]$Distro = 'Ubuntu-24.04',
    [string]$Repo = 'https://github.com/DH82/Kaist.git',
    [string]$Branch = 'window',
    # NFS 내보내기 경로(예: 192.168.0.20:/volume1/kaist-data). 비우면 NAS 마운트를 건너뜁니다.
    [string]$NasExport = '',
    [string]$NasMount = '/mnt/kaist-data',
    # WSL에 줄 메모리(GB). 0이면 실제 메모리의 80%.
    [int]$MemoryGB = 0,
    [int]$SwapGB = 16,
    # 배포판(Docker 이미지 약 45GB 포함) 디스크를 옮길 폴더. 예: D:\WSL\Kaist. 비우면 C: 기본 위치.
    [string]$DistroDir = '',
    [int[]]$Ports = @(18082, 18083),
    [switch]$SkipKeepAlive
)
$ErrorActionPreference = 'Stop'
$env:WSL_UTF8 = '1'   # wsl.exe 출력을 UTF-16 대신 UTF-8로
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)

function Step($msg) { Write-Host "`n==> $msg" -ForegroundColor Cyan }
function Warn($msg) { Write-Host "주의: $msg" -ForegroundColor Yellow }
function Fail($msg) { Write-Host "실패: $msg" -ForegroundColor Red; exit 1 }

# bash 스크립트를 WSL 안에서 실행합니다. 따옴표·줄바꿈 문제를 피하려고 base64로 넘기고 임시 파일로 실행합니다
# (stdin은 터미널로 남아 sudo 비밀번호를 물을 수 있음).
function Invoke-Wsl([string]$Script, [string]$User = '') {
    $b64 = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes(($Script -replace "`r", '')))
    $a = @('-d', $Distro)
    if ($User) { $a += @('-u', $User) }
    & wsl.exe @a --exec bash -c "f=`$(mktemp); echo $b64 | base64 -d > `$f; bash -e `$f; r=`$?; rm -f `$f; exit `$r"
    if ($LASTEXITCODE -ne 0) { Fail "WSL 명령 실패 (exit $LASTEXITCODE)" }
}

function Get-WslOutput([string]$Command, [string]$User = '') {
    $a = @('-d', $Distro)
    if ($User) { $a += @('-u', $User) }
    $out = & wsl.exe @a --exec sh -c $Command
    if ($LASTEXITCODE -ne 0) { Fail "WSL 명령 실패: $Command" }
    return ($out | Out-String).Trim()
}

# INI 파일(.wslconfig)의 [section] key=value를 넣거나 바꿉니다. 다른 줄은 그대로 둡니다.
function Set-IniValue([System.Collections.Generic.List[string]]$Lines, [string]$Section, [string]$Key, [string]$Value) {
    $sec = -1; $end = $Lines.Count
    for ($i = 0; $i -lt $Lines.Count; $i++) {
        $t = $Lines[$i].Trim()
        if ($t -match '^\[(.+)\]$') {
            if ($sec -ge 0) { $end = $i; break }
            if ($Matches[1].Trim() -ieq $Section) { $sec = $i }
        }
    }
    if ($sec -lt 0) {
        if ($Lines.Count -and $Lines[$Lines.Count - 1].Trim()) { $Lines.Add('') }
        $Lines.Add("[$Section]"); $Lines.Add("$Key=$Value"); return
    }
    for ($i = $sec + 1; $i -lt $end; $i++) {
        if ($Lines[$i] -match "^\s*$([regex]::Escape($Key))\s*=") { $Lines[$i] = "$Key=$Value"; return }
    }
    $Lines.Insert($end, "$Key=$Value")
}

# ---------------------------------------------------------------- 1. 확인
Step 'Windows·GPU 확인'
$id = [Security.Principal.WindowsIdentity]::GetCurrent()
if (-not ([Security.Principal.WindowsPrincipal]$id).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    Fail '관리자 PowerShell에서 실행하세요(시작 메뉴에서 PowerShell 우클릭 → 관리자 권한으로 실행). WSL 배포판은 계정마다 따로이므로 작업할 계정으로 로그인한 상태에서 실행합니다.'
}
$build = [Environment]::OSVersion.Version.Build
if ($build -lt 22621) { Fail "Windows 11 22H2(빌드 22621) 이상이 필요합니다(현재 빌드 $build). mirrored 네트워크가 없으면 다른 PC가 UI에 접속할 수 없습니다." }
$smi = Get-Command nvidia-smi.exe -ErrorAction SilentlyContinue
if (-not $smi) { Fail 'nvidia-smi.exe가 없습니다. Windows용 NVIDIA 드라이버(Game Ready/Studio)를 먼저 설치하세요. WSL 안에는 드라이버를 설치하지 않습니다.' }
$drv = (& nvidia-smi.exe --query-gpu=name,driver_version --format=csv,noheader | Select-Object -First 1)
Write-Host "GPU: $drv"
$drvVer = [double](($drv -split ',')[-1].Trim() -replace '^(\d+\.\d+).*', '$1')
if ($drvVer -lt 570) { Warn "CUDA 12.8에는 NVIDIA 드라이버 570 이상이 필요합니다(현재 $drvVer). 드라이버를 업데이트하세요." }

# ---------------------------------------------------------------- 2. WSL
Step 'WSL2 설치 확인'
$features = 'Microsoft-Windows-Subsystem-Linux', 'VirtualMachinePlatform'
$missing = $features | Where-Object { (Get-WindowsOptionalFeature -Online -FeatureName $_).State -ne 'Enabled' }
if ($missing) {
    & wsl.exe --install --no-distribution
    Write-Host "`nWSL 구성 요소를 설치했습니다. Windows를 재부팅한 뒤 이 스크립트를 다시 실행하세요." -ForegroundColor Green
    exit 0
}
& wsl.exe --update
& wsl.exe --set-default-version 2 | Out-Null

Step '.wslconfig 설정 (mirrored 네트워크·메모리·유휴 종료 끔)'
$cfgPath = Join-Path $env:USERPROFILE '.wslconfig'
$lines = [System.Collections.Generic.List[string]]::new()
if (Test-Path $cfgPath) {
    Copy-Item $cfgPath "$cfgPath.bak-$(Get-Date -Format yyyyMMdd-HHmmss)"
    (Get-Content $cfgPath) | ForEach-Object { $lines.Add($_) }
}
if ($MemoryGB -le 0) {
    $MemoryGB = [math]::Floor((Get-CimInstance Win32_ComputerSystem).TotalPhysicalMemory / 1GB * 0.8)
}
# mirrored: WSL 안에서 연 포트(Docker host 네트워크 포함)가 Windows의 LAN 주소로 그대로 열립니다.
Set-IniValue $lines 'wsl2' 'networkingMode' 'mirrored'
Set-IniValue $lines 'wsl2' 'memory' "${MemoryGB}GB"
Set-IniValue $lines 'wsl2' 'swap' "${SwapGB}GB"
# 아무 창도 없을 때 WSL이 꺼지면 스택(Docker)도 같이 멈춥니다.
Set-IniValue $lines 'wsl2' 'vmIdleTimeout' '-1'
Set-IniValue $lines 'general' 'instanceIdleTimeout' '-1'
# 이 PC 자신이 LAN 주소(http://<PC-IP>:18083)로 UI에 접속할 수 있게 합니다.
Set-IniValue $lines 'experimental' 'hostAddressLoopback' 'true'
[IO.File]::WriteAllLines($cfgPath, $lines, [System.Text.UTF8Encoding]::new($false))
Write-Host "$cfgPath (메모리 ${MemoryGB}GB, swap ${SwapGB}GB)"

# ---------------------------------------------------------------- 3. Ubuntu
Step "$Distro 배포판"
$distros = (& wsl.exe -l -q) | ForEach-Object { $_.Trim([char]0, ' ') } | Where-Object { $_ }
if ($distros -notcontains $Distro) {
    Write-Host '처음 설치합니다. 리눅스 사용자 이름과 비밀번호를 만든 뒤, 셸 프롬프트가 나오면 exit 를 입력하세요.' -ForegroundColor Green
    & wsl.exe --install -d $Distro
    if ($LASTEXITCODE -ne 0) { Fail "$Distro 설치 실패" }
    $distros = (& wsl.exe -l -q) | ForEach-Object { $_.Trim([char]0, ' ') } | Where-Object { $_ }
    if ($distros -notcontains $Distro) { Fail "$Distro 이(가) 목록에 없습니다. 'wsl --install -d $Distro'를 직접 실행해 사용자를 만든 뒤 다시 실행하세요." }
}
$linuxUser = Get-WslOutput 'whoami'
if ($linuxUser -eq 'root') { Fail "$Distro 의 기본 사용자가 root입니다. 일반 사용자를 만들고 /etc/wsl.conf [user] default=<이름>으로 지정한 뒤 다시 실행하세요." }
Write-Host "리눅스 사용자: $linuxUser"

if ($DistroDir) {
    & wsl.exe --terminate $Distro | Out-Null
    & wsl.exe --manage $Distro --move $DistroDir
    if ($LASTEXITCODE -ne 0) { Warn "배포판을 $DistroDir 로 옮기지 못했습니다(이미 그 위치면 무시). 계속합니다." }
}

Step 'systemd 켜기 (/etc/wsl.conf)'
Invoke-Wsl -User root @'
python3 - <<'PY'
import configparser
p='/etc/wsl.conf'; c=configparser.ConfigParser(); c.optionxform=str; c.read(p)
if not c.has_section('boot'): c.add_section('boot')
c['boot']['systemd']='true'
with open(p,'w') as f: c.write(f)
PY
cat /etc/wsl.conf
'@
& wsl.exe --shutdown   # .wslconfig·systemd 적용
Start-Sleep -Seconds 3
$sd = & wsl.exe -d $Distro --exec sh -c 'systemctl is-system-running --wait 2>/dev/null || true'
Write-Host "systemd: $sd"
if (($sd | Out-String) -notmatch 'running|degraded') { Fail 'WSL에서 systemd가 켜지지 않았습니다. wsl --update 후 다시 실행하세요.' }
# (PowerShell 5.1은 외부 명령 인자 안의 큰따옴표를 깨뜨리므로 파싱은 여기서 합니다.)
$route = Get-WslOutput 'ip -4 -o route get 1.1.1.1'
if ($route -match '\bsrc (\d+\.\d+\.\d+\.\d+)') { Write-Host "이 PC 주소(WSL에서 본 값): $($Matches[1])" }
else { Warn "WSL에서 외부로 나가는 주소를 찾지 못했습니다: $route" }

if ($NasExport) {
    Step "NAS 마운트 $NasExport → $NasMount"
    Invoke-Wsl -User root @"
apt-get update -qq && apt-get install -y -qq nfs-common
mkdir -p '$NasMount'
grep -qsE '[[:space:]]$NasMount[[:space:]]' /etc/fstab || echo '$NasExport $NasMount nfs defaults,_netdev,nofail 0 0' >> /etc/fstab
systemctl daemon-reload
mountpoint -q '$NasMount' || mount '$NasMount'
ls '$NasMount' | head
"@
}

# ---------------------------------------------------------------- 4. 저장소·Docker
Step "저장소 받기 (~/Kaist, 브랜치 $Branch)"
Invoke-Wsl @"
if [ -d ~/Kaist/.git ]; then
  git -C ~/Kaist fetch -q origin '$Branch'
  echo "이미 있습니다: ~/Kaist (`$(git -C ~/Kaist rev-parse --abbrev-ref HEAD))"
else
  git clone -b '$Branch' '$Repo' ~/Kaist
fi
"@
$repoDir = Get-WslOutput 'cd ~/Kaist && pwd'

Step 'Docker Engine·NVIDIA Container Toolkit 설치 (sudo 비밀번호를 물으면 리눅스 사용자 비밀번호 입력)'
Invoke-Wsl 'cd ~/Kaist && ./start.sh --install-docker'
& wsl.exe --terminate $Distro | Out-Null   # docker 그룹 적용
Write-Host 'GPU 컨테이너 확인...'
& wsl.exe -d $Distro --exec docker run --rm --gpus all ubuntu:24.04 nvidia-smi -L
if ($LASTEXITCODE -ne 0) { Warn 'Docker 컨테이너에서 GPU가 보이지 않습니다. NVIDIA 드라이버를 업데이트하고 wsl --shutdown 후 다시 실행하세요.' }

# ---------------------------------------------------------------- 5. Windows 쪽
Step "방화벽 허용 (TCP $($Ports -join ', '))"
# mirrored 네트워크에서는 Hyper-V 방화벽이 WSL로 들어오는 연결을 막으므로 두 군데 모두 허용합니다.
$wslVm = '{40E0AC32-46A5-438A-A0B2-2B479E8F2E90}'
if (Get-Command New-NetFirewallHyperVRule -ErrorAction SilentlyContinue) {
    Get-NetFirewallHyperVRule -Name 'KAIST-WSL-In' -ErrorAction SilentlyContinue | Remove-NetFirewallHyperVRule
    New-NetFirewallHyperVRule -Name 'KAIST-WSL-In' -DisplayName 'KAIST UI/Airflow (WSL)' -Direction Inbound `
        -VMCreatorId $wslVm -Protocol TCP -LocalPorts $Ports -Action Allow | Out-Null
} else {
    Warn 'Hyper-V 방화벽 명령이 없습니다(Windows 업데이트 필요). Windows 방화벽 규칙만 추가합니다.'
}
Get-NetFirewallRule -Name 'KAIST-WSL-In' -ErrorAction SilentlyContinue | Remove-NetFirewallRule
New-NetFirewallRule -Name 'KAIST-WSL-In' -DisplayName 'KAIST UI/Airflow (WSL)' -Direction Inbound `
    -Protocol TCP -LocalPort $Ports -Action Allow -Profile Domain, Private | Out-Null

if (-not $SkipKeepAlive) {
    Step '로그인 때 WSL 켜 두기 (작업 스케줄러: KAIST WSL)'
    # WSL은 열린 프로세스가 없으면 꺼질 수 있어, 창 없이 sleep을 띄워 둡니다. Docker 서비스는 systemd가 시작합니다.
    $action = New-ScheduledTaskAction -Execute 'conhost.exe' -Argument "--headless wsl.exe -d $Distro --exec /bin/sleep infinity"
    $trigger = New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\$env:USERNAME"
    $settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew
    $principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive -RunLevel Limited
    Register-ScheduledTask -TaskName 'KAIST WSL' -Action $action -Trigger $trigger -Settings $settings -Principal $principal -Force | Out-Null
    Start-ScheduledTask -TaskName 'KAIST WSL'
}

Step '바탕화면 kaist.cmd'
$desktop = [Environment]::GetFolderPath('Desktop')
$cmd = @"
@echo off
rem KAIST stack: runs ./start.sh inside WSL ($Distro). Same options as Linux, e.g.
rem   kaist.cmd --weights D:\weights --pc-id pc7 --nas-gid 65542
wsl.exe -d $Distro --cd $repoDir --exec ./start.sh %*
set RC=%ERRORLEVEL%
if "%~1"=="" pause
exit /b %RC%
"@
[IO.File]::WriteAllText((Join-Path $desktop 'kaist.cmd'), ($cmd -replace "`r?`n", "`r`n"), [System.Text.Encoding]::ASCII)

Write-Host @"

설치 준비 완료.
  다음 단계(처음 한 번, weight 폴더 지정):  $desktop\kaist.cmd --weights D:\path\to\weights
  이후 재실행·갱신:                           바탕화면 kaist.cmd 더블클릭
  WSL 안 저장소:                              \\wsl.localhost\$Distro$($repoDir -replace '/', '\')
"@ -ForegroundColor Green
if (-not $NasExport) { Write-Host "NAS를 쓰려면 -NasExport <NAS주소>:/volume1/kaist-data 를 붙여 다시 실행하세요(없으면 로컬 data/ 폴더 사용)." }
