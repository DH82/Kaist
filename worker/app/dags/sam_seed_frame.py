#!/usr/bin/env python3
"""기준 프레임(seed) k에서 앞뒤로 이어 붙이는 SAM3 포인트 추적 래퍼입니다.

왜: 포인트 추적(물체 sam_object_point_track.py, 손 sam_hand_point_track.py)은 첫 프레임에 찍은 포인트로 초기 마스크를 만들고
마지막 프레임까지 앞으로만 추적합니다. 작업자가 물체·손이 잘 보이는 중간 프레임 k에 포인트를 찍으면, k에서 끝까지(앞으로)와
k에서 0까지(뒤로) 두 번 추적해 합칩니다. 기준 프레임에서 가장 먼 프레임까지의 거리가 줄고, 첫 프레임에 손·물체가 가려진
에피소드도 처리할 수 있습니다.

어떻게: 두 추적기 파일은 실행이 sha256을 고정하므로 고치지 않습니다(sam_hand_rotate.py와 같은 방식). 대신 카메라마다
  - 앞쪽 사본: color/<cam>/i.png → 원래 k+i 프레임 (i = 0..n-1-k)
  - 뒤쪽 사본: color/<cam>/i.png → 원래 k-i 프레임 (i = 0..k, 시간을 거꾸로 돌린 영상)
을 심볼릭 링크로 만들고(metadata.json의 frame_num만 바꿈) 원래 추적기를 그대로 부릅니다. 사본의 0번 프레임 = 원래 k 프레임이라
추적기는 평소처럼 "첫 프레임 포인트"로 초기 마스크를 만듭니다. 끝나면 마스크 번호를 원래 프레임 번호로 되돌려 합칩니다.
기준 프레임 k는 두 사본에 다 있으므로 앞쪽 결과를 씁니다(초기 마스크는 같은 프레임·같은 포인트라 같음).
k=0이면 이 래퍼를 쓰지 않습니다(호출하는 쪽이 원래 경로 그대로 실행 → 지금까지와 같은 결과).

출력은 원래 추적기와 같은 구조(<out>/<0 또는 1>/<f>.png, <out>/seed/*.jpg, <out>/record.json)이고,
record.json에 seed_frame과 구간별 기록(segments)을 더합니다.

Usage:
  물체: sam-env/bin/python sam_seed_frame.py object --tracker <sam_object_point_track.py> --case <ep> --seed-frame 57 \\
          --jobs '[{"cam":0,"out":"<new dir>","args":["--points","[[0.5,0.4,1]]","--text","towel"]}]'
  손:   sam-env/bin/python sam_seed_frame.py hand --case <ep> --seed-frame 57 \\
          --jobs '[{"cam":1,"points":[[0.52,0.40,1]],"out":"<new dir>","rotate":180}]'
"""
import argparse
import importlib.util
import json
import os
import shutil
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
MASK_DIR = {'object': '0', 'hand': '1'}


def resolve_seed(source_frames, seed_raw, max_gap=2):
    """작업자가 고른 카메라별 RAW 프레임 번호(seed_raw, 카메라 4대) → 전처리 결과의 프레임 번호.

    UI는 RAW 타임스탬프로 같은 동기화 매핑(sync_mapping.source_mapping)을 계산해 고르므로 보통 정확히 같은 줄이 있습니다.
    전처리에서 앞뒤가 잘려도(trim) 남은 줄의 raw_indices는 그대로라 찾을 수 있습니다. 같은 줄이 없으면 가장 가까운 줄을
    쓰되(카메라 중 가장 큰 차이 기준), max_gap RAW 프레임보다 멀면 포인트가 다른 장면을 가리키므로 실패합니다."""
    mapping = json.loads(Path(source_frames).read_text())
    rows = mapping.get('raw_indices') or [r['raw_indices'] for r in mapping['frames']]
    seed = [int(v) for v in seed_raw]
    if not rows:
        raise ValueError('전처리 동기화 매핑이 비어 있습니다.')
    if any(len(r) != len(seed) for r in rows):
        raise ValueError('기준 프레임의 카메라 수가 전처리 매핑과 다릅니다.')
    gaps = [max(abs(int(a) - b) for a, b in zip(r, seed)) for r in rows]
    best = min(range(len(rows)), key=lambda i: (gaps[i], i))
    if gaps[best] > max_gap:
        raise ValueError(f'포인트를 찍은 기준 프레임(RAW {seed})이 전처리 결과에 없습니다(앞뒤 자르기 등, 가장 가까운 프레임과 '
                         f'{gaps[best]}프레임 차이). 다른 프레임을 골라 새로 실행하세요.')
    return best, gaps[best]


