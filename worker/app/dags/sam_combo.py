#!/usr/bin/env python3
"""손 포인트 추적 → 물체 포인트 추적 → (선택) 빈 마스크 채우기 계산을 SAM3.1 모델 한 번 로드로 합니다.

왜: 지금까지는 손(sam_hand_rotate.py), 물체(sam_object_multi.py), 빈 마스크 채우기(worker/sam_wand_server.py)가
각각 새 프로세스에서 같은 모델(build_sam3_predictor(version='sam3.1', use_fa3=False))을 다시 읽었습니다
(손·물체 각 약 12초, 채우기 약 15초 + 프로세스 시작). 이 파일은 그 세 코드를 고치지 않고 모듈로 불러,
build_sam3_predictor가 처음 만든 모델을 돌려주게 해서 차례로 부릅니다(sam_object_multi.py와 같은 방식).
- 손: sam_hand_rotate.run_job() 그대로(카메라 2의 180° 회전 포함). 배치 크기 4(원래 손 main과 같음).
- 물체: 추적기 main()을 카메라마다 원래 명령줄 인자로 호출(원래 sam_object_multi와 같음). 배치 크기 4는 main이 직접 맞춤.
- 채우기: sam_wand_server.fill()을 원래 요청 형식 그대로 부릅니다. 배치 크기는 마법봉 서버와 같은 모델 기본값으로 되돌립니다.
  대상은 mask_editor.fill_source와 같은 규칙(손='hand', 물체=sam3_settings.json의 prompt, 64px 미만 프레임,
  비어 있는 프레임과 채워진 프레임이 모두 있는 카메라·대상만)으로 방금 만든 손·물체 마스크에서 고릅니다.
  결과(out/<cam>_<obj>_<f>.png)는 저장하지 않고 남겨 두면, SAM3 후 Worker가 mask_editor apply_fill로 저장합니다(수정 이력 포함).

사용: sam-env python sam_combo.py --case <03_prepared/ep> --hand-jobs '<sam_hand_rotate jobs>' \\
        --object-tracker <sam_object_point_track.py> --object-jobs '<sam_object_multi jobs>' [--fill '{"out":..}']
카메라 하나라도 실패하면 멈춥니다(호출한 쪽이 원래 방식으로 다시 하지 않고 실패로 처리).
"""
import argparse
import importlib.util
import json
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
WAND = HERE.parent / 'worker' / 'sam_wand_server.py'
FILL_MIN_PX = 64


def area(path):
    """mask_editor.fill_source와 같은 픽셀 수(-1 = 파일 없음)."""
    from PIL import Image
    if not path.is_file():
        return -1
    with Image.open(path) as im:
        return sum(im.convert('L').histogram()[1:])


