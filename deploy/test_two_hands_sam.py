"""양손 SAM 손 추적(sam_hand_rotate.run_sides, sam_seed_frame.merge의 sides) 단위 시험. GPU 없이 돌아갑니다(sam-env 등 numpy/PIL 필요).

  sam-env/bin/python -m unittest deploy.test_two_hands_sam
"""
import json, sys, tempfile, unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'worker/app/dags'))
HAS_NP = __import__('importlib').util.find_spec('numpy') and __import__('importlib').util.find_spec('PIL')

RIGHT = [[0.2, 0.5, 1]]
LEFT = [[0.8, 0.5, 1], [0.9, 0.9, 0]]


@unittest.skipUnless(HAS_NP, 'numpy/PIL 없음(sam-env에서 실행)')
class RunSidesTests(unittest.TestCase):
    def setUp(self):
        import numpy as np
        from PIL import Image
        self.np, self.Image = np, Image
        self.tmp = Path(tempfile.mkdtemp())
        self.case = self.tmp / 'case'
        for cam in (0, 1):
            (self.case / f'color/{cam}').mkdir(parents=True)
            for f in range(3):
                Image.fromarray(np.zeros((6, 8, 3), np.uint8)).save(self.case / f'color/{cam}/{f}.png')
        (self.case / 'metadata.json').write_text(json.dumps({'WH': [8, 6], 'frame_num': 3, 'fps': 30}))
        (self.tmp / 'jobs').mkdir()
        self.calls = []
        import sam_hand_rotate as rot
        self.rot = rot
        patcher = patch.object(rot.hand, 'run_camera', self.fake_run_camera); patcher.start(); self.addCleanup(patcher.stop)

    def fake_run_camera(self, p, case, cam, points, out, thresh):
        """'손'을 포인트 x 위치의 세로 줄 하나로 찾았다고 가정합니다. 프레임 2에서는 왼손(x>0.5)을 놓칩니다."""
        np, Image = self.np, self.Image
        self.calls.append(points)
        w, h = 8, 6
        out.mkdir(parents=True); (out / '1').mkdir(); (out / 'seed').mkdir()
        x = int(points[0][0] * w)
        for f in range(3):
            if f == 2 and x >= 4: continue
            m = np.zeros((h, w), np.uint8); m[:, x] = 255
            Image.fromarray(m).save(out / f'1/{f}.png')
        Image.fromarray(np.zeros((h, w, 3), np.uint8)).save(out / 'seed/selected.jpg')
        (out / 'record.json').write_text(json.dumps({'points_norm': points, 'points_px': [], 'note': 'x', 'nonempty_frames': 3,
                                                     'empty_frames': [], 'seeds': [{'id': 1}]}))

    def mask(self, path):
        return self.np.asarray(self.Image.open(path)) > 127

    def test_parse_jobs_accepts_sides_and_keeps_lists(self):
        jobs = self.rot.parse_jobs(json.dumps([{'cam': 0, 'points': [[0.5, 0.5, 1]], 'out': 'a'},
                                               {'cam': 1, 'points': {'right': RIGHT, 'left': LEFT}, 'out': 'b', 'rotate': 180},
                                               {'cam': 2, 'points': {'left': LEFT}, 'out': 'c'}]))
        self.assertEqual(jobs[0]['points'], [[0.5, 0.5, 1]])
        self.assertEqual(list(jobs[1]['points']), ['right', 'left'])
        self.assertEqual(list(jobs[2]['points']), ['left'])
        for bad in ({'up': RIGHT}, {}, {'right': []}):
            with self.assertRaises(ValueError):
                self.rot.parse_jobs(json.dumps([{'cam': 0, 'points': bad, 'out': 'a'}]))

    def test_two_hands_union_and_per_side_masks(self):
        out = self.tmp / 'jobs/cam0'
        rec = self.rot.run_job(None, self.case, {'cam': 0, 'points': {'right': RIGHT, 'left': LEFT}, 'out': out, 'rotate': 0}, 0.5)
        self.assertEqual(self.calls, [RIGHT, LEFT])                       # 손마다 한 손 추적을 따로
        self.assertEqual(rec['hand_sides'], ['right', 'left'])
        self.assertEqual(sorted(p.name for p in (out / 'sides').iterdir()), ['left', 'right'])
        u0, r0, l0 = self.mask(out / '1/0.png'), self.mask(out / 'sides/right/0.png'), self.mask(out / 'sides/left/0.png')
        self.assertTrue((u0 == (r0 | l0)).all() and r0[:, 1].all() and l0[:, 6].all())
        self.assertFalse((out / 'sides/left/2.png').exists())              # 왼손을 놓친 프레임
        self.assertTrue(self.mask(out / '1/2.png')[:, 1].all())            # 합집합에는 오른손만
        self.assertEqual(rec['nonempty_frames'], 3)
        self.assertTrue((out / 'seed/right_selected.jpg').is_file() and (out / 'seed/left_selected.jpg').is_file()
                        and (out / 'seed/selected.jpg').is_file())
        self.assertFalse((out / '.sides').exists())
        self.assertEqual(json.loads((out / 'record.json').read_text())['points_by_side'], {'right': RIGHT, 'left': LEFT})

    def test_rotated_camera_per_side_masks_come_back_unrotated(self):
        out = self.tmp / 'jobs/cam1'
        self.rot.run_job(None, self.case, {'cam': 1, 'points': {'right': RIGHT, 'left': LEFT}, 'out': out, 'rotate': 180}, 0.5)
        # 돌린 영상에서 x=0.2 → 0.8로 찍혀 6번 열을 찾고, 되돌리면 1번 열(원래 오른손 자리)이 됩니다.
        self.assertTrue(self.mask(out / 'sides/right/0.png')[:, 1].all())
        self.assertTrue(self.mask(out / 'sides/left/0.png')[:, 6].all())

    def test_left_only(self):
        out = self.tmp / 'jobs/cam0'
        rec = self.rot.run_job(None, self.case, {'cam': 0, 'points': {'left': LEFT}, 'out': out, 'rotate': 0}, 0.5)
        self.assertEqual(rec['hand_sides'], ['left'])
        self.assertEqual([p.name for p in (out / 'sides').iterdir()], ['left'])

    def test_single_hand_list_is_unchanged(self):
        out = self.tmp / 'jobs/cam0'
        self.rot.run_job(None, self.case, {'cam': 0, 'points': RIGHT, 'out': out, 'rotate': 0}, 0.5)
        self.assertFalse((out / 'sides').exists())
        self.assertNotIn('hand_sides', json.loads((out / 'record.json').read_text()))