def segments(n, k):
    """[(이름, 원래 프레임 순서)] — 사본 i번 프레임이 원래 order[i] 프레임입니다."""
    if not 0 < k < n:
        raise ValueError(f'기준 프레임 {k}가 범위(1..{n - 1}) 밖입니다.')
    parts = []
    if n - k >= 2:   # 앞쪽이 기준 프레임 하나뿐이면(마지막 프레임 기준) 뒤쪽만 추적합니다.
        parts.append(('forward', list(range(k, n))))
    parts.append(('backward', list(range(k, -1, -1))))
    return parts


def make_view(case, cam, order, view):
    """case의 metadata.json(frame_num만 바꿈)과 color/<cam>/<order[i]>.png → view/color/<cam>/<i>.png 링크."""
    meta = json.loads((case / 'metadata.json').read_text())
    (view / f'color/{cam}').mkdir(parents=True)
    for i, f in enumerate(order):
        src = (case / f'color/{cam}/{f}.png').resolve()
        if not src.is_file():
            raise FileNotFoundError(f'프레임 그림이 없습니다: camera {cam} frame {f}')
        os.symlink(src, view / f'color/{cam}/{i}.png')
    (view / 'metadata.json').write_text(json.dumps({**meta, 'frame_num': len(order)}))
    return int(meta['frame_num'])


def merge(kind, out, parts, n, k, started):
    """구간별 결과(part_out, order)를 out에 원래 프레임 번호로 합칩니다."""
    sub = MASK_DIR[kind]
    (out / sub).mkdir(parents=True)
    taken, seg_rows = set(), []
    first = None
    for name, order, part_out in parts:
        rec = json.loads((part_out / 'record.json').read_text())
        first = first or (rec, part_out)
        for i, f in enumerate(order):
            mask = part_out / sub / f'{i}.png'
            if f in taken or not mask.is_file():
                continue
            shutil.move(str(mask), str(out / sub / f'{f}.png'))
            taken.add(f)
        # 양손(sam_hand_rotate.run_sides): 손별 마스크 sides/<side>/도 같은 규칙(앞 구간 우선)으로 원래 프레임 번호에 둡니다.
        for side_dir in sorted((part_out / 'sides').glob('*')) if (part_out / 'sides').is_dir() else []:
            target = out / 'sides' / side_dir.name
            target.mkdir(parents=True, exist_ok=True)
            for i, f in enumerate(order):
                mask = side_dir / f'{i}.png'
                if mask.is_file() and not (target / f'{f}.png').exists():
                    shutil.move(str(mask), str(target / f'{f}.png'))
        seg_rows.append({'direction': name, 'frames': len(order), 'first_frame': order[0], 'last_frame': order[-1],
                         'nonempty_frames': rec.get('nonempty_frames'), 'wall_s': rec.get('wall_s'),
                         'record': {key: rec[key] for key in ('seed_attempt_used', 'selected_candidate', 'seed_area',
                                                              'seeds', 'track_method', 'positive_points_covered')
                                    if key in rec}})
    rec, part_out = first
    shutil.copytree(part_out / 'seed', out / 'seed')
    empty = [f for f in range(n) if f not in taken]
    rec.update(frames=n, nonempty_frames=n - len(empty), empty_frames=empty, seed_frame=k, segments=seg_rows,
               wall_s=round(time.monotonic() - started, 1),
               note=rec.get('note', '') + f' Seed frame {k}: tracked forward {k}->{n - 1} and backward {k}->0 '
                                         'on time-ordered copies, then merged (frame k from the forward pass).')
    (out / 'record.json').write_text(json.dumps(rec, indent=2, ensure_ascii=False))
    return rec


