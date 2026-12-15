"""마법봉 메모리·시간 절약: 사진/이름 특징 재사용, 미리 올리기(warm)가 작업을 방해하지 않는지 확인합니다(GPU·SAM3 없이)."""
import ast, os, subprocess, sys, tempfile, threading, time, types, unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SERVER = ROOT / 'worker/app/worker/sam_wand_server.py'
SERVICE = ROOT / 'worker/app/worker/worker_service.py'


def pick(path, names, ns):
    """파일에서 고른 함수·클래스·상수만 실행합니다(모델 로딩이나 FastAPI 없이)."""
    body = [n for n in ast.parse(path.read_text()).body
            if getattr(n, 'name', None) in names or (isinstance(n, ast.Assign) and getattr(n.targets[0], 'id', None) in names)]
    exec(compile(ast.Module(body, []), str(path), 'exec'), ns)
    return types.SimpleNamespace(**{n: ns[n] for n in names})


class Caches(unittest.TestCase):
    def setUp(self):
        self.calls = []
        enc = types.SimpleNamespace(to=lambda d: self.calls.append(('enc', d)))
        self.bb = types.SimpleNamespace(
            language_backbone=enc,
            forward_image=lambda x, **k: self.calls.append(('img', x)) or {'x': x},
            forward_text=lambda c, **k: self.calls.append(('txt', tuple(c))) or {'t': tuple(c)})
        model = types.SimpleNamespace(device='gpu', detector=types.SimpleNamespace(backbone=self.bb))
        self.m = pick(SERVER, ['FEATURES', 'TEXTS', 'MAX_TEXTS', 'install_caches', 'use_image'], {'os': os, 'LEAN': True})
        self.m.install_caches(model)

    def images(self):
        return [c for c in self.calls if c[0] == 'img']

    def test_image_reused_until_it_changes(self):
        with tempfile.TemporaryDirectory() as d:
            a, b = Path(d, 'a.png'), Path(d, 'b.png')
            a.write_bytes(b'1'); b.write_bytes(b'2')
            self.m.use_image(str(a))
            first = self.bb.forward_image('A')
            first['extra'] = 1                                      # 받은 쪽이 사전을 고쳐도 캐시는 그대로
            self.m.use_image(str(a))
            self.assertEqual(self.bb.forward_image('A'), {'x': 'A'})
            self.assertEqual(len(self.images()), 1)
            self.m.use_image(str(b)); self.bb.forward_image('B')
            self.assertEqual(len(self.images()), 2)
            b.write_bytes(b'changed'); self.m.use_image(str(b))     # 같은 경로라도 파일이 바뀌면 다시 계산
            self.assertEqual(self.bb.forward_image('B2'), {'x': 'B2'})

    def test_video_never_cached(self):
        self.m.use_image(None)
        for f in (1, 2):
            self.assertEqual(self.bb.forward_image(f), {'x': f})
        self.assertIsNone(self.m.FEATURES['out'])

    def test_text_encoder_only_on_gpu_for_new_names(self):
        for _ in range(2):
            self.assertEqual(self.bb.forward_text(['hand']), {'t': ('hand',)})
        self.assertEqual(self.calls, [('enc', 'gpu'), ('txt', ('hand',)), ('enc', 'cpu')])
        for i in range(self.m.MAX_TEXTS + 5):
            self.bb.forward_text([f'n{i}'])
        self.assertEqual(len(self.m.TEXTS), self.m.MAX_TEXTS)


