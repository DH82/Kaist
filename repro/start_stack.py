#!/usr/bin/env python3
"""One-command deployment of UI, Airflow, PostgreSQL and GPU Worker."""
import argparse
import json
import os
from pathlib import Path
import secrets
import re
import socket
import subprocess
import sys
import time

from prepare_pc import DEFAULT_WEIGHTS, cuda_arch
from weights import fetch_missing, resolve_weights
from verify_source import verify

ROOT = Path(__file__).resolve().parents[1]


def run(args, **kwargs):
    return subprocess.run(args, check=True, **kwargs)


def read_env(path):
    result = {}
    if path.exists():
        for line in path.read_text().splitlines():
            line = line.strip()
            if not line or line.startswith('#'):
                continue
            key, value = line.split('=', 1)
            value = value.strip()
            if value[:1] in ('"', "'") and value[-1:] == value[:1]:
                value = value[1:-1]
            result[key.strip()] = value
    return result


def is_wsl():
    """Windows의 WSL2 안에서 실행 중인지. (Windows 설치: documents/install-windows.md)"""
    try:
        return 'microsoft' in Path('/proc/sys/kernel/osrelease').read_text().lower()
    except OSError:
        return False


def detect_host_ip():
    """다른 PC가 접속할 이 PC의 주소. WSL mirrored 네트워크에서는 hostname -I에 Windows의 모든 어댑터(가상 포함)가
    나오므로, 기본 경로(외부로 나가는 인터페이스)의 주소를 씁니다."""
    if is_wsl():
        r = subprocess.run(['ip', '-4', 'route', 'get', '1.1.1.1'], capture_output=True, text=True)
        m = re.search(r'\bsrc (\d+\.\d+\.\d+\.\d+)', r.stdout)
        if m:
            return m.group(1)
    return subprocess.check_output(['hostname', '-I'], text=True).split()[0]


def linux_path(value):
    """WSL에서 Windows 경로(D:\\weights, D:/weights)를 받으면 /mnt/d/weights로 바꿉니다. 그 밖에는 그대로."""
    if value is None or not is_wsl() or not re.match(r'^[A-Za-z]:[\\/]', str(value)):
        return value
    return type(value)(subprocess.check_output(['wslpath', '-u', str(value)], text=True).strip())


def phase(name):
    """진행 단계 표시. repro/update_stack.py가 이 줄을 읽어 관리자 대시보드에 단계를 보여줍니다."""
    print(f'==> [phase] {name}', flush=True)


def gpu_jobs_busy(jobs):
    """GPU Worker 단계 작업 중 queued/running인 것. (_nas_sync·_reset 같은 '_' 폴더는 GPU를 쓰지 않음)"""
    busy = []
    for d in sorted(jobs.iterdir()) if jobs.is_dir() else []:
        if d.name.startswith('_') or not d.is_dir():
            continue
        try:
            st = json.loads((d / 'status.json').read_text())
        except (OSError, ValueError):
            continue
        if st.get('state') in ('queued', 'running'):
            busy.append(d.name)
    return busy


def gpu_check(compose, env, jobs):
    """GPU 자체 점검은 SAM3·CUDA 확장·모델을 실제로 GPU에 올립니다. 작업 중에 돌리면 메모리가 모자라 점검이 실패하고
    (2026-11-17 PC5: 10/12) 돌던 작업까지 망칠 수 있으므로, 이 PC의 GPU 작업이 모두 끝날 때까지 기다린 뒤 실행합니다."""
    while True:
        busy = gpu_jobs_busy(jobs)
        if not busy:
            break
        print(f'GPU 점검 대기: 작업 {len(busy)}개 진행 중 ({", ".join(busy[:3])}) — 끝나면 점검합니다', flush=True)
        time.sleep(60)
    run(compose + ['run', '--rm', '--no-deps', 'gpu-worker', 'check'], env=env)


