"""손·물체 사이 빈틈 채우기: SAM3 물체 마스크가 손 윤곽에서 몇 px 못 미치거나 손가락 사이 물체를 놓친 곳을 물체로 채웁니다.

프레임마다(CPU, 프레임당 수 ms):
  후보 = 손과 물체 마스크를 닫았을 때(close) 생기는, 둘 다 아닌 픽셀 중 손·물체 둘 다에 가까운 곳(손가락 사이·경계 틈)
  후보 영역마다 주변의 물체·손·배경(둘 다 아닌 곳) 색(Lab 중앙값)을 구해, 픽셀 색이 물체 쪽에 가장 가까운 것만 물체로 칠합니다.
손으로는 칠하지 않습니다(손목 경계 정리로 잘라 낸 팔뚝이 되살아나지 않게). 손 마스크는 바뀌지 않습니다.

CLI (sam-env 등 cv2·numpy가 있는 python):
  python gap_fill.py < {"jobs":[{"cam":0,"hand_dir":"..","object_dir":"..","color_dir":"..","from":0,"to":149}],"out":"<새 폴더>"}
  out/<cam>_<frame>.png 에 바뀐 물체 마스크만 쓰고, 마지막 줄에 요약 JSON을 출력합니다.
"""
import json
import os
import sys

import cv2
import numpy as np

CLOSE = 21         # 닫기 지름(px): 이보다 좁은 손·물체 사이 틈을 후보로 봅니다
NEAR = 12          # 후보는 손과 물체 양쪽에서 이 거리(px) 안이어야 합니다
RING = 9           # 후보 주변 색을 볼 고리 폭(px)
MAX_DE = 28.0      # 물체 색과 이보다 멀면 칠하지 않습니다(Lab 거리)
L_WEIGHT = 0.4     # 밝기(L) 비중: 그늘진 물체도 같은 물체로 보도록 색(a,b)을 더 봅니다
MIN_PX = 4         # 프레임에서 이보다 적게 바뀌면 쓰지 않습니다


def disk(d):
    return cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (d, d))


def fill_frame(hand, obj, img):
    """hand/obj: bool HxW, img: BGR -> 새 물체 마스크(bool), 칠한 픽셀 수"""
    if not hand.any() or not obj.any():
        return obj, 0
    u = (hand | obj).astype(np.uint8)
    near = (cv2.dilate(hand.astype(np.uint8), disk(2 * NEAR + 1)) > 0) & \
           (cv2.dilate(obj.astype(np.uint8), disk(2 * NEAR + 1)) > 0)
    cand = (cv2.morphologyEx(u, cv2.MORPH_CLOSE, disk(CLOSE)) > 0) & ~(hand | obj) & near
    if not cand.any():
        return obj, 0
    L = cv2.cvtColor(img, cv2.COLOR_BGR2LAB).astype(np.float32)
    L[..., 0] *= L_WEIGHT
    n, lab, st, _ = cv2.connectedComponentsWithStats(cand.astype(np.uint8), 8)
    out = obj.copy()
    added = 0
    free = ~(hand | obj | cand)
    for i in range(1, n):
        x, y, w, h, _ = st[i]
        pad = RING + 2
        x0, y0 = max(0, x - pad), max(0, y - pad)
        x1, y1 = min(hand.shape[1], x + w + pad), min(hand.shape[0], y + h + pad)
        reg = lab[y0:y1, x0:x1] == i
        ring = (cv2.dilate(reg.astype(np.uint8), disk(2 * RING + 1)) > 0) & ~reg
        Lc = L[y0:y1, x0:x1]
        refs = {}
        for name, m in (('obj', obj), ('hand', hand), ('bg', free)):
            sel = ring & m[y0:y1, x0:x1]
            if sel.sum() >= 8:
                refs[name] = np.median(Lc[sel], axis=0)
        if 'obj' not in refs:
            continue
        px = Lc[reg]
        dist = {k: np.linalg.norm(px - v, axis=1) for k, v in refs.items()}
        best = np.full(len(px), True)
        for k, dk in dist.items():
            if k != 'obj':
                best &= dist['obj'] < dk
        best &= dist['obj'] < MAX_DE
        if best.any():
            ys, xs = np.nonzero(reg)
            out[ys[best] + y0, xs[best] + x0] = True
            added += int(best.sum())
    return out, added


def run_job(job, out_dir):
    cam, a, b = int(job['cam']), int(job['from']), int(job['to'])
    hdir, odir, cdir = job['hand_dir'], job['object_dir'], job['color_dir']
    frames = sorted(int(n[:-4]) for n in os.listdir(odir) if n.endswith('.png') and n[:-4].isdigit()) \
        if os.path.isdir(odir) else []
    changed = px_total = 0
    todo = [f for f in frames if a <= f <= b]
    for i, f in enumerate(todo):
        if i % 10 == 0:
            print(json.dumps({'p': {'cam': cam, 'frac': round(i / max(1, len(todo)), 3)}}), flush=True)
        hp = os.path.join(hdir, f'{f}.png')
        if not os.path.isfile(hp):
            continue
        hand = cv2.imread(hp, cv2.IMREAD_GRAYSCALE) > 127
        obj = cv2.imread(os.path.join(odir, f'{f}.png'), cv2.IMREAD_GRAYSCALE) > 127
        img = cv2.imread(os.path.join(cdir, f'{f}.png'), cv2.IMREAD_COLOR)
        if img is None:
            raise FileNotFoundError(os.path.join(cdir, f'{f}.png'))
        new, added = fill_frame(hand, obj, img)
        if added >= MIN_PX:
            cv2.imwrite(os.path.join(out_dir, f'{cam}_{f}.png'), new.astype(np.uint8) * 255)
            changed += 1
            px_total += added
    return {'cam': cam, 'changed_frames': changed, 'filled_px': px_total}


def _init_worker():
    cv2.setNumThreads(1)  # 카메라마다 프로세스 1개: OpenCV 내부 스레드까지 겹치지 않게


def _run(args):
    return run_job(*args)


def main():
    # 카메라(작업)별 계산은 서로 독립이라 프로세스를 나눠 동시에 돌립니다(결과는 순서대로 출력, 내용은 순차 실행과 같음).
    req = json.load(sys.stdin)
    out = req['out']
    os.makedirs(out, exist_ok=False)
    jobs = req['jobs']
    res = []
    if jobs:
        import multiprocessing as mp
        with mp.get_context('fork').Pool(min(len(jobs), 4, os.cpu_count() or 1), initializer=_init_worker) as pool:
            for r in pool.imap(_run, [(job, out) for job in jobs]):
                res.append(r)
                print(json.dumps({'job': r}, ensure_ascii=False), flush=True)
    print(json.dumps({'ok': True, 'jobs': res}, ensure_ascii=False), flush=True)


if __name__ == '__main__':
    main()
