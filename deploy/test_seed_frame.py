#!/usr/bin/env python3
"""기준 프레임(테스트 옵션) 래퍼 sam_seed_frame.py 검사 — GPU·SAM3 없이 가짜 추적기로 프레임 번호 되돌리기를 확인합니다.

가짜 추적기는 사본의 i번 프레임 그림을 그대로 i번 마스크로 씁니다. 합친 결과의 f번 마스크가 원래 f번 프레임 그림과 같으면
앞쪽·뒤쪽 사본과 번호 되돌리기가 맞는 것입니다. 실행: python3 deploy/test_seed_frame.py
"""
import json
import sys
import tempfile
import types
from pathlib import Path

import numpy as np
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'worker/app/dags'))
import sam_seed_frame as sf  # noqa: E402

N, W, H = 9, 16, 8


def frame_img(f):
    a = np.zeros((H, W), np.uint8)
    a[:, :f + 1] = 255           # 프레임 번호만큼 칠한 열 → 그림으로 번호를 알 수 있음
    return a


def make_case(root):
    case = root / 'case'
    (case / 'color/2').mkdir(parents=True)
    for f in range(N):
        Image.fromarray(frame_img(f)).save(case / f'color/2/{f}.png')
    (case / 'metadata.json').write_text(json.dumps({'WH': [W, H], 'frame_num': N, 'fps': 15}))
    return case


def fake_tracker(sub, empty_src=()):
    """원래 추적기처럼 --case/--cam/--out을 받아 out/<sub>/<i>.png, seed/, record.json을 만듭니다."""
    def main():
        argv = sys.argv
        case, cam, out = Path(argv[argv.index('--case') + 1]), argv[argv.index('--cam') + 1], Path(argv[argv.index('--out') + 1])
        n = json.loads((case / 'metadata.json').read_text())['frame_num']
        out.mkdir(parents=True)
        (out / 'seed').mkdir()
        (out / sub).mkdir()
        Image.open(case / f'color/{cam}/0.png').save(out / 'seed/selected.jpg')
        empty = []
        for i in range(n):
            src = (case / f'color/{cam}/{i}.png').resolve()
            if int(src.stem) in empty_src:
                empty.append(i)
                continue
            Image.open(src).save(out / sub / f'{i}.png')
        (out / 'record.json').write_text(json.dumps({'mode': 'point_track', 'points_norm': [[.5, .5, 1]], 'text': 'x',
                                                     'frames': n, 'nonempty_frames': n - len(empty), 'empty_frames': empty,
                                                     'seed_attempt_used': 'text+point', 'note': 'fake.'}))
    return types.SimpleNamespace(main=main)


def check_merge(k, empty_src=()):
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        case = make_case(tmp)
        out = tmp / 'out' / 'run'
        out.parent.mkdir()
        rec = sf.object_job(fake_tracker('0', empty_src), 'fake.py', case,
                            {'cam': 2, 'out': str(out), 'args': ['--points', '[[0.5,0.5,1]]', '--text', 'x']}, k)
        for f in range(N):
            p = out / '0' / f'{f}.png'
            if f in empty_src:
                assert not p.exists(), (k, f)
                continue
            assert np.array_equal(np.array(Image.open(p)), frame_img(f)), (k, f)
        assert rec['frames'] == N and rec['seed_frame'] == k and rec['empty_frames'] == sorted(empty_src), rec
        assert rec['nonempty_frames'] == N - len(empty_src)
        dirs = [s['direction'] for s in rec['segments']]
        assert dirs == (['backward'] if k == N - 1 else ['forward', 'backward']), dirs
        assert (out / 'seed/selected.jpg').is_file()
        assert not (out.parent / f'.seed-{out.name}').exists(), '작업 폴더가 남음'
        saved = json.loads((out / 'record.json').read_text())
        assert saved['seed_frame'] == k


def test_merge_all_seeds():
    for k in range(1, N):
        check_merge(k)
    check_merge(4, empty_src={0, 6})


def test_seed_zero_rejected():
    try:
        sf.segments(N, 0)
    except ValueError:
        return
    raise AssertionError('k=0은 원래 경로를 써야 합니다')


def test_failure_cleans_up():
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        case = make_case(tmp)
        out = tmp / 'run'
        broken = types.SimpleNamespace(main=lambda: (_ for _ in ()).throw(RuntimeError('boom')))
        try:
            sf.object_job(broken, 'x.py', case, {'cam': 2, 'out': str(out), 'args': []}, 3)
        except RuntimeError:
            pass
        assert not out.exists() and not (tmp / '.seed-run').exists()


def test_resolve_seed():
    with tempfile.TemporaryDirectory() as tmp:
        p = Path(tmp) / 'source_frames.json'
        rows = [[2 * i + 1, 2 * i + 1, 2 * i + 2, 2 * i + 1] for i in range(10)]
        p.write_text(json.dumps({'raw_indices': rows, 'frames': [{'raw_indices': r} for r in rows]}))
        assert sf.resolve_seed(p, [11, 11, 12, 11]) == (5, 0)
        assert sf.resolve_seed(p, [12, 12, 13, 12]) == (5, 1)     # 한 칸 어긋남 → 가장 가까운 프레임
        try:
            sf.resolve_seed(p, [60, 60, 60, 60])                   # 잘려 나간 프레임
        except ValueError:
            pass
        else:
            raise AssertionError('멀리 떨어진 기준 프레임은 실패해야 합니다')


def test_runtime_wiring():
    """kaist_runtime·sam3_fast·runner·UI가 새 키를 주고받는지(문자열 수준) 확인합니다."""
    rt = (ROOT / 'worker/app/dags/kaist_runtime.py').read_text()
    for s in ("'--seed-raw'", 'seed_tracker_sha256', 'resolve_seed', "'--seed-frame', str(seed)"):
        assert s in rt, s
    assert "'seed_frame': seed" in (ROOT / 'worker/app/dags/sam3_fast.py').read_text()
    assert "'--seed-raw'" in (ROOT / 'worker/app/worker/runner.py').read_text()
    assert 'sam_seed_raw' in (ROOT / 'code/dags/direct_worker.py').read_text()
    assert 'sam_seed_raw' in (ROOT / 'code/dags/kaist_direct.py').read_text()
    ui = (ROOT / 'code/platform/platform_app.py').read_text()
    assert 'def seed_frames' in ui and 'seed_raw' in ui
    assert 'sync_mapping.py /opt/kaist/platform/' in (ROOT / 'Dockerfile').read_text()


def test_hand_tag_unchanged_without_seed():
    sys.path.insert(0, str(ROOT / 'worker/app/dags'))
    import sam3_fast
    pts = {'0': [[.1, .2, 1]]}
    assert sam3_fast.hand_tag(pts, [1]) == sam3_fast.hand_tag(pts, [1], 0)
    assert sam3_fast.hand_tag(pts, [1]) != sam3_fast.hand_tag(pts, [1], 5)


if __name__ == '__main__':
    for name, fn in list(globals().items()):
        if name.startswith('test_'):
            fn()
            print('ok', name)
