"""양손 마스크 검수의 손별 라벨(hand_sides): 초안·승인·편집 저장·검수 이미지, 한 손 에피소드 불변. GPU 불필요.
운영 control python(/usr/bin/python3, PIL만 있음)과 같은 환경에서 돌립니다:
  docker run --rm --entrypoint bash -v ~/Kaist-twohands:/src:ro kaist-gpu:latest -c 'cd /src && python3 -m unittest deploy.test_two_hand_labels'
손 단계의 라벨 기준 나누기(split_boxes)는 cv2·numpy가 필요해 sam-env python에서만 돕니다(없으면 건너뜀)."""
import base64, importlib.util, io, json, shutil, sys, tempfile, unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / 'pipeline/current/project/00_scripts'
for folder in (SCRIPTS, ROOT / 'worker/app/review', ROOT / 'worker/app/worker'):
    sys.path.insert(0, str(folder))
if importlib.util.find_spec('PIL') is None:
    raise unittest.SkipTest('PIL 없음(GPU 이미지 python3에서 실행)')
from PIL import Image
import mask_review as review
import review_backend as backend
import mask_editor as editor

W, H, N = 64, 48, 3


def png(path, box=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    im = Image.new('L', (W, H), 0)
    if box:
        im.paste(255, box)
    im.save(path)


def b64(box=None):
    im = Image.new('L', (W, H), 0)
    if box:
        im.paste(255, box)
    out = io.BytesIO(); im.save(out, format='PNG')
    return base64.b64encode(out.getvalue()).decode()


def pixels(path):
    with Image.open(path) as im:
        return im.convert('L').point(lambda v: 255 if v else 0).tobytes()


RIGHT, LEFT = (5, 5, 20, 20), (40, 5, 60, 20)


class Episode:
    """04_masks/pending/<ep> + 03_prepared/<ep> 최소 구조 (SAM 손 포인트 결과)."""
    def __init__(self, two_hands):
        self.project = Path(tempfile.mkdtemp())
        self.ep = 'ep_20261214_000001'
        prepared = self.project / '03_prepared' / self.ep
        prepared.mkdir(parents=True)
        (prepared / 'metadata.json').write_text(json.dumps({'frame_num': N, 'WH': [W, H]}))
        (prepared / 'preparation.json').write_text('{}')
        for c in range(4):
            (prepared / 'color' / str(c)).mkdir(parents=True)
            for f in range(N):
                Image.new('RGB', (W, H), (90, 90, 90)).save(prepared / 'color' / str(c) / f'{f}.png')
        d = self.project / '04_masks/pending' / self.ep
        (d / 'roi_candidate').mkdir(parents=True)
        (self.project / '99_history/locks').mkdir(parents=True)
        (d / 'state.json').write_text(json.dumps({'status': 'mask_review_pending'}))
        (d / 'source.json').write_text(json.dumps({'prepared': str(prepared)}))
        for c in range(4):
            for f in range(N):
                png(d / f'roi_candidate/mask/{c}/0/{f}.png', (25, 25, 35, 40))
                png(d / f'roi_candidate/mask/{c}/1/{f}.png', RIGHT if not two_hands else None)
                if two_hands:
                    u = Image.new('L', (W, H), 0); u.paste(255, RIGHT); u.paste(255, LEFT)
                    u.save(d / f'roi_candidate/mask/{c}/1/{f}.png')
                    png(d / f'hand_track/{c}/sides/right/{f}.png', RIGHT)
                    png(d / f'hand_track/{c}/sides/left/{f}.png', LEFT)
        self.d = d

    def root(self):
        return review.root(self.project, self.ep)


def source_stub(d):
    return Path(json.loads((Path(d) / 'source.json').read_text())['prepared'])


class LabelTests(unittest.TestCase):
    def setUp(self):
        # stage_refs.source는 운영 폴더 구조(입력 기록)를 읽습니다. 여기서는 준비 폴더만 가리키면 됩니다.
        self.saved = (review.source,)
        review.source = source_stub
        editor.idle = lambda ep: None

    def tearDown(self):
        review.source = self.saved[0]

    def test_one_hand_episode_has_no_labels_and_same_fingerprint(self):
        e = Episode(False)
        draft = review.prepare_draft(e.project, e.ep)
        self.assertFalse((draft / 'hand_sides').exists())
        old = __import__('hashlib').sha256(json.dumps(review.snapshot([draft / 'mask', draft / 'basis.json'], draft), sort_keys=True).encode()).hexdigest()
        self.assertEqual(backend.fingerprint(review, draft), old)
        self.assertNotIn('hand_sides', backend.inspect(review, e.project, e.ep))
        data = editor.frame_data(review, e.project, e.ep, 0, 1, 0)
        self.assertNotIn('sides', data)
        with self.assertRaisesRegex(ValueError, 'Invalid mask request'):
            editor.save_many(review, e.project, e.ep, {'masks': [{'cam': 0, 'obj': 1, 'frame': 0, 'file_sha256': data['file_sha256'],
                             'mask_png': b64(RIGHT), 'sides': {'right': b64(RIGHT)}, 'sides_sha256': 'x'}]}, 'tester')

    def test_two_hand_draft_seeds_labels_and_editor_round_trip(self):
        e = Episode(True)
        draft = review.prepare_draft(e.project, e.ep)
        self.assertEqual(pixels(draft / 'hand_sides/2/left/1.png'), pixels(e.d / 'hand_track/2/sides/left/1.png'))
        self.assertEqual(backend.inspect(review, e.project, e.ep)['hand_sides'], ['right', 'left'])
        self.assertNotIn('sides', editor.frame_data(review, e.project, e.ep, 0, 0, 0))   # 물체 마스크에는 라벨 없음
        data = editor.frame_data(review, e.project, e.ep, 1, 1, 2)
        self.assertEqual(set(data['sides']), {'right', 'left'})
        # 손 마스크는 그대로, 라벨만 바꿈(오른손 자리를 왼손으로 다시 칠함) → 저장되고 승인 해제 이력이 남음
        res = editor.save_many(review, e.project, e.ep, {'masks': [{'cam': 1, 'obj': 1, 'frame': 2, 'file_sha256': data['file_sha256'],
                               'mask_png': data['mask_png'], 'sides': {'right': b64(), 'left': b64(RIGHT)}, 'sides_sha256': data['sides_sha256']}]}, 'tester')
        self.assertTrue(res['changed'])
        d = e.root()
        # 오른손 라벨이 하나도 없으니 손 마스크 전체가 왼손(손 픽셀은 항상 어느 손이든 하나)
        self.assertEqual(pixels(d / 'review/draft/hand_sides/1/left/2.png'), pixels(d / 'review/draft/mask/1/1/2.png'))
        self.assertEqual(pixels(d / 'review/draft/hand_sides/1/right/2.png'), pixels_of(None))
        self.assertEqual(pixels(d / 'review/draft/mask/1/1/2.png'), pixels(e.d / 'roi_candidate/mask/1/1/2.png'))
        hist = [json.loads(p.read_text()) for p in (d / 'review/edit_history').glob('*/edit.json')]
        self.assertEqual(hist[0]['hand_sides'], ['left', 'right'])
        # 불러올 때 값과 다르면 거부(다른 곳에서 바뀜)
        with self.assertRaisesRegex(ValueError, '손별 라벨이 다른 곳에서 변경'):
            editor.save_many(review, e.project, e.ep, {'masks': [{'cam': 1, 'obj': 1, 'frame': 2, 'file_sha256': data['file_sha256'],
                             'mask_png': data['mask_png'], 'sides': {'right': b64(RIGHT)}, 'sides_sha256': data['sides_sha256']}]}, 'tester')
        # 아무것도 안 바뀌면 저장하지 않음
        fresh = editor.frame_data(review, e.project, e.ep, 1, 1, 2)
        same = editor.save_many(review, e.project, e.ep, {'masks': [{'cam': 1, 'obj': 1, 'frame': 2, 'file_sha256': fresh['file_sha256'],
                                'mask_png': fresh['mask_png'], **{k: fresh[k] for k in ('sides', 'sides_sha256')}}]}, 'tester')
        self.assertFalse(same['changed'])

    def test_track_replace_changes_only_the_chosen_hand(self):
        e = Episode(True)
        review.prepare_draft(e.project, e.ep)
        out = editor.ROOT / 'wand_tracks' / ('test-' + e.ep)
        out.mkdir(parents=True, exist_ok=True)
        try:
            png(out / '0.png', (42, 8, 58, 22))     # 프레임 0: 왼손 새 추적 결과, 프레임 1: 왼손 안 보임, 프레임 2: 파일 없음
            png(out / '1.png', None)
            editor.set_track_side(review, e.project, e.ep, {'cam': 1, 'obj': 1, 'side': 'left'})
            r = editor.apply_track(review, e.project, e.ep, {'cam': 1, 'obj': 1, 'from': 0, 'to': 2, 'start': 0, 'dir': str(out)}, 'tester')
        finally:
            shutil.rmtree(out, ignore_errors=True)
        self.assertEqual(r['hand_side'], 'left')
        d = e.root() / 'review/draft'
        for f in range(3):
            u = Image.open(d / f'mask/1/1/{f}.png').convert('L')
            self.assertEqual(u.getpixel((10, 10)), 255, f'오른손은 그대로: 프레임 {f}')
            self.assertEqual(pixels(d / f'hand_sides/1/right/{f}.png'), pixels_of(RIGHT))
        self.assertEqual(Image.open(d / 'mask/1/1/0.png').getpixel((41, 6)), 0)       # 예전 왼손 자리는 빠지고
        self.assertEqual(Image.open(d / 'mask/1/1/0.png').getpixel((57, 21)), 255)     # 새 왼손이 들어감
        self.assertEqual(pixels(d / 'hand_sides/1/left/0.png'), pixels_of((42, 8, 58, 22)))
        self.assertEqual(Image.open(d / 'mask/1/1/1.png').getpixel((50, 10)), 0)       # 안 보인 프레임: 왼손만 빠짐
        self.assertEqual(pixels(d / 'mask/1/0/0.png'), pixels(e.d / 'roi_candidate/mask/1/0/0.png'))  # 물체 그대로
        self.assertFalse((e.root() / 'review/track_side.json').exists())

    def test_track_side_inferred_and_batch_fill_labels(self):
        e = Episode(True)
        review.prepare_draft(e.project, e.ep)
        out = editor.ROOT / 'wand_tracks' / ('test2-' + e.ep)
        out.mkdir(parents=True, exist_ok=True)
        try:
            png(out / '0.png', (6, 6, 18, 18))      # 기록 없음 → 시작 프레임에서 겹치는 오른손
            r = editor.apply_track(review, e.project, e.ep, {'cam': 2, 'obj': 1, 'from': 0, 'to': 0, 'start': 0, 'dir': str(out)}, 'tester')
        finally:
            shutil.rmtree(out, ignore_errors=True)
        self.assertEqual(r['hand_side'], 'right')
        self.assertEqual(Image.open(e.root() / 'review/draft/mask/2/1/0.png').getpixel((50, 10)), 255)  # 왼손 그대로
        # 빈 손 채우기(side만 보냄): 그 손 자리만 새 결과로 바꾸고 다른 손은 그대로
        data = editor.frame_data(review, e.project, e.ep, 3, 1, 1)
        editor.save_frame(review, e.project, e.ep, {'cam': 3, 'obj': 1, 'frame': 1, 'basis': data['basis'], 'file_sha256': data['file_sha256'],
                          'mask_png': b64((30, 30, 40, 40)), 'side': 'left'}, 'tester')
        d = e.root() / 'review/draft'
        self.assertEqual(pixels(d / 'hand_sides/3/left/1.png'), pixels_of((30, 30, 40, 40)))
        self.assertEqual(pixels(d / 'hand_sides/3/right/1.png'), pixels_of(RIGHT))
        self.assertEqual(pixels(d / 'mask/3/1/1.png'), boxes(RIGHT, (30, 30, 40, 40)))

    def test_areas_and_overlap_per_hand(self):
        e = Episode(True)
        review.prepare_draft(e.project, e.ep)
        right = (RIGHT[2] - RIGHT[0]) * (RIGHT[3] - RIGHT[1])
        a = editor.mask_areas(review, e.project, e.ep, {'obj': 1, 'from': 0, 'to': 2, 'cams': [0], 'side': 'right'})
        self.assertEqual(a['areas']['0'], [right] * N)
        both = editor.mask_areas(review, e.project, e.ep, {'obj': 1, 'from': 0, 'to': 0, 'cams': [0]})
        self.assertEqual(both['areas']['0'], [right + (LEFT[2] - LEFT[0]) * (LEFT[3] - LEFT[1])])
        # 물체(25,25,35,40)를 왼손 쪽에만 겹치게: 오른손으로 찾으면 겹침 없음
        for f in range(N):
            png(e.root() / f'review/draft/mask/0/0/{f}.png', (45, 10, 55, 30))
        self.assertEqual(editor.overlap_scan(review, e.project, e.ep, {'from': 0, 'to': 2, 'side': 'right'})['frames'], [])
        self.assertTrue(editor.overlap_scan(review, e.project, e.ep, {'from': 0, 'to': 2, 'side': 'left'})['frames'])

    def test_cleanup_tool_sees_and_changes_only_the_chosen_hand(self):
        e = Episode(True)
        review.prepare_draft(e.project, e.ep)
        tmp = Path(tempfile.mkdtemp())
        # 가짜 손목 정리: 받은 손 마스크에서 위쪽(y<10)을 지웁니다. 두 손을 다 받았다면 왼손 위쪽도 지워졌을 것입니다.
        (tmp / 'wrist_cut.py').write_text('''import json,sys
from pathlib import Path
from PIL import Image
req=json.load(sys.stdin);out=Path(req['out']);out.mkdir(parents=True,exist_ok=True)
for j in req['jobs']:
    for f in range(j['from'],j['to']+1):
        p=Path(j['mask_dir'])/f'{f}.png'
        if not p.is_file():continue
        im=Image.open(p).convert('L');im.paste(0,(0,0,im.size[0],10));im.save(out/f"{j['cam']}_{f}.png")
    print(json.dumps({'job':{'cam':j['cam']}}),flush=True)
print(json.dumps({'ok':True,'jobs':[]}))
''')
        saved = (editor.ROOT, editor._sam_python)
        editor.ROOT, editor._sam_python = tmp, (lambda config: sys.executable)
        try:
            r = editor.wrist_clean(review, e.project, e.ep, {'from': 0, 'to': 0, 'side': 'right'}, 'tester', None)
        finally:
            editor.ROOT, editor._sam_python = saved
            shutil.rmtree(tmp, ignore_errors=True)
        self.assertEqual(r['changed'], 4)
        d = e.root() / 'review/draft'
        cut = (RIGHT[0], 10, RIGHT[2], RIGHT[3])
        self.assertEqual(pixels(d / 'mask/2/1/0.png'), boxes(cut, LEFT))
        self.assertEqual(pixels(d / 'hand_sides/2/left/0.png'), pixels_of(LEFT))
        self.assertEqual(pixels(d / 'hand_sides/2/right/0.png'), pixels_of(cut))
        self.assertEqual(pixels(d / 'mask/2/1/1.png'), boxes(RIGHT, LEFT))   # 범위 밖 프레임 그대로

    def test_existing_draft_gets_labels(self):
        e = Episode(True)
        draft = review.prepare_draft(e.project, e.ep)
        shutil.rmtree(draft / 'hand_sides')                     # 이 기능 이전에 만든 초안
        draft = review.prepare_draft(e.project, e.ep)
        self.assertTrue((draft / 'hand_sides/3/right/0.png').is_file())

    def test_approval_snapshots_labels_and_detects_later_change(self):
        e = Episode(True)
        review.prepare_draft(e.project, e.ep)
        (e.project / '04_masks/approved').mkdir(parents=True)
        dest = review.approve(e.project, e.ep, 'tester', [True] * 4, '')
        record = json.loads((dest / 'approval.json').read_text())
        self.assertIn('3/left/2.png', '\n'.join(record['hand_sides']))
        self.assertEqual(review.approved(e.project, e.ep), dest)
        # 승인 뒤 초안 라벨만 바뀌면 승인본을 쓰지 않음
        d = e.root()
        lab = d / 'review/draft/hand_sides/0/left/0.png'
        lab.chmod(0o644); png(lab, RIGHT)
        with self.assertRaisesRegex(ValueError, '손별 라벨이 바뀌었습니다'):
            review.approved(e.project, e.ep)

    def test_overlay_colors_by_label(self):
        e = Episode(True)
        review.prepare_draft(e.project, e.ep)
        jpg = backend.image(review, e.project, e.ep, 0, 0, 'hand', {1: (245, 70, 205)})
        im = Image.open(io.BytesIO(jpg)).convert('RGB')
        r, l, bg = im.getpixel((12, 12)), im.getpixel((50, 12)), im.getpixel((2, 45))
        self.assertGreater(r[0], r[2] - 40)            # 분홍 계열(오른손)
        self.assertGreater(l[2], l[0] + 40)            # 파랑(왼손)
        self.assertEqual(bg, (90, 90, 90))
        one = Episode(False)
        review.prepare_draft(one.project, one.ep)
        self.assertTrue(backend.image(review, one.project, one.ep, 0, 0, 'overlay').startswith(b'\xff\xd8'))

    def test_labels_always_split_the_hand_mask(self):
        e = Episode(True)
        draft = review.prepare_draft(e.project, e.ep)
        size = (W, H)
        def check(c, f):
            from PIL import ImageChops
            hand = review._binary(draft / f'mask/{c}/1/{f}.png', size)
            r, l = (review._binary(draft / f'hand_sides/{c}/{s}/{f}.png', size) for s in ('right', 'left'))
            self.assertEqual(ImageChops.lighter(r, l).tobytes(), hand.tobytes())      # 빈틈 없음, 손 밖 없음
            self.assertIsNone(ImageChops.darker(r, l).getbbox())                     # 겹침 없음
            return r, l
        # 손 마스크에 새 픽셀(어느 라벨도 없음)을 더하면 가까운 손으로 붙음
        m = Image.open(draft / 'mask/1/1/0.png').convert('L'); m.paste(255, (22, 8, 26, 14)); m.paste(255, (34, 30, 38, 34))
        review.write_mask(e.project, e.ep, 1, 1, 0, m)
        draft = e.root() / 'review/draft'
        r, l = check(1, 0)
        self.assertEqual(r.getpixel((24, 10)), 255)      # 오른손(5~20) 옆
        self.assertEqual(l.getpixel((37, 31)), 255)      # 왼손(40~60) 쪽이 더 가까움
        # 라벨만 지워도(브러시 지우개가 라벨만 바꾼 경우) 손 픽셀은 다시 어느 손으로든 채워짐
        review.write_sides(e.project, e.ep, 2, 1, {'left': Image.new('L', size, 0)})
        draft = e.root() / 'review/draft'
        check(2, 1)
        for c in range(4):
            check(c, 2)


def boxes(*bs):
    im = Image.new('L', (W, H), 0)
    for box in bs:
        im.paste(255, box)
    return im.tobytes()


def pixels_of(box):
    im = Image.new('L', (W, H), 0)
    if box:
        im.paste(255, box)
    return im.tobytes()


@unittest.skipUnless(importlib.util.find_spec('cv2') and importlib.util.find_spec('numpy'), 'cv2/numpy 없음(sam-env python에서 실행)')
class SplitByLabelTests(unittest.TestCase):
    def test_labels_decide_the_hand(self):
        import numpy as np, cv2, types
        spec = importlib.util.spec_from_file_location('hqw', SCRIPTS / 'hq_stage_worker.py')
        hq = importlib.util.module_from_spec(spec); spec.loader.exec_module(hq)
        tmp = Path(tempfile.mkdtemp())
        case, labels = tmp / 'case', tmp / 'approved/v1/hand_sides'
        for c in range(4):
            u = np.zeros((H, W), np.uint8); u[5:20, 5:20] = 255; u[5:20, 40:60] = 255
            (case / 'mask' / str(c) / '1').mkdir(parents=True); cv2.imwrite(str(case / 'mask' / str(c) / '1' / '0.png'), u)
            r = np.zeros((H, W), np.uint8); l = np.zeros((H, W), np.uint8)
            # 작업자가 고친 라벨: 오른쪽 덩어리가 오른손, 왼쪽 덩어리가 왼손(SAM 추적과 반대)
            r[5:20, 40:60] = 255; l[5:20, 5:20] = 255
            for side, m in (('right', r), ('left', l)):
                (labels / str(c) / side).mkdir(parents=True); cv2.imwrite(str(labels / str(c) / side / '0.png'), m)
        self.assertEqual(hq.side_track_path(labels, 2, 'left', 0), labels / '2/left/0.png')
        self.assertEqual(hq.side_track_path(tmp / 'hand_track', 2, 'left', 0), tmp / 'hand_track/2/sides/left/0.png')
        a = types.SimpleNamespace(case=case, tracks=labels)
        boxes, stats = hq.split_boxes(a, {str(c): ['1'] for c in range(4)}, ['right', 'left'], 4, 1, (W, H))
        self.assertEqual(list(boxes['right'][0, 0]), [40, 5, 60, 20])
        self.assertEqual(list(boxes['left'][0, 0]), [5, 5, 20, 20])
        self.assertEqual(stats['dropped_px'], 0)


if __name__ == '__main__':
    unittest.main()
