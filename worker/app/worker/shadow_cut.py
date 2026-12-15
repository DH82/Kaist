"""손 마스크 안 바닥 그림자 지우기: 책상 위에서 물건을 집을 때 엄지·검지 사이(손가락 사이)로 보이는
그림자 진 책상을 SAM3가 손으로 함께 잡은 곳을 손 마스크에서 뺍니다.

프레임마다(CPU, 프레임당 수 ms):
  피부 기준 = 손 마스크 안쪽(9px 깎은 곳)의 Lab 중앙값, 책상 그림자 기준 = 손 바로 바깥 고리(물체 마스크 제외) 중 피부 밝기의 55% 이하인 곳의 Lab 중앙값
  후보 = 손 마스크 안에서 밝기가 피부의 dark%(기본 30) 이하이고, 색이 피부보다 책상 그림자에 더 가까운 픽셀 → 3×3 열기 → 30px 이상 덩어리
  덩어리 둘레의 반그림자(피부의 65% 이하·책상 그림자에 더 가까움)를 3px까지 더해 손 마스크에서 뺍니다.
  가장자리 띠: 손가락 아래로 SAM3가 2~4px 넘어 잡은 가는 그림자는 위 덩어리 조건(열기·30px)에 걸러지므로,
  손 마스크 가장자리 6px 안에서 피부의 50% 이하로 어둡고 책상 그림자에 더 가까운 픽셀을 손 바깥과 맞닿은 곳부터 이어서 뺍니다.
손 바깥에 그림자 진 책상이 거의 없으면(손이 물체 위에 있을 때 등) 그 프레임은 건드리지 않습니다. 물체 마스크는 바뀌지 않습니다.
(12-10 ep_20261209_014640·015606·035116 시험: 카메라 3번 초반·마지막 구간 집중 제거, 손이 조각난 프레임 0.
 가장자리 띠 추가 후 015606·035116 손 마스크 안 아주 어두운(피부 50% 이하) 픽셀 약 70~90% 감소, 분홍 천 장면도 피부 안 깎임)

지우는 기준(dark, 피부 밝기 대비 %, 기본 30): 사용자가 PC 설정·검수 화면에서 바꿉니다. 낮출수록 더 어두운 곳만 지웁니다(덜 지움).
  덩어리 기준 = dark, 반그림자 넓히기 = dark+10, 가장자리 띠 = dark-5 (기본값 30일 때 30/40/25, 예전 기본값 55는 55/65/50).
  카메라마다 다르게 하려면 "darks":[cam0,cam1,cam2,cam3] (있으면 dark보다 우선).

CLI (sam-env 등 cv2·numpy가 있는 python):
  python shadow_cut.py < {"jobs":[{"cam":0,"hand_dir":"..","object_dir":"..","color_dir":"..","from":0,"to":149}],"out":"<새 폴더>","dark":55}
  out/<cam>_<frame>.png 에 바뀐 손 마스크만 쓰고, 마지막 줄에 요약 JSON을 출력합니다.

미리보기(검수 화면에서 기준 슬라이더를 끌며 지워질 곳 보기, 저장하지 않음):
  python shadow_cut.py < {"preview":[{"cam":0,"hand":"<손 마스크 png>","object":"<물체 png 또는 없음>","color":"<원본 png>"}]}
  카메라마다 '픽셀이 처음 지워지는 기준(%)' 지도(8비트 PNG, 0 = 100%까지 안 지워짐)를 base64로 출력합니다.
  화면은 지도 값이 1~슬라이더 값인 픽셀을 칠하면 됩니다(기준을 올리면 지우는 곳이 늘어나기만 하므로).
"""
import base64
import json
import os
import sys

import cv2
import numpy as np

DARK_PCT = 55      # 책상 그림자 색을 잡는 고정 기준(피부 밝기 대비 %). 지우는 기준과 상관없이 고정(70 이상에 맞추면 그늘진 손가락까지 지워짐).
DARK_DEFAULT = 30  # 기본 지우는 기준(%). 12-14: 55는 손가락 그늘까지 지우는 경우가 있어 30으로 낮춤.
DARK_MIN, DARK_MAX = 0, 100   # 사용자가 고를 수 있는 범위(0 = 지우지 않음, 100 = 피부보다 어두운 그림자색은 모두)
SOFT_ADD = 0.10    # 덩어리 둘레로 넓힐 때(반그림자): dark + 0.10
OPEN = 3           # 열기 크기(px): 이보다 가는 점·선은 버립니다(손가락 사이 틈은 가늘어서 크게 잡지 않음)
MIN_BLOB = 30      # 이보다 작은 덩어리는 버립니다(px)
GROW = 3           # 둘레 넓히기 횟수(1회 = 1px)
CORE = 9           # 피부 기준을 잡을 때 손 마스크를 깎는 크기(px)
RING_OUT, RING_IN = 15, 5   # 책상 그림자 기준을 볼 손 바깥 고리(팽창 크기)
MIN_BG = 10        # 고리 안 그림자 진 책상이 이보다 적으면(px) 그 프레임은 건드리지 않습니다. 50이면 밝은 책상 장면이 기준 100%에서도 통째로 건너뛰어져 낮춤(12-15, 30개 에피소드 비교)
L_WEIGHT = 0.4     # 색 거리에서 밝기(L) 비중
EDGE = 6           # 가장자리 띠: 손 마스크 바깥에서 이 거리(px) 안
EDGE_SUB = 0.05    # 가장자리 띠 밝기 기준(더 엄격): dark - 0.05
MIN_PX = 10        # 프레임에서 이보다 적게 바뀌면 쓰지 않습니다


