"""검수 프레임 사진: 상주 프로세스가 예전 방식과 같은 사진을 주고, 오류·비정상 종료에도 안전한지 확인합니다."""
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
try:
    from PIL import Image
except ImportError:
    Image = None

SCRIPT = REPO / 'worker/app/review/review_backend.py'
FAKE_REVIEW = '''
from pathlib import Path
def root(project, ep): return project/ep
def source(d): return d/'prepared'
def require_basis(d, draft):
    with (d/'checks').open('a') as f: f.write('x')
    if (d/'changed').exists(): raise ValueError('입력이 변경됐습니다')
'''


@unittest.skipIf(Image is None, 'Pillow 없음')
class ReviewImageTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name); self.scripts = self.tmp / 'scripts'; self.scripts.mkdir()
        (self.scripts / 'mask_review.py').write_text(FAKE_REVIEW)
        self.ep = self.tmp / 'project/ep_1'
        for cam in range(4):
            (self.ep / f'prepared/color/{cam}').mkdir(parents=True)
            for frame in range(3):
                Image.new('RGB', (32, 16), (cam * 60, frame * 80, 9)).save(self.ep / f'prepared/color/{cam}/{frame}.png')
        (self.ep / 'prepared/metadata.json').write_text('{"frame_num": 3}')
        (self.ep / 'review/draft/mask/0/0').mkdir(parents=True)
        (self.ep / 'review/draft/basis.json').write_text('{}')
        self.mask(255)
        self.config = self.tmp / 'config.json'
        self.config.write_text(json.dumps({'scripts_dir': str(self.scripts), 'project_dir': str(self.tmp / 'project')}))
        self.addCleanup(self.stop)

    def mask(self, value):
        Image.new('L', (32, 16), value).save(self.ep / 'review/draft/mask/0/0/0.png')

    def servers(self):
        out = subprocess.run(['pgrep', '-f', f'serve --config {self.config}'], capture_output=True, text=True).stdout
        return {int(x) for x in out.split()}

    def stop(self):
        for pid in self.servers(): os.kill(pid, signal.SIGKILL)
        end = time.time() + 5
        while self.servers() and time.time() < end: time.sleep(.02)

    def ask(self, cam=0, frame=0):
        r = subprocess.run([sys.executable, SCRIPT, 'image', '--config', self.config, '--episode', 'ep_1', '--cam', str(cam),
                            '--frame', str(frame), '--object-color', 'ff0000'], capture_output=True, timeout=30)
        return r.returncode == 0, r.stdout if r.returncode == 0 else r.stderr

    def warm(self):
        self.ask()
        end = time.time() + 5
        while len(self.servers()) < 4 and time.time() < end: time.sleep(.02)
        self.assertEqual(len(self.servers()), 4)
        (self.ep / 'checks').unlink()

    def test_same_bytes_with_and_without_server(self):
        direct = self.ask(2, 1); self.assertTrue(direct[0]); self.warm()
        self.assertEqual(self.ask(2, 1), direct)
        self.assertNotEqual(self.ask(1, 1), direct)

    def test_saved_mask_shows_immediately(self):
        self.warm(); before = self.ask()[1]; self.mask(0)
        self.assertNotEqual(self.ask()[1], before)

    def test_basis_is_not_rechecked_for_every_image(self):
        self.warm()
        for _ in range(12): self.assertTrue(self.ask(1, 1)[0])
        self.assertLessEqual(len((self.ep / 'checks').read_text()), 4)   # 상주 프로세스마다 한 번까지만

    def test_errors_are_reported_and_not_cached(self):
        self.warm(); (self.ep / 'changed').touch()
        for _ in range(5):
            ok, text = self.ask(); self.assertFalse(ok); self.assertIn('변경', text.decode())
        (self.ep / 'changed').unlink()
        self.assertTrue(self.ask()[0]); self.assertFalse(self.ask(frame=99)[0]); self.assertTrue(self.ask()[0])

    def test_killed_servers_fall_back_and_restart(self):
        self.warm(); self.stop()
        self.assertTrue(self.ask()[0]); self.warm()

    def test_many_first_requests_start_one_set(self):
        ps = [subprocess.Popen([sys.executable, SCRIPT, 'image', '--config', self.config, '--episode', 'ep_1', '--cam', '0', '--frame', '0'],
                               stdout=subprocess.DEVNULL) for _ in range(12)]
        self.assertEqual([p.wait(30) for p in ps], [0] * 12)
        time.sleep(.7); self.assertEqual(len(self.servers()), 4)

    def test_code_change_uses_new_servers(self):
        self.warm(); old = self.servers(); os.utime(self.scripts / 'mask_review.py', (1, 1)); self.ask()
        time.sleep(.7); self.assertEqual(len(self.servers() - old), 4)


if __name__ == '__main__':
    unittest.main()