def fill_jobs(case, hand_jobs, object_jobs, texts, min_px):
    n = int(json.loads((case / 'metadata.json').read_text())['frame_num'])
    hand = {int(j['cam']): Path(j['out']) / '1' for j in hand_jobs}
    obj = {int(j['cam']): Path(j['out']) / '0' for j in object_jobs}
    dirs = {1: hand, 0: obj}
    jobs, areas = [], {}
    for o in (1, 0):
        if not texts.get(str(o)):
            continue
        for cam in range(4):
            if cam not in dirs[o] or cam not in dirs[1 - o]:
                continue
            a = [area(dirs[o][cam] / f'{f}.png') for f in range(n)]
            areas[f'{cam}_{o}'] = a
            if not any(x < min_px for x in a) or not any(x >= min_px for x in a):
                continue
            jobs.append({'cam': cam, 'obj': o, 'text': texts[str(o)], 'frames': n, 'areas': a,
                         'mask_dir': str(dirs[o][cam]), 'other_dir': str(dirs[1 - o][cam]),
                         'color_dir': str(case / f'color/{cam}')})
    return jobs, areas


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--case', type=Path, required=True)
    ap.add_argument('--hand-jobs', required=True)
    ap.add_argument('--object-tracker', type=Path, required=True)
    ap.add_argument('--object-jobs', required=True)
    ap.add_argument('--fill', default=None)
    ap.add_argument('--seed-frame', type=int, default=0, help='기준 프레임(테스트 옵션): k에서 앞뒤로 추적(sam_seed_frame.py)')
    a = ap.parse_args()
    case = a.case.resolve()
    hand_jobs, object_jobs = json.loads(a.hand_jobs), json.loads(a.object_jobs)
    sys.path.insert(0, str(HERE))

    import sam_slim
    sam_slim.install()  # GPU 메모리 절약(KAIST_SAM_SLIM=0이면 이전 버전)
    import sam3.model_builder as builder
    original, cache = builder.build_sam3_predictor, {}

    def shared(*args, **kwargs):
        key = json.dumps([args, kwargs], sort_keys=True, default=str)
        if key not in cache:
            cache[key] = original(*args, **kwargs)
        return cache[key]
    builder.build_sam3_predictor = shared

    started = time.monotonic()
    p = builder.build_sam3_predictor(version='sam3.1', use_fa3=False)
    defaults = (p.model.batched_grounding_batch_size, p.model.postprocess_batch_size)
    print(f'[SAM3 한 번 로드] 손·물체{"·빈 마스크 채우기" if a.fill else ""}를 같은 모델로 계산합니다 '
          f'(모델 준비 {time.monotonic() - started:.1f}초)', flush=True)

    # 손: sam_hand_rotate.main()과 같은 설정(threshold 0.5, batch 4)
    import sam_hand_rotate as hand
    p.model.batched_grounding_batch_size = 4
    p.model.postprocess_batch_size = 4
    t = time.monotonic()
    seed_mod = None
    if a.seed_frame:
        import sam_seed_frame as seed_mod
        print(f'[SAM3 한 번 로드] 기준 프레임 {a.seed_frame}에서 앞뒤로 추적합니다 (테스트 옵션)', flush=True)
    for job in hand.parse_jobs(json.dumps(hand_jobs)):
        if seed_mod:
            seed_mod.hand_job(p, case, job, 0.5, a.seed_frame)
        else:
            hand.run_job(p, case, job, 0.5)
    print(f'[SAM3 한 번 로드] 손 {len(hand_jobs)}대 완료 ({time.monotonic() - t:.1f}초)', flush=True)

    # 물체: sam_object_multi.py와 같이 추적기 main()을 카메라마다 호출
    spec = importlib.util.spec_from_file_location('object_tracker', a.object_tracker)
    tracker = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tracker)
    t = time.monotonic()
    for job in object_jobs:
        if seed_mod:
            seed_mod.object_job(tracker, a.object_tracker, case, job, a.seed_frame)
            continue
        sys.argv = [str(a.object_tracker), '--case', str(case), '--cam', str(job['cam']), *job['args'], '--out', job['out']]
        tracker.main()
    print(f'[SAM3 한 번 로드] 물체 {len(object_jobs)}대 완료 ({time.monotonic() - t:.1f}초)', flush=True)

    if a.fill:
        req = json.loads(a.fill)
        out = Path(req['out'])
        min_px = int(req.get('min_px') or FILL_MIN_PX)
        jobs, areas = fill_jobs(case, hand_jobs, object_jobs, req.get('texts') or {}, min_px)
        record = {'ok': True, 'min_px': min_px, 'gap': int(req.get('gap') or 10), 'areas': areas, 'jobs': []}
        if jobs:
            empty = sum(sum(1 for x in j['areas'] if x < min_px) for j in jobs)
            print(f'[SAM3 한 번 로드] 빈 마스크 채우기 계산: 카메라·대상 {len(jobs)}곳 · 빈 프레임 {empty}개', flush=True)
            p.model.batched_grounding_batch_size, p.model.postprocess_batch_size = defaults  # 마법봉 서버와 같은 설정
            t = time.monotonic()
            spec = importlib.util.spec_from_file_location('sam_wand_server', WAND)
            wand = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(wand)  # 모델은 위에서 만든 것을 그대로 받습니다(build_sam3_predictor 공유)
            import torch
            with torch.inference_mode():
                resp = wand.fill({'type': 'fill', 'jobs': jobs, 'out': str(out), 'min_px': min_px, 'gap': record['gap']})
            record.update(ok=bool(resp.get('ok')), jobs=resp.get('jobs', []))
            print(f'[SAM3 한 번 로드] 빈 마스크 채우기 계산 완료 ({time.monotonic() - t:.1f}초) · '
                  + ' · '.join(f"카메라{j['cam'] + 1} {'손' if j['obj'] == 1 else '물체'} {j['filled']}/{j['empty']}" for j in record['jobs']),
                  flush=True)
        else:
            print('[SAM3 한 번 로드] 빈 마스크 채우기: 채울 프레임이 없습니다.', flush=True)
        out.mkdir(parents=True, exist_ok=True)
        (out / 'record.json').write_text(json.dumps(record, ensure_ascii=False))
    print(f'SAM_COMBO_COMPLETE {time.monotonic() - started:.1f}s', flush=True)


if __name__ == '__main__':
    main()
