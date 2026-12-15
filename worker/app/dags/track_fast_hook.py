"""07_track.py가 카메라·대상마다 띄우는 track_object.py 8번을, 모델을 한 번만 올린 track_fast.py 서버 하나로 바꿉니다.

episode_cli.py가 07_track.py를 실행할 때만 켭니다. 07_track.py·track_object.py와 contract는 그대로이므로 이미 끝난 추적은
계속 유효하고, 재개·검증·영수증·QC도 원본 코드가 그대로 합니다. 새 엔진은 같은 결과를 더 빨리 내는 용도로만 씁니다.
- KAIST_TRACK_FAST=0: 예전 방식(원본 프로세스 8번)
- 새 엔진이 어떤 이유로든 실패하면 엔진을 내리고 그 작업부터 원본으로 다시 계산합니다.
- 실제로 쓴 엔진은 <에피소드>/_resume/engine_<작업>.json에 남깁니다(contract에는 원본 해시만 있음).
"""
import atexit, hashlib, json, os, select, signal, subprocess, sys, time
from pathlib import Path

ENGINE = Path(__file__).resolve().with_name('track_fast.py')
_real_popen = subprocess.Popen


def _sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def parse(command):
    """07_track.py가 만든 track_object.py 명령 → (원본 경로, 작업). 모르는 모양이면 None(원본 그대로 실행)."""
    if not isinstance(command, (list, tuple)):
        return None
    command = [str(c) for c in command]
    script = next((i for i, c in enumerate(command) if c.endswith('/data_process/track_object.py')), None)
    if script is None:
        return None
    rest, flags = command[script + 1:], {}
    if '--no_viz' not in rest:
        return None
    rest.remove('--no_viz')
    if len(rest) % 2:
        return None
    flags = dict(zip(rest[::2], rest[1::2]))
    if set(flags) != {'--base_path', '--case_name', '--obj_id', '--out_dir', '--cameras', '--cotracker_repo'}:
        return None  # 시딩 설정 등을 바꾼 호출은 원본에 맡깁니다.
    case = Path(flags['--base_path']) / flags['--case_name']
    camera = int(flags['--cameras'])
    return {'python': command[0], 'original': command[script], 'repo': flags['--cotracker_repo'],
            'job': {'case': str(case), 'obj': int(flags['--obj_id']), 'camera': camera,
                    'out': str(case / flags['--out_dir'] / f'{camera}.npz')}}


class Stopped(Exception):
    """강제 종료·마법봉 양보로 엔진이 SIGTERM을 받음: 실패가 아니므로 원본으로 다시 계산하지 않습니다."""


class Server:
    def __init__(self, spec, cwd, env, log):
        self.buffer = b''
        self.process = _real_popen([spec['python'], '-u', str(ENGINE), '--serve', '--repo', spec['repo'], '--original', spec['original']],
                                   cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=log)

    def send(self, job):
        self.process.stdin.write((json.dumps(job) + '\n').encode())
        self.process.stdin.flush()

    def receive(self, timeout):
        """응답 dict. 시간 안에 없으면 None, 서버가 죽었으면 예외."""
        deadline = None if timeout is None else time.monotonic() + timeout
        fd = self.process.stdout.fileno()
        while b'\n' not in self.buffer:
            left = None if deadline is None else max(0, deadline - time.monotonic())
            if not select.select([fd], [], [], left)[0]:
                return None
            chunk = os.read(fd, 65536)
            if not chunk:
                code = self.process.wait()
                if code == -signal.SIGTERM:
                    raise Stopped
                raise RuntimeError(f'추적 엔진이 종료됨 (exit={code})')
            self.buffer += chunk
        line, self.buffer = self.buffer.split(b'\n', 1)
        return json.loads(line)

    def close(self):
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
        self.process.stdin.close()
        self.process.stdout.close()