def same_gpu_image(compose, env):
    """(빌드된 GPU 이미지 ID, 실행 중인 gpu-worker 컨테이너의 이미지 ID). 모르면 None. 태그는 KAIST_GPU_IMAGE_TAG(기본 latest)."""
    def out(cmd):
        r = subprocess.run(cmd, env=env, capture_output=True, text=True)
        return r.stdout.strip() if r.returncode == 0 else ''
    built = out(['docker', 'image', 'inspect', '--format', '{{.Id}}', 'kaist-gpu:' + (env.get('KAIST_GPU_IMAGE_TAG') or 'latest')]) or None
    ids = out(compose + ['ps', '-q', 'gpu-worker']).split()
    running = out(['docker', 'inspect', '--format', '{{.Image}}', ids[0]]) or None if ids else None
    return built, running


def record_deployed():
    """repro/update_stack.py가 '지금 실행 중인 커밋'을 알 수 있게 기록합니다."""
    try:
        head = subprocess.check_output(['git', '-C', str(ROOT), 'rev-parse', 'HEAD'], text=True).strip()
        path = ROOT / 'state/updater/state.json'
        path.parent.mkdir(parents=True, exist_ok=True)
        data = json.loads(path.read_text()) if path.is_file() else {}
        data.update(built=head, deployed=head)
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2))
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        print(f'Could not record deployed commit: {exc}', file=sys.stderr)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--env-file', type=Path, default=ROOT / '.env')
    parser.add_argument('--state-dir', type=Path)
    parser.add_argument('--stack-name', help='Separate Compose project, useful for side-by-side validation')
    parser.add_argument('--pc-id')
    parser.add_argument('--nas', type=Path)
    parser.add_argument('--nas-gid', type=int)
    parser.add_argument('--project', type=Path)
    parser.add_argument('--weights', type=Path, help='Root folder holding all existing model assets')
    parser.add_argument('--weight', action='append', default=[], metavar='NAME=PATH', help='Independent model/cache location; repeat for multiple assets')
    for name in ('ui', 'airflow', 'worker', 'postgres'):
        parser.add_argument(f'--{name}-port', type=int)
    parser.add_argument('--airflow-log-port', type=int)
    parser.add_argument('--airflow-trigger-log-port', type=int)
    parser.add_argument('--configure-only', action='store_true', help='Write configuration without building or starting services')
    parser.add_argument('--check', action='store_true', help='Preflight only; no build or service restart')
    # Used by repro/update_stack.py: build while the old containers keep running, restart later when idle.
    parser.add_argument('--build-only', action='store_true', help='Build images and run the GPU self-check; do not restart services')
    parser.add_argument('--skip-build', action='store_true', help='Restart services from already-built images and verify the UI')
    # 점검은 GPU를 실제로 씁니다. 업데이터는 빌드(--no-gpu-check)와 점검(--gpu-check-only)을 나눠 PC가 쉴 때만 점검합니다.
    parser.add_argument('--no-gpu-check', action='store_true', help='With --build-only: build images without the GPU self-check')
    parser.add_argument('--gpu-check-only', action='store_true', help='Run only the GPU self-check on already-built images')
    # 업데이터가 바뀐 파일에 맞춰 범위를 줄일 때 씁니다. 예: UI 코드만 바뀌면 --services ui (UI 이미지만 빌드, UI 컨테이너만 재시작)
    parser.add_argument('--services', nargs='+', metavar='SERVICE', help='Build/restart only these Compose services (restart uses --no-deps)')
    args = parser.parse_args()
    for key in ('nas', 'project', 'weights', 'state_dir'):
        setattr(args, key, linux_path(getattr(args, key)))
    args.weight = [w.partition('=')[0] + '=' + linux_path(w.partition('=')[2]) if '=' in w else w for w in args.weight]
    os.chdir(ROOT)
    env_file = args.env_file.resolve()
    values = read_env(env_file)
    def setting(key, default):
        return values.get(key) or str(default)
    stack_name = args.stack_name or setting('COMPOSE_PROJECT_NAME', 'kaist-pc')
    if not re.fullmatch(r'[a-z0-9][a-z0-9_-]*', stack_name):
        raise ValueError('Invalid Compose project name')
    default_state = ROOT if stack_name == 'kaist-pc' else ROOT / '.runtime' / stack_name
    state = (args.state_dir or Path(setting('STACK_STATE_DIR', default_state))).resolve()
    default_nas = Path('/mnt/kaist-data')
    if not default_nas.is_mount():
        default_nas = state / 'data'
    nas = (args.nas or Path(setting('NAS_MOUNT', default_nas))).expanduser().resolve()
    pc = args.pc_id or setting('PC_ID', 'pc1')
    # 시험 스택처럼 PC1~PC6 밖의 이름(예: pct)은 KAIST_EXTRA_LOGIN_NAMES에 같은 이름이 있을 때만 받습니다.
    extra = {n.strip().lower() for n in setting('KAIST_EXTRA_LOGIN_NAMES', '').split(',') if n.strip()}
    if not (re.fullmatch(r'pc[1-9][0-9]*', pc) or (pc in extra and re.fullmatch(r'[a-z][a-z0-9]*', pc))):
        raise ValueError('PC ID must be pc1, pc2, ... (or a name listed in KAIST_EXTRA_LOGIN_NAMES)')
    default_project = Path.home() / 'kaist_work' / pc if stack_name == 'kaist-pc' else state / 'project'
    project = (args.project or Path(setting('GPU_PROJECT_DIR', default_project))).resolve()
    weight_root = args.weights or values.get('KAIST_WEIGHTS_ROOT')
    if not weight_root and DEFAULT_WEIGHTS.is_dir():
        weight_root = DEFAULT_WEIGHTS
    if not weight_root and not args.weight and not any(k.startswith('WEIGHT_') and v for k,v in values.items()) and sys.stdin.isatty():
        weight_root = input('모든 weight가 들어 있는 폴더 (각 경로를 따로 입력하려면 Enter): ').strip()
    weights = Path(weight_root).expanduser().resolve() if weight_root else None
    ports = {name: supplied or int(setting(key, default)) for name, supplied, key, default in (
        ('ui', args.ui_port, 'UI_PORT', 18083), ('airflow', args.airflow_port, 'AIRFLOW_PORT', 18082),
        ('worker', args.worker_port, 'GPU_WORKER_PORT', 8090), ('postgres', args.postgres_port, 'POSTGRES_PORT', 15432))}
    ports['airflow-log'] = args.airflow_log_port or int(setting('AIRFLOW_LOG_PORT', ports['airflow'] + 711))
    ports['airflow-trigger-log'] = args.airflow_trigger_log_port or int(setting('AIRFLOW_TRIGGER_LOG_PORT', ports['airflow'] + 712))
    if len(set(ports.values())) != 6 or any(not 1024 <= p <= 65535 for p in ports.values()):
        raise ValueError('Six distinct ports in 1024..65535 are required')
    run(['docker', 'info'], stdout=subprocess.DEVNULL)
    run(['docker', 'compose', 'version'], stdout=subprocess.DEVNULL)
    run(['nvidia-smi', '--query-gpu=name', '--format=csv,noheader'])
    verify()
    saved_weights = {} if args.weights else values
    if not args.check:
        # 나중에 추가된 weight(HandQuery 등)가 이 PC에 없으면 NAS Weight 폴더에서 받습니다.
        values.update(fetch_missing(weights, saved_weights, nas, default_state / 'weights'))
        saved_weights = saved_weights if args.weights else values
    values.update(resolve_weights(weights, saved_weights, args.weight, interactive=sys.stdin.isatty() and not args.check))
    if args.nas or values.get('NAS_MOUNT'):
        if not (nas / 'rgbd_raw').is_dir() or not (nas / 'results').is_dir():
            raise ValueError(f'Storage must contain rgbd_raw and results: {nas}')
    ip = values.get('HOST_IP') or detect_host_ip()
    uid = setting('HOST_UID', os.getuid())
    if int(uid) == 0:
        raise ValueError('Run as your ordinary Docker-enabled user (HOST_UID must not be root)')
    arch = setting('TORCH_CUDA_ARCH_LIST', cuda_arch())
    if not arch.replace(';', ' ').split() or not all(re.fullmatch(r'[0-9]+\.[0-9]+(?:\+PTX)?', a) for a in arch.replace(';', ' ').split()):
        raise ValueError('Use numeric CUDA architectures, e.g. 8.9 or 8.9;12.0+PTX')
    worker_state = Path(setting('GPU_STATE_DIR', state / 'gpu_state')).resolve()
    worker_url = f'http://127.0.0.1:{ports["worker"]}'
    worker_secret = worker_state / 'worker/secret'
    # All clients must use the worker started by this stack, including existing configurations.
    values.update(KAIST_WSL='1' if is_wsl() else '0', COMPOSE_PROJECT_NAME=stack_name, HOST_UID=uid, HOST_IP=ip, PC_ID=pc, PC_LABEL=setting('PC_LABEL', pc),
                  STACK_STATE_DIR=str(state), NAS_MOUNT=str(nas),
                  # 저장한 RAW 폴더(예: 시험 스택의 TEST/Set)는 유지하고, --nas로 저장소를 바꿀 때만 <저장소>/rgbd_raw로 다시 정합니다.
                  NAS_RAW_HOST_PATH=str(nas / 'rgbd_raw') if args.nas else setting('NAS_RAW_HOST_PATH', nas / 'rgbd_raw'),
                  NAS_GID=str(args.nas_gid if args.nas_gid is not None else setting('NAS_GID', ((nas / 'results').stat().st_gid if (nas / 'results').exists() else os.getgid()))),
                  GPU_PROJECT_DIR=str(project), GPU_STATE_DIR=str(worker_state),
                  GPU_LOCK_FILE=setting('GPU_LOCK_FILE', worker_state / 'worker/gpu_4090_a.lock'),
                  KAIST_WEIGHTS_ROOT=str(weights) if weights else '', TORCH_CUDA_ARCH_LIST=arch,
                  WORKER_URL=worker_url, WORKER_SECRET_FILE=str(worker_secret),
                  UI_PORT=str(ports['ui']), AIRFLOW_PORT=str(ports['airflow']),
                  GPU_WORKER_PORT=str(ports['worker']), POSTGRES_PORT=str(ports['postgres']),
                  AIRFLOW_LOG_PORT=str(ports['airflow-log']), AIRFLOW_TRIGGER_LOG_PORT=str(ports['airflow-trigger-log']),
                  UI_BIND=setting('UI_BIND', '0.0.0.0'), AIRFLOW_BIND=setting('AIRFLOW_BIND', '0.0.0.0'),
                  KAIST_UI_ALLOWED_HOSTS=f'{ip}:{ports["ui"]},127.0.0.1:{ports["ui"]},localhost:{ports["ui"]}',
                  KAIST_AIRFLOW_PUBLIC_URL=f'http://{ip}:{ports["airflow"]}',
                  POSTGRES_PASSWORD=setting('POSTGRES_PASSWORD', secrets.token_hex(32)),
                  AIRFLOW_JWT_SECRET=setting('AIRFLOW_JWT_SECRET', secrets.token_hex(32)))
    env = {**os.environ, **values}
    # Use explicit environment values even during first install, before the file exists.
    compose = ['docker', 'compose', '--env-file', str(env_file if env_file.exists() else Path('/dev/null'))]
    run(compose + ['config', '--quiet'], env=env)
    # A native service or another Compose project must never be stopped implicitly.
    running = subprocess.check_output(compose + ['ps', '--services', '--status', 'running'], env=env, text=True).split()
    for name, port in ports.items():
        service = 'gpu-worker' if name == 'worker' else ('airflow' if name.startswith('airflow') else name)
        with socket.socket() as sock:
            sock.settimeout(1)
            if sock.connect_ex(('127.0.0.1', port)) == 0 and service not in running:
                raise ValueError(f'Port {port} is already in use outside this stack. Select --{name}-port or explicitly stop the existing service.')
    if any('\n' in v or '\r' in v or "'" in v for v in values.values()):
        raise ValueError('Configuration values cannot contain newlines or single quotes')
    if args.check:
        print('Preflight passed. No files or services changed.')
        return
    for directory in (state / 'state', state / 'intake_state', state / 'config', state / 'secrets', worker_state / 'worker/jobs', project, nas / 'rgbd_raw', nas / 'results'):
        directory.mkdir(parents=True, exist_ok=True)
    lock = Path(values['GPU_LOCK_FILE'])
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.touch(exist_ok=True)
    for path in (state / 'secrets/ui_password', worker_secret):
        if path.exists() and not path.read_text().strip():
            raise ValueError(f'Empty authentication file: {path}; restore it before starting')
        if not path.exists():
            with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'w') as f:
                f.write(secrets.token_hex(24) + '\n')
    registry = {'workers': [dict(id='gpu_4090_a', label=values['PC_LABEL'], enabled=True,
                                dag_id='kaist_direct_pipeline_4090', pool='gpu_4090_a',
                                env_prefix='KAIST_PC1', url=worker_url, review_dag='kaist_revising_gpu_4090_a')]}
    (state / 'config/workers.json').write_text(json.dumps(registry, ensure_ascii=False, indent=2) + '\n')
    # Quote values so Compose does not interpolate secrets or paths a second time.
    env_file.parent.mkdir(parents=True, exist_ok=True)
    temp = env_file.with_name(env_file.name + '.tmp')
    with os.fdopen(os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), 'w') as f:
        f.write(''.join(f"{k}='{v}'\n" for k, v in values.items()))
    temp.chmod(0o600)
    temp.replace(env_file)
    compose = ['docker', 'compose', '--env-file', str(env_file)]
    # repro/update_stack.py는 빌드 진행도를 읽으려고 plain 출력을 요청합니다.
    if os.environ.get('KAIST_COMPOSE_PROGRESS'):
        compose[2:2] = ['--progress', os.environ['KAIST_COMPOSE_PROGRESS']]
    if args.configure_only:
        print(f'Configuration ready: {env_file}')
        return
    if args.gpu_check_only:
        phase('check')
        # 빌드한 GPU 이미지가 지금 돌고 있는 GPU Worker 이미지와 같으면(층이 모두 캐시) 이미 점검을 통과해 배포된 이미지입니다.
        # GPU를 실제로 쓰는 점검(작업이 끝날 때까지 대기 포함)을 다시 하지 않습니다.
        built, running = same_gpu_image(compose, env)
        if built and built == running:
            print(f'GPU self-check skipped: built image {built[7:19]} is the one already running (checked when deployed).')
            return
        gpu_check(compose, env, worker_state / 'worker/jobs')
        print('GPU self-check passed.')
        return
    services = args.services or []
    if not args.skip_build:
        phase('build')
        run(compose + ['build', *services], env=env)
        if not args.no_gpu_check:
            # Exercise GPU packages, model assets, rendering and NAS before bringing the UI online.
            phase('check')
            gpu_check(compose, env, worker_state / 'worker/jobs')
    if args.build_only:
        print('Images built and checked. Running services were not restarted.')
        return
    phase('restart')
    run(compose + ['up', '-d', '--wait', '--wait-timeout', '600', *(['--no-deps', *services] if services else [])], env=env)
    phase('verify')
    run([sys.executable, str(ROOT / 'repro/check_ui.py'), '--env-file', str(env_file)], env=env)
    if stack_name == 'kaist-pc':
        record_deployed()
        # GitHub 업데이트 타이머(관리자 대시보드의 '업데이트' 요청을 처리). 실패해도 설치는 성공으로 둡니다.
        if not args.skip_build and subprocess.run(['systemctl', '--user', 'is-enabled', 'kaist-update.timer'],
                                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode:
            if subprocess.run([str(ROOT / 'repro/install_updater.sh')]).returncode:
                print('Update timer was not installed; run repro/install_updater.sh manually.', file=sys.stderr)
    run(compose + ['ps'], env=env)
    print(f'UI ready: http://{ip}:{ports["ui"]}/')
    print(f'Login: operator; password file: {state / "secrets/ui_password"}')
    print(f'Airflow admin password file: {state / "state/simple_auth_manager_passwords.json.generated"}')


if __name__ == '__main__':
    try:
        main()
    except (ValueError, OSError, subprocess.CalledProcessError) as exc:
        print(f'Start failed: {exc}', file=sys.stderr)
        sys.exit(1)