def run_segments(kind, case, cam, k, out, call):
    """call(view_case, part_out)를 구간마다 부르고 합칩니다. out은 새 폴더여야 합니다(원래 추적기와 같음)."""
    case, out = Path(case).resolve(), Path(out).resolve()
    if out.exists():
        raise FileExistsError(f'출력 폴더가 이미 있습니다: {out}')
    n = int(json.loads((case / 'metadata.json').read_text())['frame_num'])
    work = out.parent / f'.seed-{out.name}'
    shutil.rmtree(work, ignore_errors=True)
    started = time.monotonic()
    try:
        parts = []
        for name, order in segments(n, k):
            view = work / f'view-{name}'
            make_view(case, cam, order, view)
            part_out = work / name
            print(f'SAM: 기준 프레임 {k} · cam {cam} {"앞으로" if name == "forward" else "뒤로"} '
                  f'{order[0]}→{order[-1]} ({len(order)}프레임)', flush=True)
            call(view, part_out)
            parts.append((name, order, part_out))
        out.mkdir(parents=True)
        rec = merge(kind, out, parts, n, k, started)
    except BaseException:
        shutil.rmtree(out, ignore_errors=True)
        raise
    finally:
        shutil.rmtree(work, ignore_errors=True)
    print(f'SEED_TRACK_COMPLETE {kind} cam {cam} seed {k} nonempty {rec["nonempty_frames"]}/{n}', flush=True)
    return rec


def load_tracker(path):
    spec = importlib.util.spec_from_file_location('object_tracker', path)
    tracker = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tracker)
    return tracker


def object_job(tracker, tracker_path, case, job, k):
    """sam_object_multi.py와 같이 추적기 main()을 원래 명령줄 인자로 부르되, 기준 프레임 사본 위에서 부릅니다."""
    def call(view, part_out):
        sys.argv = [str(tracker_path), '--case', str(view), '--cam', str(job['cam']), *job['args'], '--out', str(part_out)]
        tracker.main()
    return run_segments('object', case, int(job['cam']), k, job['out'], call)


def hand_job(p, case, job, thresh, k):
    """sam_hand_rotate.run_job()(카메라 2의 180° 회전 포함)을 기준 프레임 사본 위에서 부릅니다."""
    import sam_hand_rotate as hand

    def call(view, part_out):
        hand.run_job(p, view, {**job, 'out': part_out}, thresh)
    return run_segments('hand', case, job['cam'], k, job['out'], call)


def shared_predictor():
    """build_sam3_predictor가 처음 만든 모델을 계속 돌려주게 합니다(sam_object_multi.py와 같은 방식)."""
    import sam3.model_builder as builder
    original, cache = builder.build_sam3_predictor, {}

    def shared(*args, **kwargs):
        key = json.dumps([args, kwargs], sort_keys=True, default=str)
        if key not in cache:
            cache[key] = original(*args, **kwargs)
        return cache[key]
    builder.build_sam3_predictor = shared
    return builder


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('kind', choices=['object', 'hand'])
    ap.add_argument('--case', type=Path, required=True)
    ap.add_argument('--seed-frame', type=int, required=True)
    ap.add_argument('--jobs', required=True)
    ap.add_argument('--tracker', type=Path, help='object: sam_object_point_track.py')
    ap.add_argument('--threshold', type=float, default=0.5)
    ap.add_argument('--grounding_batch_size', type=int, default=4)
    a = ap.parse_args()
    sys.path.insert(0, str(HERE))
    builder = shared_predictor()
    if a.kind == 'object':
        if not a.tracker:
            ap.error('object needs --tracker')
        tracker = load_tracker(a.tracker)
        for job in json.loads(a.jobs):
            object_job(tracker, a.tracker, a.case, job, a.seed_frame)
        return
    import sam_hand_rotate as hand
    p = builder.build_sam3_predictor(version='sam3.1', use_fa3=False)
    p.model.batched_grounding_batch_size = a.grounding_batch_size
    p.model.postprocess_batch_size = a.grounding_batch_size
    for job in hand.parse_jobs(a.jobs):
        hand_job(p, a.case.resolve(), job, a.threshold, a.seed_frame)


if __name__ == '__main__':
    main()
