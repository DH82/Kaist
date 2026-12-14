"""그림자 지우기 되돌리기(mask_editor.shadow_undo): 그림자 지우기가 뺀 손 픽셀만 되살리고, 그 뒤 정리(손목 등)는 유지합니다.
그림자 지우기 뒤에 물체로 칠해진 그 자리(빈틈 채우기 등)는 물체에서 뺍니다. 가짜 검수 모듈과 임시 폴더만 사용합니다."""
import importlib.util, json, sys, tempfile, unittest
from pathlib import Path
from unittest.mock import patch
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'worker/app/review'))
spec = importlib.util.spec_from_file_location('mask_editor_su', ROOT / 'worker/app/worker/mask_editor.py')
me = importlib.util.module_from_spec(spec); spec.loader.exec_module(me)
W, H, N = 16, 8, 3


class FakeReview:
    def __init__(self, d): self.d = d; self.writes = []
    def root(self, project, ep): return self.d
    def source(self, d): return d / 'source'
    def prepare_draft(self, project, ep): return self.d / 'review/draft'
    def approval_summary(self, project, ep): return {'status': 'draft'}
    def write_mask(self, project, ep, cam, obj, frame, image):
        p = self.d / f'review/draft/mask/{cam}/{obj}/{frame}.png'; p.parent.mkdir(parents=True, exist_ok=True)
        image.convert('L').point(lambda v: 255 if v else 0).save(p); self.writes.append((cam, obj, frame))


def box(path, x0, x1):
    im = Image.new('L', (W, H), 0)
    if x1 > x0: im.paste(255, (x0, 0, x1, H))
    path.parent.mkdir(parents=True, exist_ok=True); im.save(path)


def cols(path):
    with Image.open(path) as im:
        im = im.convert('L'); return [x for x in range(W) if im.getpixel((x, 0))]


