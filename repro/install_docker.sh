#!/usr/bin/env bash
# Ubuntu에 Docker·Compose v2·NVIDIA Container Toolkit을 설치하고 현재 계정에 docker 권한을 줍니다. ./start.sh --install-docker 로 실행합니다.
# (sudo 필요, 한 번만. 여러 번 실행해도 안전합니다.)
set -euo pipefail

# Windows(WSL2)에서는 windows/install.ps1이 이 스크립트를 부릅니다. (documents/install-windows.md)
WSL=0
grep -qi microsoft /proc/sys/kernel/osrelease 2>/dev/null && WSL=1
if [[ $WSL == 1 ]]; then
  # Docker Desktop의 WSL 연동과 WSL 안의 Docker Engine을 함께 쓰면 서로 다른 데몬을 보게 됩니다.
  if command -v docker >/dev/null && [[ "$(readlink -f "$(command -v docker)")" == /mnt/* || "$(readlink -f "$(command -v docker)")" == *docker-desktop* ]]; then
    echo 'Docker Desktop의 WSL 연동이 켜져 있습니다. Docker Desktop 설정 > Resources > WSL integration에서 이 배포판을 끄고 다시 실행하세요.' >&2
    exit 1
  fi
  [[ -d /run/systemd/system ]] || { echo 'WSL에서 systemd가 꺼져 있습니다. windows/install.ps1을 다시 실행하세요(/etc/wsl.conf [boot] systemd=true).' >&2; exit 1; }
  # GPU 드라이버는 Windows 쪽 드라이버를 씁니다. WSL 안에 NVIDIA 드라이버를 설치하지 않습니다.
  # nvidia-smi는 /usr/lib/wsl/lib에 있어 systemd 서비스(업데이트 타이머)의 PATH에서 보이지 않으므로 링크를 둡니다.
  if [[ -x /usr/lib/wsl/lib/nvidia-smi && ! -e /usr/local/bin/nvidia-smi ]]; then
    sudo ln -s /usr/lib/wsl/lib/nvidia-smi /usr/local/bin/nvidia-smi
  fi
fi

sudo apt-get update
sudo apt-get install -y python3 zstd curl openssl iproute2 nfs-common ca-certificates gnupg git gh
if command -v docker >/dev/null && docker compose version >/dev/null 2>&1; then
  echo "Docker가 이미 설치되어 있습니다: $(docker --version)"
else
  sudo apt-get update
  sudo apt-get install -y docker.io docker-compose-v2 docker-buildx
fi

# GPU 컨테이너(gpu-worker)용 NVIDIA Container Toolkit. GPU가 없는 PC는 건너뜁니다.
if command -v nvidia-smi >/dev/null && ! command -v nvidia-ctk >/dev/null; then
  KEY=/usr/share/keyrings/nvidia-container-toolkit-keyring.gpg
  curl -fsSL https://nvidia.github.io/libnvidia-container/gpgkey | sudo gpg --dearmor --yes -o "$KEY"
  curl -fsSL https://nvidia.github.io/libnvidia-container/stable/deb/nvidia-container-toolkit.list \
    | sed "s#deb https://#deb [signed-by=$KEY] https://#g" \
    | sudo tee /etc/apt/sources.list.d/nvidia-container-toolkit.list >/dev/null
  sudo apt-get update
  sudo apt-get install -y nvidia-container-toolkit
fi
if command -v nvidia-ctk >/dev/null; then
  sudo nvidia-ctk runtime configure --runtime=docker
fi
sudo systemctl enable docker
sudo systemctl restart docker

if ! id -nG "$USER" | grep -qw docker; then
  sudo usermod -aG docker "$USER"
  echo "docker 그룹에 추가했습니다. 로그아웃 후 다시 로그인하거나 'newgrp docker'를 실행하세요."
fi
if [[ $WSL == 1 ]]; then
  # WSL에서는 로그아웃 개념이 없어도 사용자 systemd(업데이트 타이머)가 부팅 때 뜨도록 linger를 켭니다.
  sudo loginctl enable-linger "$USER" || true
fi
echo "완료. GPU 확인: docker run --rm --gpus all ubuntu:26.04 nvidia-smi"
