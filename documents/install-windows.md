# Windows 설치 (WSL2)

Windows PC에서는 WSL2 안의 Ubuntu에 [리눅스와 같은 스택](install.md)을 그대로 띄웁니다. Docker Engine과 NVIDIA Container Toolkit은 WSL 안에 설치하고, GPU는 Windows NVIDIA 드라이버를 씁니다. Docker Desktop은 쓰지 않습니다.
`windows/install.ps1`이 WSL·Ubuntu·Docker·방화벽을 준비하고, 그다음부터는 바탕화면 `kaist.cmd`가 WSL 안의 `./start.sh`를 같은 옵션으로 실행합니다.

## 1. 준비

| 항목 | 조건 |
|---|---|
| OS | Windows 11 22H2(빌드 22621) 이상. mirrored 네트워크가 있어야 다른 PC가 이 PC 주소로 UI에 접속할 수 있음 |
| GPU | Windows용 NVIDIA 드라이버 570 이상(CUDA 12.8). `nvidia-smi`가 PowerShell에서 동작. WSL 안에는 드라이버를 설치하지 않음 |
| BIOS | 가상화(Intel VT-x / AMD-V) 켬 |
| 디스크 | 배포판 디스크에 150 GB 이상 여유(GPU 이미지 약 45 GB + 빌드 캐시). C:가 부족하면 `-DistroDir D:\WSL\Kaist` |
| 메모리 | WSL에 기본으로 실제 메모리의 80%를 줌(`-MemoryGB`로 변경). CUDA 확장 빌드에 32 GB 이상 권장 |
| 계정 | 작업할 Windows 계정으로 로그인해 관리자 PowerShell 실행(WSL 배포판은 Windows 계정마다 따로) |

Docker Desktop이 설치되어 있으면 설정 > Resources > WSL integration에서 `Ubuntu-24.04`를 꺼 둡니다(두 Docker가 섞이면 설치가 멈춤).

## 2. 설치

GitHub의 `window` 브랜치에서 `windows/install.ps1`을 받아 관리자 PowerShell에서 실행합니다.

```powershell
powershell -ExecutionPolicy Bypass -File .\install.ps1 -NasExport 192.168.0.20:/volume1/kaist-data
```

- WSL이 처음이면 구성 요소만 설치하고 끝납니다. **재부팅 후 같은 명령을 다시 실행**합니다.
- Ubuntu를 처음 설치할 때 리눅스 사용자 이름·비밀번호를 묻습니다. 만든 뒤 셸 프롬프트가 나오면 `exit`를 입력하면 이어서 진행합니다.
- `./start.sh --install-docker` 단계에서 sudo 비밀번호(방금 만든 리눅스 비밀번호)를 묻습니다.
- `-NasExport`를 빼면 NAS 없이 WSL 안 `~/Kaist/data/`를 저장소로 씁니다. NAS 주소는 나중에 다시 실행해 추가할 수 있습니다.

| 옵션 | 기본값 | 내용 |
|---|---|---|
| `-NasExport` | (없음) | NFS 내보내기 경로. WSL `/etc/fstab`에 등록해 `/mnt/kaist-data`에 마운트 |
| `-NasMount` | `/mnt/kaist-data` | WSL 안 마운트 위치 |
| `-Distro` | `Ubuntu-24.04` | WSL 배포판 이름 |
| `-Branch` | `window` | 받을 브랜치 |
| `-MemoryGB`, `-SwapGB` | 실제 메모리 80%, 16 | `.wslconfig`의 memory, swap |
| `-DistroDir` | (C: 기본 위치) | 배포판 디스크를 옮길 폴더 |
| `-Ports` | `18082,18083` | 방화벽에서 열 Airflow·UI 포트 |
| `-SkipKeepAlive` | | 로그인 때 WSL을 켜 두는 작업 스케줄러 항목을 만들지 않음 |