class ShadowUndoTests(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory(); self.addCleanup(t.cleanup); t = Path(t.name)
        self.d = t / 'ep'; (self.d / 'source').mkdir(parents=True)
        (self.d / 'source/metadata.json').write_text(json.dumps({'WH': [W, H], 'frame_num': N}))
        self.worker = t / 'worker'; (self.worker / 'jobs').mkdir(parents=True)
        p = patch.object(me, 'ROOT', self.worker); p.start(); self.addCleanup(p.stop)
        self.review = FakeReview(self.d); self.project = t / 'project'
        m = self.d / 'review/draft/mask/0'
        for f in range(N):
            box(m / f'1/{f}.png', 2, 6)      # 지금 손: 그림자(6~9) 빠지고 손목(0~1)도 빠진 상태
            box(m / f'0/{f}.png', 7, 16)     # 지금 물체: 빈틈 채우기로 7~11이 더해진 상태
        self.h = self.d / 'review/edit_history'
        for f in range(N):
            self.event(f'a{f}', 'shadow_cut', 1, f, 0, 10, f'2026-12-14T17:00:0{f}+09:00', params={'darks': [100] * 4})
            self.event(f'b{f}', 'wrist_clean', 1, f, 0, 6, f'2026-12-14T17:00:1{f}+09:00')
            self.event(f'c{f}', 'gap_fill', 0, f, 12, 16, f'2026-12-14T17:00:2{f}+09:00')

    def event(self, name, kind, obj, f, x0, x1, time, **extra):
        e = self.h / name; box(e / f'before/0_{f}.png', x0, x1)
        (e / 'edit.json').write_text(json.dumps({'event': name, 'kind': kind, 'object': obj, 'changed': [[0, f]],
                                                 'time': time, 'status': 'saved', **extra}))

    def undo(self, a, b):
        return me.shadow_undo(self.review, self.project, 'ep_x', {'from': a, 'to': b}, 'PC1')

    def test_restores_only_shadow_pixels_and_takes_them_back_from_object(self):
        r = self.undo(0, N - 1)
        self.assertEqual((r['changed'], r['frames'], r['per_cam'], r['object_changed']), (3, 3, [3, 0, 0, 0], 3))
        m = self.d / 'review/draft/mask/0'
        self.assertEqual(cols(m / '1/1.png'), list(range(2, 10)))    # 손목에서 뺀 0~1은 그대로 빠져 있음
        self.assertEqual(cols(m / '0/1.png'), list(range(10, 16)))   # 그림자 자리(7~9)만 물체에서 빠짐, 10~11은 유지

    def test_history_and_marks_events_undone(self):
        self.undo(0, N - 1)
        ev = [json.loads((p / 'edit.json').read_text()) for p in self.h.iterdir()]
        undo = [e for e in ev if e['kind'] == 'shadow_undo']
        self.assertEqual(len(undo), 1)
        self.assertEqual(sorted(map(tuple, undo[0]['changed'])), sorted([(0, o, f) for o in (0, 1) for f in range(N)]))
        hist = self.h / undo[0]['event']
        self.assertEqual(cols(hist / 'before/0_1_1.png'), list(range(2, 6)))
        self.assertTrue(all(e.get('undone') for e in ev if e['kind'] == 'shadow_cut'))

    def test_second_undo_changes_nothing(self):
        self.undo(0, N - 1)
        box(self.d / 'review/draft/mask/0/1/1.png', 3, 8)    # 되돌린 뒤 사람이 고친 것은 다시 덮지 않음
        r = self.undo(0, N - 1)
        self.assertEqual((r['changed'], r['object_changed']), (0, 0))
        self.assertEqual(cols(self.d / 'review/draft/mask/0/1/1.png'), list(range(3, 8)))

    def test_frame_range_only(self):
        r = self.undo(1, 1)
        self.assertEqual(r['changed'], 1)
        self.assertEqual(cols(self.d / 'review/draft/mask/0/1/0.png'), list(range(2, 6)))
        r = self.undo(0, N - 1)                                   # 나머지 프레임은 나중에 되돌릴 수 있음
        self.assertEqual(r['changed'], 2)

    def test_old_full_undone_mark_is_skipped(self):
        j = json.loads((self.h / 'a0/edit.json').read_text()); j['undone'] = {'at': 'x'}
        (self.h / 'a0/edit.json').write_text(json.dumps(j))
        self.assertEqual(self.undo(0, 0)['changed'], 0)

    def test_without_later_events_uses_current_mask(self):
        for n in ('b2', 'c2'): (self.h / n / 'edit.json').unlink()
        box(self.d / 'review/draft/mask/0/1/2.png', 0, 6)          # 그림자 지우기 직후 그대로
        self.undo(2, 2)
        self.assertEqual(cols(self.d / 'review/draft/mask/0/1/2.png'), list(range(0, 10)))

    def test_manual_edit_after_shadow_is_respected(self):
        e = self.h / 'm1'; box(e / 'before.png', 0, 6)             # 수동 저장 직전 = 그림자 지우기 직후
        (e / 'edit.json').write_text(json.dumps({'event': 'm1', 'camera': 0, 'object': 1, 'frame': 1,
                                                 'time': '2026-12-14T17:00:05+09:00', 'status': 'saved'}))
        self.undo(1, 1)
        self.assertEqual(cols(self.d / 'review/draft/mask/0/1/1.png'), list(range(2, 10)))


class ShadowDefaultTests(unittest.TestCase):
    def test_default_level_is_30_and_gate_stays_55(self):
        self.assertEqual(me.shadow_dark(None), [30] * 4)
        src = (ROOT / 'worker/app/worker/shadow_cut.py').read_text()
        self.assertIn('DARK_DEFAULT = 30', src); self.assertIn('DARK_PCT = 55', src)
        self.assertIn('return DARK_DEFAULT', src); self.assertIn('dark=DARK_DEFAULT', src)
        self.assertIn('sl * DARK_PCT / 100', src)    # 책상 그림자 색 기준(고정)
        app = (ROOT / 'code/platform/platform_app.py').read_text()
        self.assertIn('SHADOW_DARK_DEFAULT,SHADOW_DARK_MIN,SHADOW_DARK_MAX=30,0,100', app)


if __name__ == '__main__':
    unittest.main()
