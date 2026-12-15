"""빠른 추적 연결(track_fast_hook): 07_track.py가 띄우는 명령만 바꾸고, 실패하면 원본으로 돌아가는지 봅니다. GPU 불필요."""
import json, subprocess, sys, tempfile, unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'worker/app/dags'))
import track_fast_hook as hook

FAKE = '''import json, sys, pathlib
for line in sys.stdin:
    job = json.loads(line); mode = pathlib.Path(sys.argv[-1]).name
    if mode == 'die': sys.exit(3)
    if mode == 'fail': print(json.dumps({'ok': False, 'error': 'OOM'}), flush=True); continue
    if mode == 'slow': import time; time.sleep(30)
    pathlib.Path(job['out']).write_text('fast'); print(json.dumps({'ok': True, 'result': {'points': 1}}), flush=True)
'''
ORIGINAL = '''import argparse, pathlib
p = argparse.ArgumentParser()
for k in ('base_path', 'case_name', 'obj_id', 'out_dir', 'cameras', 'cotracker_repo'): p.add_argument('--' + k)
p.add_argument('--no_viz', action='store_true'); a = p.parse_args()
(pathlib.Path(a.base_path) / a.case_name / a.out_dir / f'{a.cameras}.npz').write_text('original')
'''


class HookTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        for d in ('data_process', 'ep/logs', 'ep/_resume', 'view/ep_1/cotracker'): (self.root / d).mkdir(parents=True)
        self.script = self.root / 'data_process/track_object.py'; self.script.write_text(ORIGINAL)
        engine = self.root / 'engine.py'; engine.write_text(FAKE)
        p = patch.object(hook, 'ENGINE', engine); p.start(); self.addCleanup(p.stop)
        self.log = self.root / 'ep/logs/cotracker_camera_0.log'
        self.out = self.root / 'view/ep_1/cotracker/0.npz'

    def command(self, original=None, camera=0):
        return [sys.executable, '-u', str(original or self.script), '--base_path', str(self.root / 'view'), '--case_name', 'ep_1', '--obj_id', '0',
                '--out_dir', 'cotracker', '--cameras', str(camera), '--cotracker_repo', '/repo', '--no_viz']

    def run_job(self, enabled=True, mode='ok'):
        h = hook.Hook(enabled); self.addCleanup(h.close)
        real = hook.Server.__init__
        def start(server, spec, cwd, env, log):  # 가짜 엔진의 동작은 마지막 인자로 고릅니다
            real(server, {**spec, 'original': str(Path(spec['original']).with_name(mode))}, cwd, env, log)
        with patch.object(hook.Server, '__init__', start), self.log.open('a') as stream:
            job = h.popen(self.command(), stdout=stream, stderr=subprocess.STDOUT)
            code = job.wait(timeout=20)
        return h, code, json.loads((self.root / 'ep/_resume/engine_cotracker_camera_0.json').read_text())

    def test_fast_engine_is_used_and_recorded(self):
        h, code, record = self.run_job()
        self.assertEqual((code, self.out.read_text(), record['engine']), (0, 'fast', 'engine.py'))
        self.assertEqual(record['original_sha256'], hook._sha(self.script))
        first = h.server
        with self.log.open('a') as stream:
            self.assertEqual(h.popen(self.command(), stdout=stream).wait(timeout=20), 0)
        self.assertIs(h.server, first)  # 모델(프로세스)은 한 번만

    def test_failure_or_crash_falls_back_to_original(self):
        for mode in ('fail', 'die'):
            with self.subTest(mode):
                h, code, record = self.run_job(mode=mode)
                self.assertEqual((code, self.out.read_text(), record['engine']), (0, 'original', 'track_object.py'))
                self.assertTrue(record['reason']); self.assertTrue(h.disabled); self.assertIsNone(h.server)

    def test_switch_off_runs_original(self):
        h, code, record = self.run_job(enabled=False)
        self.assertEqual((code, self.out.read_text(), record['engine']), (0, 'original', 'track_object.py'))

    def test_timeout_polls_and_terminate_stops_engine(self):
        h = hook.Hook(True); (self.root / 'slow').touch()
        with self.log.open('a') as stream, patch.object(hook, 'parse', lambda c, p=hook.parse: {**p(c), 'original': str(self.root / 'slow')}):
            job = h.popen(self.command(), stdout=stream)
            with self.assertRaises(subprocess.TimeoutExpired): job.wait(timeout=.2)
            process = h.server.process
            job.terminate()
        self.assertIsNotNone(process.poll())

    def test_sigterm_does_not_restart_original(self):
        h = hook.Hook(True); (self.root / 'slow').touch()
        with self.log.open('a') as stream, patch.object(hook, 'parse', lambda c, p=hook.parse: {**p(c), 'original': str(self.root / 'slow')}):
            job = h.popen(self.command(), stdout=stream)
            h.server.process.terminate()
            self.assertEqual(job.wait(timeout=20), -15)
        self.assertIsNone(job.fallback); self.assertFalse(self.out.exists())

    def test_other_commands_and_changed_settings_are_untouched(self):
        self.assertIsNone(hook.parse([sys.executable, 'tracking_worker.py', 'validate']))
        self.assertIsNone(hook.parse(self.command() + ['--seed_spacing', '5']))
        self.assertIsNone(hook.parse('echo 1'))
        with patch.object(subprocess, 'Popen', hook.Hook(True).popen):
            self.assertEqual(subprocess.run([sys.executable, '-c', 'print(1)'], capture_output=True, text=True).stdout, '1\n')

    def test_native_command_shape_still_matches(self):
        """07_track.py의 명령이 바뀌면 parse가 원본으로 넘기므로, 조용히 느려지지 않게 여기서 잡습니다."""
        text = (ROOT / 'pipeline/current/project/00_scripts/07_track.py').read_text()
        self.assertIn("'--base_path',tmp,'--case_name',case.name,'--obj_id',str(obj),'--out_dir',group,'--cameras',str(camera),'--cotracker_repo',str(repo),'--no_viz'", text)
        contract = (ROOT / 'pipeline/current/project/00_scripts/tracking_contract.py').read_text()
        self.assertIn("'seed_spacing':3.,'max_pts_per_seed':4000,'cov_dilate':7,'gap_min_area':600,'cooldown':4,'min_track_frames':8", contract)

    def test_preflight_does_not_wait_for_a_gpu_slot(self):
        text = (ROOT / 'worker/app/worker/runner.py').read_text()
        line = next(x for x in text.splitlines() if x.startswith('NO_GPU_STAGES='))
        self.assertIn("'preflight'", line)
        self.assertNotIn("'track'", line)


if __name__ == '__main__':
    unittest.main()