@unittest.skipUnless(HAS_NP, 'numpy/PIL 없음(sam-env에서 실행)')
class SeedMergeTests(unittest.TestCase):
    def test_per_side_masks_follow_original_frame_numbers(self):
        import sam_seed_frame as seed
        tmp = Path(tempfile.mkdtemp())
        parts = []
        for name, order in seed.segments(5, 2):
            part = tmp / name
            for sub in ('1', 'sides/right', 'sides/left', 'seed'):
                (part / sub).mkdir(parents=True)
            for i, f in enumerate(order):
                (part / '1' / f'{i}.png').write_text(f'{name} {f}')
                (part / 'sides/right' / f'{i}.png').write_text(f'R {name} {f}')
                if f != 0: (part / 'sides/left' / f'{i}.png').write_text(f'L {name} {f}')
            (part / 'record.json').write_text(json.dumps({'hand_sides': ['right', 'left']}))
            parts.append((name, order, part))
        out = tmp / 'out'
        rec = seed.merge('hand', out, parts, 5, 2, 0)
        self.assertEqual(rec['hand_sides'], ['right', 'left'])
        self.assertEqual((out / 'sides/right/2.png').read_text(), 'R forward 2')     # 기준 프레임은 앞 구간
        self.assertEqual((out / 'sides/right/0.png').read_text(), 'R backward 0')
        self.assertEqual(sorted(p.stem for p in (out / 'sides/left').iterdir()), ['1', '2', '3', '4'])


if __name__ == '__main__':
    unittest.main()