def check_dark(v):
    """지우는 기준(%)을 확인해 정수로 돌려줍니다(None이면 기본값)."""
    if v is None:
        return DARK_DEFAULT
    if isinstance(v, bool) or not isinstance(v, (int, float)) or v != int(v) or not DARK_MIN <= v <= DARK_MAX:
        raise ValueError(f'그림자 지우기 기준은 {DARK_MIN}~{DARK_MAX} 사이 정수(%)여야 합니다: {v!r}')
    return int(v)


def cut_frame(hand, obj, img, dark=DARK_DEFAULT):
    """hand/obj: bool HxW(obj는 None 가능), img: BGR, dark: 기준(피부 밝기 대비 %) -> 지울 픽셀(bool HxW)"""
    DARK = dark / 100
    SOFT, EDGE_DARK = DARK + SOFT_ADD, DARK - EDGE_SUB
    none = np.zeros_like(hand)
    if not hand.any():
        return none
    hu = hand.astype(np.uint8)
    core = cv2.erode(hu, np.ones((CORE, CORE), np.uint8)) > 0
    if core.sum() < 200:
        return none
    L = cv2.cvtColor(img, cv2.COLOR_BGR2LAB).astype(np.float32)
    skin = np.median(L[core], axis=0)
    sl = skin[0]
    ring = (cv2.dilate(hu, np.ones((RING_OUT, RING_OUT), np.uint8)) > 0) & \
           ~(cv2.dilate(hu, np.ones((RING_IN, RING_IN), np.uint8)) > 0)
    if obj is not None:
        ring &= ~obj
    bg = ring & (L[..., 0] < sl * DARK_PCT / 100)   # 책상 그림자 색 기준은 기준값과 상관없이 고정(바꾸는 건 지우는 정도만)
    if bg.sum() < MIN_BG:
        return none
    table = np.median(L[bg], axis=0)
    w = np.array([L_WEIGHT, 1, 1], np.float32)
    nearer = (((L - table) * w) ** 2).sum(-1) < (((L - skin) * w) ** 2).sum(-1)
    cand = hand & (L[..., 0] < sl * DARK) & nearer
    cand = cv2.morphologyEx(cand.astype(np.uint8), cv2.MORPH_OPEN, np.ones((OPEN, OPEN), np.uint8))
    n, lab, st, _ = cv2.connectedComponentsWithStats(cand, 8)
    keep = np.zeros_like(hand)
    for i in range(1, n):
        if st[i, 4] >= MIN_BLOB:
            keep |= lab == i
    grow = keep.copy()
    if keep.any():
        soft = hand & (L[..., 0] < sl * SOFT) & nearer
        for _ in range(GROW):
            grow = ((cv2.dilate(grow.astype(np.uint8), np.ones((3, 3), np.uint8)) > 0) & soft) | keep
    # 가장자리 띠: 손가락 아래로 SAM3가 넘어 잡은 가는 그림자. 손 바깥과 맞닿은 어두운 픽셀만 바깥쪽부터 이어서 뺍니다.
    dist = cv2.distanceTransform(hu, cv2.DIST_L2, 3)
    band = hand & (dist <= EDGE) & (L[..., 0] < sl * EDGE_DARK) & nearer
    outside = ~hand
    seed = band & (cv2.dilate(outside.astype(np.uint8), np.ones((3, 3), np.uint8)) > 0)
    edge = seed.copy()
    for _ in range(EDGE):
        nxt = (cv2.dilate(edge.astype(np.uint8), np.ones((3, 3), np.uint8)) > 0) & band
        if (nxt == edge).all():
            break
        edge = nxt
    return grow | edge