설치 스크립트가 바꾸는 것: `%USERPROFILE%\.wslconfig`(원본은 `.wslconfig.bak-<시각>`으로 보관; `networkingMode=mirrored`, 메모리, 유휴 종료 끔, `hostAddressLoopback=true`), WSL `/etc/wsl.conf`(`systemd=true`), 방화벽 규칙 `KAIST-WSL-In`(Windows 방화벽 + Hyper-V 방화벽), 작업 스케줄러 `KAIST WSL`, 바탕화면 `kaist.cmd`.

## 3. 처음 실행

```bat
kaist.cmd --weights D:\models\weights --pc-id pc7 --nas-gid 65542
```

옵션은 [리눅스와 같습니다](install.md#3-처음-실행). Windows 경로(`D:\...`)는 자동으로 WSL 경로(`/mnt/d/...`)로 바뀝니다.
weight를 Windows 드라이브에 두면 모델을 읽을 때 느리므로, 가능하면 WSL 안(예: `\\wsl.localhost\Ubuntu-24.04\home\<사용자>\weights`)에 복사하고 `--weights ~/weights`로 지정합니다. 작업 폴더(`~/kaist_work`)는 기본으로 WSL 안에 만들어집니다.

이후 재실행·갱신은 바탕화면 `kaist.cmd`를 더블클릭합니다. UI 주소·계정은 [리눅스와 같습니다](install.md#4-접속-정보).

## 4. 리눅스와 다른 점

- **항상 켜 두기**: WSL은 Windows 계정에 로그인되어 있을 때만 돕니다. 작업 스케줄러 `KAIST WSL`이 로그인 때 WSL을 켜고, systemd가 Docker와 컨테이너를 다시 띄웁니다. 무인 운영 PC는 Windows 자동 로그인을 설정하고 절전을 끕니다.
- **주소**: mirrored 네트워크라 UI는 Windows의 LAN 주소(`http://<PC-IP>:18083/`)로 열립니다. `./start.sh`는 WSL에서 기본 경로의 주소를 `HOST_IP`로 씁니다. 주소가 바뀌면 `.env`의 `HOST_IP`를 고치고 다시 실행합니다.
- **렌더링**: WSL에는 NVIDIA EGL이 없어, GPU 이미지에 Mesa EGL을 추가해 pyrender 오프스크린 렌더를 소프트웨어(또는 D3D12)로 합니다(`KAIST_WSL=1`, `./start.sh`가 자동 설정). CUDA 연산은 그대로 GPU를 씁니다.
- **업데이트**: 업데이트 타이머는 `window` 브랜치를 따라갑니다(`repro/update_stack.py`의 `KAIST_UPDATE_BRANCH`). `main`의 변경은 `window`에 병합되어야 Windows PC에 반영됩니다.
- **NAS 권한**: WSL에서 NFS로 붙으므로 NAS가 보는 클라이언트 주소는 Windows PC의 주소입니다. Synology NFS 권한에 이 주소를 추가합니다.

## 5. 문제 해결

| 증상 | 확인 |
|---|---|
| `kaist.cmd` 실행 시 Docker에 연결 못 함 | `wsl -d Ubuntu-24.04 -- systemctl status docker`. 꺼져 있으면 `wsl --shutdown` 후 다시 실행 |
| 컨테이너에서 GPU가 안 보임 | PowerShell에서 `nvidia-smi`, WSL에서 `docker run --rm --gpus all ubuntu:24.04 nvidia-smi -L`. 드라이버 업데이트 후 `wsl --shutdown` |
| 다른 PC에서 UI 접속 안 됨 | `wsl -d Ubuntu-24.04 -- ip -4 -o route get 1.1.1.1`의 주소, `.wslconfig`의 `networkingMode=mirrored`, 방화벽 규칙 `KAIST-WSL-In` |
| GPU 점검에서 EGL 렌더 실패 | `.env`에 `KAIST_WSL='1'`이 있는지 확인 후 `kaist.cmd`로 다시 빌드 |
| 빌드 중 메모리 부족 | `install.ps1 -MemoryGB <값>`으로 늘리거나 `Dockerfile`의 `MAX_JOBS`를 줄임 |