class Warm(unittest.TestCase):
    def setUp(self):
        self.free, self.slot, self.launched, self.ram = 9000, (False, None), [], 9
        hold = types.SimpleNamespace(close=lambda: None)
        slots = types.SimpleNamespace(acquire_wand=lambda p, u: self.slot, wait_wand=lambda p: hold, mark_wand_loaded=lambda p: hold)
        old = sys.modules.get('gpu_slots'); sys.modules['gpu_slots'] = slots
        self.addCleanup(lambda: sys.modules.__setitem__('gpu_slots', old) if old else sys.modules.pop('gpu_slots'))
        ns = {'threading': types.SimpleNamespace(Lock=threading.Lock, Thread=lambda **k: types.SimpleNamespace(start=lambda: None)),
              'time': time, 'WORKER_ROOT': Path('/nonexistent'), 'WAND_MIN_FREE_MB': 4096, 'WAND_PARK': 1800, 'WAND_PARK_MIN_RAM_MB': 1, 'ram_free_mb': lambda: self.ram,
              'HTTPException': RuntimeError, 'gpu_free_mb': lambda u=None: self.free,
              'wand_preempt': lambda *a: self.fail('미리 올리기가 작업을 멈추면 안 됩니다')}
        self.w = pick(SERVICE, ['Wand'], ns).Wand()
        self.real_launch = self.w._launch; self.w._park = lambda cfg: None
        self.w._launch = lambda cfg, path: (self.launched.append(1),
                                            setattr(self.w, 'proc', types.SimpleNamespace(poll=lambda: None)))

    def test_loads_once_when_free(self):
        self.assertTrue(self.w.warm({})); self.assertTrue(self.w.warm({}))
        self.assertEqual(len(self.launched), 1)

    def test_skips_when_gpu_busy(self):
        self.free = 3000
        self.assertFalse(self.w.warm({}))
        self.free, self.slot = 9000, (True, None)                   # SAM 자리가 없는 GPU
        self.assertFalse(self.w.warm({}))
        self.assertFalse(self.launched)
        self.assertFalse(self.w.lock.locked())

    def test_does_not_queue_behind_a_click(self):
        with self.w.lock:
            self.assertFalse(self.w.warm({}))

    def test_failed_launch_cleans_up(self):
        self.w._launch = lambda *a: (_ for _ in ()).throw(RuntimeError('x'))
        with self.assertRaises(RuntimeError):
            self.w.warm({})
        self.assertFalse(self.w.lock.locked()); self.assertIsNone(self.w.proc)


FAKE = '''import sys
if '--park' in sys.argv:
    if not sys.stdin.readline(): sys.exit(0)
    if 'broken' in sys.argv: sys.exit(1)
print('{"ready": true}', flush=True)
for line in sys.stdin: print('{"ok": true}', flush=True)
'''


class Park(Warm):
    """RAM 대기: 대기 프로세스를 그대로 GPU로 올려 쓰고, 안 되면 새로 띄웁니다."""
    def setUp(self):
        super().setUp()
        self.w._launch = self.real_launch; del self.w._park
        self.spawned, self.extra = [], []
        def spawn(cfg, *args):
            self.spawned.append(args)
            return subprocess.Popen([sys.executable, '-c', FAKE, *args, *self.extra], stdin=subprocess.PIPE,
                                    stdout=subprocess.PIPE, text=True, bufsize=1)
        self.w._spawn = spawn
        self.w.__class__._start.__globals__['subprocess'] = subprocess
        self.addCleanup(self.w._unpark); self.addCleanup(self.w._stop)

    def test_parked_model_is_used(self):
        self.w.park({}); self.w.park({})
        spare = self.w.spare
        self.assertTrue(self.w.warm({}))
        self.assertIs(self.w.proc, spare); self.assertIsNone(self.w.spare)
        self.assertEqual(self.spawned, [('--park',)])
        self.w.park({})                                             # 이미 떠 있으면 더 띄우지 않음
        self.assertIsNone(self.w.spare)

    def test_broken_spare_falls_back(self):
        self.extra = ['broken']; self.w.park({}); self.extra = []
        self.assertTrue(self.w.warm({}))
        self.assertEqual(self.spawned, [('--park',), ()]); self.assertIsNone(self.w.spare)

    def test_little_ram_means_no_parking(self):
        self.ram = 0; self.w.park({})
        self.assertIsNone(self.w.spare)

    def test_parked_again_after_track(self):
        self.w._call = lambda cfg, req: {'ok': True}
        self.w.call({}, {}, stop_after=True)
        self.assertIsNone(self.w.proc); self.assertIsNotNone(self.w.spare)

    def test_loads_once_when_free(self):
        self.assertTrue(self.w.warm({})); self.assertTrue(self.w.warm({}))
        self.assertEqual(self.spawned, [()])

    def test_skips_when_gpu_busy(self):
        self.free = 3000
        self.assertFalse(self.w.warm({}))
        self.assertEqual(self.spawned, [('--park',)])               # GPU가 바쁘면 RAM에만 준비


if __name__ == '__main__':
    unittest.main()