def level_map(hand, obj, img):
    """기준 DARK_MIN~DARK_MAX(%)마다 cut_frame을 돌려, 픽셀마다 처음 지워지는 기준값을 담은 uint8 지도(0 = 안 지워짐).
    손 둘레만 잘라 계산합니다(가장 큰 이웃 연산인 바깥 고리 15px보다 넉넉히 둘러 잘라 결과는 전체 이미지 계산과 같음)."""
    out = np.zeros(hand.shape, np.uint8)
    ys, xs = np.nonzero(hand)
    if not len(ys):
        return out
    m = RING_OUT + EDGE + 10
    y0, y1 = max(0, ys.min() - m), min(hand.shape[0], ys.max() + m + 1)
    x0, x1 = max(0, xs.min() - m), min(hand.shape[1], xs.max() + m + 1)
    h, o, im = hand[y0:y1, x0:x1], None if obj is None else obj[y0:y1, x0:x1], img[y0:y1, x0:x1]
    sub = out[y0:y1, x0:x1]
    # 기준 0은 아무것도 지우지 않으므로(밝기 < 0) 1부터 셉니다 → 지도 값 0 = 안 지워짐과 겹치지 않습니다.
    for d in range(DARK_MAX, max(DARK_MIN, 1) - 1, -1):   # 높은 기준부터: 낮은 기준에서도 지워지면 값이 더 낮게 덮입니다
        sub[cut_frame(h, o, im, d)] = d
    return out


def _preview_one(it):
    hand = cv2.imread(it['hand'], cv2.IMREAD_GRAYSCALE)
    img = cv2.imread(it['color'], cv2.IMREAD_COLOR)
    if img is None:
        raise FileNotFoundError(it['color'])
    if hand is None:
        hand = np.zeros(img.shape[:2], np.uint8)
    op = it.get('object')
    obj = cv2.imread(op, cv2.IMREAD_GRAYSCALE) > 127 if op and os.path.isfile(op) else None
    lv = level_map(hand > 127, obj, img)
    ok, png = cv2.imencode('.png', lv)
    return {'cam': int(it['cam']), 'width': int(lv.shape[1]), 'height': int(lv.shape[0]),
            'png': base64.b64encode(png.tobytes()).decode()}


def preview(items):
    # 카메라마다 독립이라 프로세스를 나눠 동시에 계산합니다(카메라당 약 0.15초).
    import multiprocessing as mp
    with mp.get_context('fork').Pool(min(len(items), 4, os.cpu_count() or 1), initializer=_init_worker) as pool:
        return pool.map(_preview_one, items)


def run_job(job, out_dir):
    cam, a, b = int(job['cam']), int(job['from']), int(job['to'])
    hdir, odir, cdir = job['hand_dir'], job['object_dir'], job['color_dir']
    dark = check_dark(job.get('dark'))
    frames = sorted(int(n[:-4]) for n in os.listdir(hdir) if n.endswith('.png') and n[:-4].isdigit()) \
        if os.path.isdir(hdir) else []
    changed = px_total = 0
    todo = [f for f in frames if a <= f <= b]
    for i, f in enumerate(todo):
        if i % 10 == 0:
            print(json.dumps({'p': {'cam': cam, 'frac': round(i / max(1, len(todo)), 3)}}), flush=True)
        hand = cv2.imread(os.path.join(hdir, f'{f}.png'), cv2.IMREAD_GRAYSCALE) > 127
        op = os.path.join(odir, f'{f}.png')
        obj = cv2.imread(op, cv2.IMREAD_GRAYSCALE) > 127 if os.path.isfile(op) else None
        img = cv2.imread(os.path.join(cdir, f'{f}.png'), cv2.IMREAD_COLOR)
        if img is None:
            raise FileNotFoundError(os.path.join(cdir, f'{f}.png'))
        cut = cut_frame(hand, obj, img, dark)
        removed = int(cut.sum())
        if removed >= MIN_PX:
            cv2.imwrite(os.path.join(out_dir, f'{cam}_{f}.png'), (hand & ~cut).astype(np.uint8) * 255)
            changed += 1
            px_total += removed
    return {'cam': cam, 'changed_frames': changed, 'removed_px': px_total, 'dark': dark}


def _init_worker():
    cv2.setNumThreads(1)  # 카메라마다 프로세스 1개: OpenCV 내부 스레드까지 겹치지 않게


def _run(args):
    return run_job(*args)


def main():
    # 카메라(작업)별 계산은 서로 독립이라 프로세스를 나눠 동시에 돌립니다(결과는 순서대로 출력, 내용은 순차 실행과 같음).
    req = json.load(sys.stdin)
    if 'preview' in req:
        print(json.dumps({'ok': True, 'maps': preview(req['preview']), 'min': DARK_MIN, 'max': DARK_MAX}), flush=True)
        return
    out = req['out']
    os.makedirs(out, exist_ok=False)
    dark = check_dark(req.get('dark'))
    darks = req.get('darks')
    if darks is not None:
        if not isinstance(darks, list) or len(darks) != 4:
            raise ValueError('카메라별 그림자 기준은 카메라 4대 값이어야 합니다.')
        darks = [check_dark(v) for v in darks]
    jobs = [{**job, 'dark': darks[int(job['cam'])] if darks else dark} for job in req['jobs']]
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