class Job:
    """07_track.run_logged가 쓰는 Popen 모양(wait·terminate·kill)만 흉내 냅니다."""
    def __init__(self, hook, spec, command, kwargs):
        self.hook, self.spec, self.command, self.kwargs = hook, spec, command, kwargs
        self.log, self.fallback, self.returncode = kwargs['stdout'], None, None
        try:
            if hook.server is None:
                hook.server = Server(spec, kwargs.get('cwd'), kwargs.get('env'), self.log)
            hook.server.send({**spec['job'], 'log': self.log.name})
        except Exception as ex:
            self._fall_back(ex)

    def _fall_back(self, ex):
        self.hook.disabled = True
        self.hook.close()  # 원본이 쓸 GPU 메모리부터 돌려줍니다.
        self.log.write(f'[빠른 추적] 실패 → 원본 방식으로 다시 계산합니다: {ex}\n')
        self.log.flush()
        self.hook.record(self.log, self.spec, {'engine': 'track_object.py', 'reason': str(ex)[:500]})
        self.fallback = _real_popen(self.command, **self.kwargs)

    def wait(self, timeout=None):
        if self.fallback is None and self.returncode is None:
            try:
                answer = self.hook.server.receive(timeout)
                if answer is not None and not answer.get('ok'):
                    raise RuntimeError(answer.get('error', '알 수 없는 오류'))
            except Stopped:
                self.returncode = -signal.SIGTERM
                return self.returncode
            except Exception as ex:
                self._fall_back(ex)
            else:
                if answer is None:
                    raise subprocess.TimeoutExpired(self.command, timeout)
                self.hook.record(self.log, self.spec, {'engine': ENGINE.name, 'engine_sha256': self.hook.engine_sha, **answer['result']})
                self.returncode = 0
        if self.fallback is not None:
            self.returncode = self.fallback.wait(timeout=timeout)
        return self.returncode

    def poll(self):
        try:
            return self.wait(timeout=0)
        except subprocess.TimeoutExpired:
            return None

    def terminate(self):
        self.fallback.terminate() if self.fallback is not None else self.hook.close()

    def kill(self):
        self.fallback.kill() if self.fallback is not None else self.hook.close()


class Hook:
    def __init__(self, enabled):
        self.disabled, self.server = not enabled, None
        self.engine_sha = _sha(ENGINE) if enabled else None

    def record(self, log, spec, value):
        """07_track의 로그 위치(<에피소드>/logs/<작업>.log)로 에피소드 폴더를 찾아 기록합니다."""
        path = Path(log.name)
        target = path.parent.parent / '_resume' / f'engine_{path.stem}.json'
        try:
            value = {**value, 'original_sha256': _sha(spec['original']), 'recorded_at': time.strftime('%Y-%m-%dT%H:%M:%S%z')}
            tmp = target.with_suffix('.tmp')
            tmp.write_text(json.dumps(value, indent=2, ensure_ascii=False))
            tmp.replace(target)
        except OSError as ex:
            print('추적 엔진 기록 실패:', ex, file=sys.stderr)

    def popen(self, command, *args, **kwargs):
        spec = parse(command)
        if spec is None or args or not hasattr(kwargs.get('stdout'), 'name'):
            if isinstance(command, (list, tuple)) and any(str(c).endswith('tracking_preview.py') for c in command):
                self.close()  # 추적이 끝나면 검수 영상을 만드는 동안 GPU 메모리를 쥐고 있지 않습니다.
            return _real_popen(command, *args, **kwargs)
        if self.disabled:
            self.record(kwargs['stdout'], spec, {'engine': 'track_object.py'})
            return _real_popen(command, **kwargs)
        return Job(self, spec, command, kwargs)

    def close(self):
        server, self.server = self.server, None
        if server is not None:
            server.close()


def install():
    hook = Hook(os.environ.get('KAIST_TRACK_FAST', '1') != '0')
    subprocess.Popen = hook.popen
    atexit.register(hook.close)
    return hook
