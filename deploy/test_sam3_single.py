"""RTX 4090에서는 SAM3 단계를 한 번에 1개만 실행하고, 그동안 다른 GPU 단계는 남은 슬롯에서 함께 실행됩니다.
RTX 5090에서는 SAM3 2개까지 실행하되 마법봉이 그중 한 자리를 함께 씁니다.

실제 runner.py·gpu_slots.py를 임시 폴더에 복사하고 어댑터(kaist_runtime.py)만 가짜로 바꿔 실행합니다.
  python3 -m unittest deploy/test_sam3_single.py
"""
import json, os, shutil, subprocess, sys, tempfile, time, unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ADAPTER = """import sys,time
from pathlib import Path
log=Path(__file__).resolve().parent/'order.log'
def note(word):
    with log.open('a') as f:f.write(f'{word} {sys.argv[1]} {sys.argv[2]}\\n')
note('begin');time.sleep(2);note('end')
print('true')
"""


class Sam3Single(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        for d in ('worker', 'dags', 'config'):
            (self.tmp / d).mkdir()
        for name in ('runner.py', 'gpu_slots.py'):
            shutil.copy(ROOT / 'worker/app/worker' / name, self.tmp / 'worker' / name)
        shutil.copy(ROOT / 'worker/app/dags/pipeline_progress.py', self.tmp / 'dags')
        (self.tmp / 'dags/kaist_runtime.py').write_text(ADAPTER)
        (self.tmp / 'config/gpu_4090_a.json').write_text('{}')
        self.env = {**os.environ, 'KAIST_SAM3_SLOTS': '1'}

    def act(self, action, req):
        r = subprocess.run([sys.executable, 'runner.py', action], input=json.dumps(req), cwd=self.tmp / 'worker',
                           capture_output=True, text=True, check=True, env=self.env)
        return json.loads(r.stdout)

    def req(self, stage, ep):
        return {'stage': stage, 'episode': ep, 'run_id': 'r1', 'sam_prompt': '', 'sam_scene': '2d', 'sam_confirmed': False}

    def finish(self, jobs, seconds=30):
        end = time.time() + seconds
        while time.time() < end:
            states = [self.act('status', self.req(*j))['state'] for j in jobs]
            if all(s == 'success' for s in states):
                return
            self.assertNotIn('failed', states)
            time.sleep(0.2)
        self.fail('시간 안에 끝나지 않았습니다')

    def spans(self):
        out, open_ = {}, {}
        for i, line in enumerate((self.tmp / 'dags/order.log').read_text().splitlines()):
            word, stage, ep = line.split()
            if word == 'begin':
                open_[stage, ep] = i
            else:
                out[stage, ep] = (open_[stage, ep], i)
        return out

    def test_one_sam3_at_a_time_while_other_stage_runs(self):
        jobs = [('sam3', 'ep_a'), ('sam3', 'ep_b'), ('track', 'ep_c')]
        for j in jobs:
            self.act('start', self.req(*j))
        time.sleep(1)
        # 두 번째 SAM3는 순서를 기다리고(GPU 슬롯도 잡지 않음), 추적은 남은 슬롯에서 바로 실행됩니다.
        states = sorted(self.act('status', self.req('sam3', e))['state'] for e in ('ep_a', 'ep_b'))
        self.assertEqual(states, ['queued', 'running'])
        self.assertEqual(self.act('status', self.req('track', 'ep_c'))['state'], 'running')
        self.finish(jobs)
        s = self.spans()
        a, b, c = s['sam3', 'ep_a'], s['sam3', 'ep_b'], s['track', 'ep_c']
        first, second = sorted((a, b))
        self.assertLess(first[1], second[0])                 # SAM3끼리는 겹치지 않음
        self.assertLess(c[0], first[1])                      # 추적은 첫 SAM3가 끝나기 전에 시작
        logs = [p.read_text() for p in (self.tmp / 'worker/jobs').glob('*/job.log')]
        self.assertEqual(sum('다른 SAM3 작업이 끝나기를 기다립니다' in t for t in logs), 1)

    def test_waiting_jobs_start_in_arrival_order(self):
        """선착순: 같은 자리를 기다리는 작업은 먼저 온 것부터 시작합니다(SAM3 1자리, 전처리 2자리)."""
        self.env['KAIST_CPU_SLOTS'] = '1'
        eps = ['ep_' + x for x in 'dbeac']
        for ep in eps:
            for stage in ('sam3', 'prepare_raw'): self.act('start', self.req(stage, ep))
            time.sleep(0.3)
        self.finish([(s, e) for s in ('sam3', 'prepare_raw') for e in eps], 60)
        s = self.spans()
        for stage in ('sam3', 'prepare_raw'):
            self.assertEqual(sorted(eps, key=lambda e: s[stage, e][0]), eps)
        self.assertEqual(list((self.tmp / 'worker/gpu_line').iterdir()), [])   # 줄 파일은 남지 않음

    def test_preflight_does_not_wait_for_gpu(self):
        """추적 사전 검사는 GPU 자리가 모두 차 있어도 바로 끝납니다(에피소드마다 줄을 두 번 서지 않게)."""
        g = self.slots(); lock = self.tmp / 'worker/gpu_4090_a.lock'
        held = [g.acquire(lock)[0] for _ in range(g.slot_count())]
        self.addCleanup(lambda: [f.close() for f in held])
        self.act('start', self.req('preflight', 'ep_a')); self.finish([('preflight', 'ep_a')], 10)

    def test_line_rules(self):
        g = self.slots(); lock = self.tmp / 'worker/gpu.lock'
        dead = g.Line(lock, 'gpu', 1, 'hands'); dead.f.close()                  # 죽은 작업: 파일만 남고 잠금은 풀림
        hands = g.Line(lock, 'gpu', 2, 'hands'); track = g.Line(lock, 'gpu', 3, 'track'); sam = g.Line(lock, 'sam', 4, 'sam3')
        self.assertEqual((hands.ahead(), track.ahead(), sam.ahead()), (0, 1, 0))
        self.assertFalse((dead.dir / dead.me).exists())
        g.save_track_priority(lock, True, 3)                                    # 추적 우선: 추적은 추적끼리만 순서를 지킴
        self.assertEqual(track.ahead(), 0)
        g.save_track_priority(lock, False, 3)
        resumed = g.Line(lock, 'gpu', 1.5, 'track')                             # 마법봉에 양보했던 작업은 원래 순서로
        self.assertEqual((resumed.ahead(), hands.ahead()), (0, 1))
        for x in (hands, track, sam, resumed): x.close()

    def test_no_limit_runs_two_sam3_together(self):
        self.env['KAIST_SAM3_SLOTS'] = '0'
        jobs = [('sam3', 'ep_a'), ('sam3', 'ep_b')]
        for j in jobs:
            self.act('start', self.req(*j))
        self.finish(jobs)
        a, b = sorted(self.spans().values())
        self.assertLess(b[0], a[1])                          # 제한이 없으면 예전처럼 함께 실행

    def test_default_limit_follows_gpu_name(self):
        sys.path.insert(0, str(self.tmp / 'worker'))
        self.addCleanup(sys.path.remove, str(self.tmp / 'worker'))
        sys.modules.pop('gpu_slots', None)
        import gpu_slots
        os.environ.pop('KAIST_SAM3_SLOTS', None)
        for name, want in (('NVIDIA GeForce RTX 4090', 1), ('NVIDIA GeForce RTX 5090', 2), ('NVIDIA RTX A6000', None), ('', None)):
            gpu_slots.gpu_name = lambda uuid=None, name=name: name
            self.assertEqual(gpu_slots.sam_limit(), want)

    def slots(self):
        sys.path.insert(0, str(self.tmp / 'worker'))
        self.addCleanup(sys.path.remove, str(self.tmp / 'worker'))
        sys.modules.pop('gpu_slots', None)
        import gpu_slots
        return gpu_slots

    def test_wand_shares_the_second_sam3_place(self):
        # RTX 5090 설정(SAM3 2개): 마법봉이 떠 있으면 SAM3는 1개만 실행됩니다.
        self.env['KAIST_SAM3_SLOTS'] = '2'
        os.environ['KAIST_SAM3_SLOTS'] = '2'
        self.addCleanup(os.environ.pop, 'KAIST_SAM3_SLOTS', None)
        g = self.slots()
        lock = self.tmp / 'worker/gpu_4090_a.lock'
        shared, wand = g.acquire_wand(lock)
        self.assertTrue(shared and wand)
        jobs = [('sam3', 'ep_a'), ('sam3', 'ep_b')]
        for j in jobs:
            self.act('start', self.req(*j))
        time.sleep(1)
        self.assertEqual(sorted(self.act('status', self.req(*j))['state'] for j in jobs), ['queued', 'running'])
        wand.close()                                         # 마법봉을 내리면 두 번째 SAM3가 이어서 실행
        self.finish(jobs)

    def test_waiting_wand_keeps_next_sam3_out(self):
        self.env['KAIST_SAM3_SLOTS'] = '2'
        os.environ['KAIST_SAM3_SLOTS'] = '2'
        self.addCleanup(os.environ.pop, 'KAIST_SAM3_SLOTS', None)
        g = self.slots()
        lock = self.tmp / 'worker/gpu_4090_a.lock'
        for ep in ('ep_a', 'ep_b'):
            self.act('start', self.req('sam3', ep))
        time.sleep(1)
        self.assertEqual(g.acquire_wand(lock), (True, None))   # SAM3 2개 실행 중: 마법봉 자리 없음
        want = g.want_wand(lock)                             # 마법봉 대기 표시
        self.assertTrue(want and g.wand_wanted(lock))
        for ep in ('ep_c', 'ep_d'):
            self.act('start', self.req('sam3', ep))
        self.finish([('sam3', 'ep_a'), ('sam3', 'ep_b')])
        time.sleep(4)                                        # 자리가 비어도 기다리던 SAM3는 1개만 시작(마법봉 자리는 비워 둠)
        later = [('sam3', 'ep_c'), ('sam3', 'ep_d')]
        self.assertIn('queued', [self.act('status', self.req(*j))['state'] for j in later])
        unit = g.acquire_wand(lock)[1]
        self.assertTrue(unit)                                # 마법봉이 그 자리를 잡음
        want.close()
        self.assertFalse(g.wand_wanted(lock))
        unit.close()
        self.finish(later)

    def test_4090_wand_needs_no_place(self):
        os.environ['KAIST_SAM3_SLOTS'] = '1'
        self.addCleanup(os.environ.pop, 'KAIST_SAM3_SLOTS', None)
        self.assertEqual(self.slots().acquire_wand(self.tmp / 'worker/gpu_4090_a.lock'), (False, None))


class YieldLastSlotToSam3(unittest.TestCase):
    """12-08: SAM3가 GPU를 반납한 직후 대기 중인 추적 두 개가 두 자리를 다 잡아 다음 SAM3가 3~4분 서 있던 문제.
    SAM3가 아닌 단계는 'GPU 자리가 필요한 SAM3'가 있으면 마지막 자리를 잠깐 비워 둡니다."""
    def setUp(self):
        sys.path.insert(0, str(ROOT / 'worker/app/worker'))
        import gpu_slots
        self.g = gpu_slots
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.lock = self.tmp / 'gpu.lock'
        os.environ['KAIST_GPU_SLOTS'] = '2'

    def take(self, **kw):
        f, slot = self.g.acquire(self.lock, block=False, yield_to_sam=True, **kw)
        if f:
            self.addCleanup(f.close)
        return f

    def test_scenarios(self):
        t1, _ = self.g.acquire(self.lock)
        q = self.g.mark_sam_queued(self.lock)
        self.assertIsNone(self.take())                     # SAM3가 기다림 → 추적 2는 마지막 자리 양보
        sam, _ = self.g.acquire(self.lock)                 # SAM3는 그 자리를 잡음
        self.assertIsNotNone(sam)
        sam.close()
        run = self.g.mark_sam_running(self.lock)           # 다른 SAM3가 계산 중이면(4090: 다음 SAM3 어차피 대기) 양보 안 함
        f = self.take()
        self.assertIsNotNone(f)
        f.close()
        run.close()
        t1.close()
        f = self.take()                                    # 자리가 2개 비어 있으면 1개는 그대로 잡음
        self.assertIsNotNone(f)
        f.close()
        t1, _ = self.g.acquire(self.lock)
        start = time.monotonic()
        f, _ = self.g.acquire(self.lock, yield_to_sam=True, grace=1.5)   # 표시만 남고 SAM3가 안 오면 grace 뒤 잡음
        self.assertGreaterEqual(time.monotonic() - start, 1.4)
        f.close()
        q.close()
        self.assertIsNotNone(self.take())                  # 표시가 꺼지면 바로 잡음
        t1.close()

class WandFirst(unittest.TestCase):
    """마법봉 우선: 마법봉이 GPU 메모리를 기다리는 동안 새 GPU 단계·SAM3는 시작하지 않고, 표시가 꺼지면 바로 시작합니다."""
    def setUp(self):
        sys.path.insert(0, str(ROOT / 'worker/app/worker'))
        import gpu_slots
        self.g = gpu_slots
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.lock = self.tmp / 'gpu.lock'
        os.environ['KAIST_GPU_SLOTS'] = '2'
        os.environ['KAIST_SAM3_SLOTS'] = '1'
        self.addCleanup(os.environ.pop, 'KAIST_SAM3_SLOTS', None)

    def test_mark_survives_a_probe(self):
        import threading
        for mark in (self.g.want_wand, self.g.wait_wand, self.g.mark_wand_loaded):
            byte = {'want_wand': self.g.WANT_BYTE, 'wait_wand': self.g.WAND_WAIT_BYTE, 'mark_wand_loaded': self.g.WAND_ON_BYTE}[mark.__name__]
            probe = self.g._try(self.lock, byte, sam=True)                       # 다른 작업이 표시를 확인하는 순간
            threading.Timer(0.1, probe.close).start()
            f = mark(self.lock)
            self.assertIsNotNone(f, mark.__name__); f.close()

    def test_new_gpu_work_waits_for_wand(self):
        hold = self.g.wait_wand(self.lock)
        self.assertTrue(hold and self.g.wand_waiting(self.lock))
        self.assertEqual(self.g.acquire(self.lock, block=False), (None, None))   # 빈 자리가 있어도 시작하지 않음
        got = []
        import threading
        th = threading.Thread(target=lambda: got.append(self.g.acquire_sam(self.lock, poll=0.2)), daemon=True)
        th.start()
        time.sleep(0.8)
        self.assertFalse(got)                                                   # SAM3도 기다림
        hold.close()
        self.assertFalse(self.g.wand_waiting(self.lock))
        th.join(3)
        self.assertTrue(got and got[0])                                         # 표시가 꺼지면 바로 시작
        got[0].close()
        f, _ = self.g.acquire(self.lock, block=False)
        self.assertIsNotNone(f)
        f.close()


class WandShare(unittest.TestCase):
    """12-14 17:39 PC6: 마법봉이 추적을 멈춘 뒤 '마법봉 우선' 표시를 마법봉이 내려갈 때까지 쥐어, 메모리가 17GB 남아도 모든 GPU 작업이 10분 넘게 멈춤.
    추적 우선 3개 + 마법봉이 4090 메모리를 넘겨 추적 2개가 OOM으로 실패."""
    def setUp(self):
        sys.path.insert(0, str(ROOT / 'worker/app/worker'))
        import gpu_slots
        self.g = gpu_slots
        self.tmp = Path(tempfile.mkdtemp()); self.addCleanup(shutil.rmtree, self.tmp, True)
        self.lock = self.tmp / 'gpu.lock'
        os.environ['KAIST_GPU_SLOTS'] = '2'

    def take(self, stage):
        f, _ = self.g.acquire(self.lock, block=False, stage=stage)
        if f: self.addCleanup(f.close)
        return f

    def test_tracks_limited_to_gpu_slots_while_wand_loaded(self):
        self.g.save_track_priority(self.lock, True, 3, 'test')
        on = self.g.mark_wand_loaded(self.lock)
        self.assertTrue(self.g.wand_loaded(self.lock))
        self.assertTrue(self.take('track') and self.take('track'))
        self.assertIsNone(self.take('track'))                      # 마법봉이 떠 있으면 추적 전용 자리는 안 씀
        on.close()
        self.assertFalse(self.g.wand_loaded(self.lock))
        self.assertTrue(self.take('track'))                        # 내려가면 다시 3개까지

    def test_hold_released_once_memory_is_free(self):
        r = self.g.wand_hold_done
        self.assertFalse(r(5, 17000, 8192))                         # 막 뜬 직후(메모리 자리 잡는 중)는 유지
        self.assertFalse(r(60, 4000, 8192))                         # 메모리가 모자라면 유지
        self.assertFalse(r(60, None, 8192))                         # 메모리를 모르면 유지(마법봉이 내려갈 때 풂)
        self.assertTrue(r(60, 17000, 8192))                         # 충분히 남으면 풀어 멈춘 작업이 다시 돌게


class WandPreempt(unittest.TestCase):
    """마법봉 우선(작업 멈춤): GPU를 쥔 실행 중 작업을 멈춰 시작 전으로 되돌리고, 마법봉 표시가 꺼지면 다시 실행됩니다."""
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        for d in ('worker', 'dags', 'config'):
            (self.tmp / d).mkdir()
        for name in ('runner.py', 'gpu_slots.py'):
            shutil.copy(ROOT / 'worker/app/worker' / name, self.tmp / 'worker' / name)
        shutil.copy(ROOT / 'worker/app/dags/pipeline_progress.py', self.tmp / 'dags')
        (self.tmp / 'dags/kaist_runtime.py').write_text(ADAPTER.replace('time.sleep(2)', 'time.sleep(float(__import__("os").environ.get("FAKE_SECONDS","2")))'))
        (self.tmp / 'config/gpu_4090_a.json').write_text('{}')
        self.env = {**os.environ, 'KAIST_SAM3_SLOTS': '1', 'FAKE_SECONDS': '60'}
        sys.path.insert(0, str(self.tmp / 'worker'))

    def act(self, action, req):
        r = subprocess.run([sys.executable, 'runner.py', action], input=json.dumps(req), cwd=self.tmp / 'worker',
                           capture_output=True, text=True, check=True, env=self.env)
        return json.loads(r.stdout)

    def wait(self, req, ok, limit=15):
        end = time.time() + limit
        while time.time() < end:
            st = self.act('status', req)
            if ok(st):
                return st
            time.sleep(0.3)
        self.fail('state not reached: ' + json.dumps(st))

    def test_interrupted_preempt_recovers(self):
        req = {'stage': 'track', 'episode': 'ep_a', 'run_id': 'r1', 'sam_prompt': '', 'sam_scene': '2d', 'sam_confirmed': False}
        self.act('start', req)
        st = self.wait(req, lambda s: s['state'] == 'running' and s.get('gpu_slot') is not None)
        path = next(p for p in (self.tmp / 'worker/jobs').iterdir() if (p / 'status.json').exists()) / 'status.json'
        path.write_text(json.dumps({**st, 'state': 'preempting', 'progress': {'updated': time.time()}}))
        self.assertEqual(self.act('status', req)['state'], 'preempting')           # 양보하는 중
        old = {**st, 'state': 'preempting', 'progress': {'updated': time.time() - 600}}
        path.write_text(json.dumps(old))
        self.assertEqual(self.act('status', req)['state'], 'running')              # 프로세스가 살아 있음
        self.act('stop', {'run_id': 'r1', 'episode': 'ep_a'})
        path.write_text(json.dumps(old))
        self.assertEqual(self.act('status', req)['state'], 'not_started')          # 끝났음 → 다시 시작할 수 있음

    def test_preempt_and_restart(self):
        old = {'stage': 'track', 'episode': 'ep_a', 'run_id': 'r1', 'sam_prompt': '', 'sam_scene': '2d', 'sam_confirmed': False}
        new = {**old, 'episode': 'ep_b'}
        self.act('start', old)
        self.wait(old, lambda s: s['state'] == 'running' and s.get('gpu_slot') is not None)
        time.sleep(1.1)
        self.act('start', new)
        st = self.wait(new, lambda s: s['state'] == 'running' and s.get('gpu_slot') is not None)
        pid = st['pid']
        self.assertEqual(self.act('preempt', {})['preempted']['episode'], 'ep_b')   # 가장 늦게 시작한 작업부터
        st = self.act('status', new)
        self.assertEqual(st['state'], 'not_started')
        self.assertTrue(st['preempted_by_wand'])
        self.assertFalse(Path(f'/proc/{pid}').exists() and b'runner.py' in Path(f'/proc/{pid}/cmdline').read_bytes())
        self.assertEqual(self.act('preempt', {'stages': ['sam3']})['preempted'], None)   # 고른 단계만
        import gpu_slots
        hold = gpu_slots.wait_wand(self.tmp / 'worker/gpu_4090_a.lock')                   # 마법봉이 쓰는 동안
        self.act('start', new)                                                           # Airflow가 다시 시작
        time.sleep(4)
        self.assertEqual(self.act('status', new)['state'], 'queued')                     # 마법봉이 내려갈 때까지 기다림
        hold.close()
        self.wait(new, lambda s: s['state'] == 'running')
        self.act('stop', {'run_id': 'r1', 'episode': 'ep_a'})
        self.act('stop', {'run_id': 'r1', 'episode': 'ep_b'})



class TrackFirst(unittest.TestCase):
    """추적 우선 모드: 기다리는 추적이 다른 GPU 단계보다 먼저 자리를 잡고, 추적은 설정한 개수(GPU 자리 밖 전용 자리 포함)까지 함께 돕니다."""
    def setUp(self):
        sys.path.insert(0, str(ROOT / 'worker/app/worker'))
        import gpu_slots
        self.g = gpu_slots
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.lock = self.tmp / 'gpu.lock'
        os.environ['KAIST_GPU_SLOTS'] = '2'

    def take(self, stage, **kw):
        f, slot = self.g.acquire(self.lock, block=False, stage=stage, **kw)
        if f:
            self.addCleanup(f.close)
        return f

    def test_off_is_unchanged(self):
        self.assertEqual(self.g.track_priority(self.lock), {'on': False, 'slots': 3})
        a, b = self.take('track'), self.take('track')
        self.assertTrue(a and b)
        self.assertIsNone(self.take('track'))                      # 꺼져 있으면 GPU 자리 2개뿐

    def test_tracks_fill_three_and_go_first(self):
        self.g.save_track_priority(self.lock, True, 3, 'test')
        q = self.g.mark_track_queued(self.lock)                    # 추적이 기다리는 중
        self.assertIsNone(self.take('sam3'))                       # 빈 자리가 있어도 SAM3는 양보
        self.assertIsNone(self.take('reconstruct', yield_to_sam=True))
        sam_q = self.g.mark_sam_queued(self.lock)                  # SAM3가 기다려도 추적은 양보하지 않음
        t = [self.take('track', yield_to_sam=True) for _ in range(3)]
        self.assertTrue(all(t))                                    # GPU 자리 2개 + 추적 전용 1개
        self.assertIsNone(self.take('track'))                      # 설정한 3개까지
        q.close(); sam_q.close()
        for f in t:
            f.close()
        run = self.g.mark_sam_running(self.lock)                   # SAM3가 GPU에서 계산 중이면 전용 자리는 새로 안 잡음
        sam = self.take('sam3')
        self.assertTrue(sam)
        self.assertTrue(self.take('track'))
        self.assertIsNone(self.take('track'))
        run.close()
        q = self.g.mark_track_queued(self.lock)
        self.assertTrue(self.take('track'))                         # SAM3 계산이 끝나면 다시 전용 자리 사용
        q.close()
        self.g.save_track_priority(self.lock, False, 3)
        self.assertIsNone(self.take('track'))                      # 끄면 바로 예전 방식(전용 자리 없음)


class TrackFirstJobs(WandPreempt):
    """실제 runner 작업: SAM3가 먼저 대기열에 있어도 추적 우선이면 자리가 나는 대로 추적이 먼저 시작합니다."""
    test_preempt_and_restart = None   # 상속한 작업 환경만 씁니다
    def test_track_starts_before_queued_sam3(self):
        self.env['FAKE_SECONDS'] = '4'
        self.env['KAIST_SAM3_SLOTS'] = '2'
        import gpu_slots
        gpu_slots.save_track_priority(self.tmp / 'worker/gpu_4090_a.lock', True, 2)   # 전용 자리 없이 순서만 확인
        r = lambda st, ep: {'stage': st, 'episode': ep, 'run_id': 'r1', 'sam_prompt': '', 'sam_scene': '2d', 'sam_confirmed': False}
        for ep in ('ep_a', 'ep_b'):
            self.act('start', r('reconstruct', ep))
        for ep in ('ep_a', 'ep_b'):
            self.wait(r('reconstruct', ep), lambda s: s['state'] == 'running')
        self.act('start', r('sam3', 'ep_c'))
        time.sleep(1)
        self.act('start', r('track', 'ep_d'))
        self.wait(r('track', 'ep_d'), lambda s: s['state'] == 'running')
        self.assertEqual(self.act('status', r('sam3', 'ep_c'))['state'], 'queued')    # SAM3는 추적 뒤
        self.wait(r('sam3', 'ep_c'), lambda s: s['state'] == 'running', limit=20)


class WandAnySamSlot(unittest.TestCase):
    """RTX 5090(SAM3 2개): 마법봉은 SAM 자리 중 빈 아무 자리나 씁니다. 마지막 자리만 보면, 마법봉이 가장 늦게 시작한
    SAM3(첫 자리를 쥔 경우)를 멈춰도 자리를 못 잡고 나머지 SAM3까지 멈추게 됩니다."""
    def setUp(self):
        sys.path.insert(0, str(ROOT / 'worker/app/worker'))
        import gpu_slots
        self.g = gpu_slots
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.lock = self.tmp / 'gpu.lock'
        os.environ['KAIST_SAM3_SLOTS'] = '2'
        self.addCleanup(os.environ.pop, 'KAIST_SAM3_SLOTS', None)

    def test_wand_takes_first_slot_when_last_is_busy(self):
        older = self.g._try(self.lock, 1, sam=True)          # 먼저 시작한 SAM3가 마지막 자리
        self.assertTrue(older)
        self.assertEqual(self.g.acquire_wand(self.lock)[1] is None, False)   # 첫 자리가 비어 있으면 마법봉이 잡음
        older.close()

    def test_still_limited_to_two(self):
        a, b = self.g._try(self.lock, 0, sam=True), self.g._try(self.lock, 1, sam=True)
        self.assertEqual(self.g.acquire_wand(self.lock), (True, None))       # SAM3 2개면 자리 없음
        a.close(); b.close()
