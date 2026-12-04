"""SAM3 손 마스크의 손목 경계 정리: 프레임마다 들쭉날쭉한 손목 경계를 팔 축에 수직인 직선으로 자르고,
앞뒤 프레임과 위치·기울기를 맞춥니다(추가 모델 없이 CPU, 카메라당 150프레임 약 3초).

프레임·손(연결 영역)마다:
  손바닥 중심 p(거리 변환 상위 영역의 중심, 반지름 r)
  손목 경계 = 바깥쪽이 피부색으로 이어지는 가장 긴 윤곽 구간(그 너머에 팔뚝이 있고, 안쪽이 손바닥만큼 넓어야 함)
  팔 축 u = 손목 너머 피부 영역 방향, 자르는 깊이 d = 손목 경계 점들의 u 방향 위치 중앙값
시간: 손별로 이어 붙여 u의 각도·d를 7프레임 중앙값으로 맞추고, 팔 방향이 30° 넘게 튀는 프레임은 건너뜁니다.
적용: 직선 너머 픽셀은 지우고, 직선 앞의 홈은 손목 근처 마스크의 볼록 껍질로 채웁니다.
손목이 안 보이거나(소매·가림·화면 밖) 판단이 애매한 프레임, 손 면적의 10% 넘게 바뀌는 프레임은 그대로 둡니다.

CLI (sam-env 등 cv2·numpy가 있는 python):
  python wrist_cut.py < {"jobs":[{"cam":0,"mask_dir":"..","color_dir":"..","from":0,"to":149}],"out":"<새 폴더>"}
  out/<cam>_<frame>.png 에 바뀐 프레임만 쓰고, 마지막 줄에 요약 JSON을 출력합니다.
"""
import json
import os
import sys

import cv2
import numpy as np

WIN = 7            # temporal median window (frames)
SKIN_DE = 22.0     # Lab distance: outside colour counted as "same skin"
MAX_CHANGE = 0.10  # max fraction of a hand's pixels one edit may change
LOCAL_DE = 14.0    # Lab distance inside vs outside the edge for 'skin continues'
MIN_SHIFT = 1.2    # 손목 경계가 평균 이 픽셀보다 덜 움직이면 이미 곧은 것으로 보고 그대로 둡니다
MIN_RUN = 0.6      # wrist run length >= MIN_RUN * palm radius (in contour px)


def lab(img):
    return cv2.cvtColor(img, cv2.COLOR_BGR2LAB).astype(np.float32)


def components(m, min_ratio=0.15):
    """(big hand components, small pieces)"""
    n, lab_, st, _ = cv2.connectedComponentsWithStats(m.astype(np.uint8), 8)
    if n <= 1:
        return [], []
    big = st[1:, cv2.CC_STAT_AREA].max()
    ok = lambda i: st[i, cv2.CC_STAT_AREA] >= max(200, min_ratio * big)
    return [lab_ == i for i in range(1, n) if ok(i)], [lab_ == i for i in range(1, n) if not ok(i)]


def chord(comp, q0, t, r):
    """Longest continuous run of mask pixels on the line through q0 along t (px)."""
    H, W = comp.shape
    best = cur = 0
    for s_ in np.arange(-2.0 * r, 2.0 * r, 1.0):
        x, y = int(round(q0[0] + t[0] * s_)), int(round(q0[1] + t[1] * s_))
        if 0 <= x < W and 0 <= y < H and comp[y, x]:
            cur += 1
            best = max(best, cur)
        else:
            cur = 0
    return best


def arm_axis(cen, u, r, comp, L, ref, wref):
    H, W = comp.shape
    c0 = cen + u * 1.2 * r
    x0, x1 = int(max(0, c0[0] - r)), int(min(W, c0[0] + r + 1))
    y0, y1 = int(max(0, c0[1] - r)), int(min(H, c0[1] + r + 1))
    if x1 <= x0 or y1 <= y0:
        return u
    yy, xx = np.mgrid[y0:y1, x0:x1]
    patch = L[y0:y1, x0:x1]
    sel = ((xx - c0[0]) ** 2 + (yy - c0[1]) ** 2 <= r * r) & ~comp[y0:y1, x0:x1] & \
          ((np.linalg.norm(patch - ref, axis=2) < SKIN_DE) | (np.linalg.norm(patch - wref, axis=2) < LOCAL_DE))
    if sel.sum() < 0.3 * np.pi * r * r:
        return u
    a = np.array([xx[sel].mean(), yy[sel].mean()]) - cen
    if np.linalg.norm(a) < 1e-3:
        return u
    a /= np.linalg.norm(a)
    return a.astype(np.float32) if a @ u > np.cos(np.radians(45)) else u


def forearm(cen, u, t, r, comp, L, ref):
    """A real wrist edge has a broad skin-coloured forearm continuing beyond it
    (finger-to-finger contacts and frame-edge cuts do not)."""
    H, W = comp.shape
    ok = 0
    for k in (0.6, 1.0, 1.4):
        for lat in (0.0, -0.15, 0.15, -0.3, 0.3):   # forearm is narrower than the palm
            q = cen + u * k * r + t * lat * r
            x, y = int(round(q[0])), int(round(q[1]))
            if 0 <= x < W and 0 <= y < H and not comp[y, x] and \
                    np.linalg.norm(L[y, x] - ref) < SKIN_DE * 1.2:
                ok += 1
                break
    return ok >= 2


def analyse(comp, L):
    """손목 경계가 보이면 dict(p, r, u, d, dmin, dmax, lat, ref), 아니면 None."""
    H, W = comp.shape
    dt = cv2.distanceTransform(comp.astype(np.uint8), cv2.DIST_L2, 5)
    r = float(dt.max())
    if r < 4:
        return None
    ys, xs = np.nonzero(dt >= 0.8 * r)      # palm core centroid: steadier than the argmax pixel
    p = np.array([xs.mean(), ys.mean()], np.float32)
    inner = cv2.erode(comp.astype(np.uint8), np.ones((5, 5), np.uint8)) > 0
    ref = np.median(L[inner if inner.sum() > 50 else comp], axis=0)
    cs, _ = cv2.findContours(comp.astype(np.uint8), cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)
    c = max(cs, key=len)[:, 0, :].astype(np.float32)
    n = len(c)
    if n < 30:
        return None
    k = 5
    tang = np.roll(c, -k, 0) - np.roll(c, k, 0)
    nrm = np.stack([tang[:, 1], -tang[:, 0]], 1)
    nrm /= np.linalg.norm(nrm, axis=1, keepdims=True) + 1e-6
    # make normals point outward: test a probe 3 px along normal
    probe = np.clip(np.round(c + 3 * nrm).astype(int), 0, [W - 1, H - 1])
    if comp[probe[:, 1], probe[:, 0]].mean() > 0.5:
        nrm = -nrm
    off = max(4.0, 0.12 * r)
    samples = []
    valid = np.ones(n, bool)
    for t in (off, off * 1.6, off * 2.2):
        q = np.round(c + t * nrm).astype(int)
        inside = (q[:, 0] >= 0) & (q[:, 0] < W) & (q[:, 1] >= 0) & (q[:, 1] < H)
        valid &= inside
        q = np.clip(q, 0, [W - 1, H - 1])
        samples.append(L[q[:, 1], q[:, 0]])
        valid &= ~comp[q[:, 1], q[:, 0]]
    col = np.mean(samples, 0)
    ins = []
    for t in (off, off * 1.6):
        q = np.clip(np.round(c - t * nrm).astype(int), 0, [W - 1, H - 1])
        ins.append(L[q[:, 1], q[:, 0]])
    inc = np.mean(ins, 0)
    # continuous skin across the edge (local colour match), and still roughly skin-coloured overall
    de_ref = np.linalg.norm(col - ref, axis=1)
    skin = ((de_ref < SKIN_DE) |
            ((np.linalg.norm(col - inc, axis=1) < LOCAL_DE) & (de_ref < SKIN_DE * 1.6))) & valid
    # majority smooth (circular)
    ker = 9
    sm = np.convolve(np.r_[skin[-ker:], skin, skin[:ker]].astype(float), np.ones(ker) / ker, 'same')[ker:-ker] > 0.5
    if not sm.any() or sm.all():
        return None
    # circular runs of "skin outside", longest first; accept the first one with a forearm behind it
    start = int(np.argmin(sm))   # a False index to unroll from
    s2 = np.roll(sm, -start)
    runs, cur = [], 0
    for i, v in enumerate(s2):
        if v:
            cur += 1
        if (not v or i == n - 1) and cur:
            end = i if v else i - 1
            runs.append((cur, end))
            cur = 0
    found = False
    for length, end in sorted(runs, reverse=True):
        if length < MIN_RUN * r:
            break
        idx = (np.arange(end - length + 1, end + 1) + start) % n
        Wp = c[idx]
        cen = Wp.mean(0)
        u = cen - p
        if np.linalg.norm(u) < 1e-3:
            continue
        u = u / np.linalg.norm(u)
        t = np.array([-u[1], u[0]])
        # just inside a wrist the hand is wide (palm); just inside fingertips it is a thin finger
        if chord(comp, cen - u * 0.5 * r, t, r) < 0.9 * r:
            continue
        if forearm(cen, u, t, r, comp, L, ref) or forearm(cen, u, t, r, comp, L, np.median(inc[idx], 0)):
            found = True
            break
    if not found:
        return None
    # cut perpendicular to the forearm axis: centroid of skin pixels just beyond the wrist
    u = arm_axis(cen, u, r, comp, L, ref, np.median(inc[idx], 0))
    t = np.array([-u[1], u[0]])
    pr = (Wp - p) @ u
    d = float(np.median(pr))
    lat = (Wp - p) @ t
    return dict(p=p, r=r, u=u, d=d, dmin=float(pr.min()), dmax=float(pr.max()),
                lat=(float(lat.min()), float(lat.max())), run=Wp, ref=ref)


def link(per_frame):
    """per_frame: {f: [info,...]} -> list of tracks {f: info} by nearest palm centre."""
    tracks = []
    last = []
    for f in sorted(per_frame):
        used = set()
        for info in per_frame[f]:
            best, bd = None, 1e9
            for ti, (lf, lp, lr) in enumerate(last):
                if ti in used or f - lf > WIN:
                    continue
                dd = np.linalg.norm(info['p'] - lp)
                if dd < 2.5 * lr and dd < bd:
                    best, bd = ti, dd
            if best is None:
                tracks.append({})
                last.append(None)
                best = len(tracks) - 1
            used.add(best)
            tracks[best][f] = info
            last[best] = (f, info['p'], info['r'])
    return tracks


def smooth(track):
    fs = sorted(track)
    ang = np.unwrap([np.arctan2(track[f]['u'][1], track[f]['u'][0]) for f in fs])
    d = np.array([track[f]['d'] for f in fs])
    lo = np.array([track[f]['lat'][0] for f in fs])
    hi = np.array([track[f]['lat'][1] for f in fs])
    h = WIN // 2
    # drop frames whose arm direction disagrees with the track (mis-picked edge)
    H2 = 15   # long window: the arm direction does not flip within a second
    med = np.array([np.median(ang[max(0, i - H2):i + H2 + 1]) for i in range(len(fs))])
    good = np.abs(ang - med) < np.radians(30)
    for i, f in enumerate(fs):
        if not good[i]:
            track[f]['bad'] = True
    fs = [f for i, f in enumerate(fs) if good[i]]
    ang, d, lo, hi = ang[good], d[good], lo[good], hi[good]
    for i, f in enumerate(fs):
        sl = slice(max(0, i - h), i + h + 1)
        a = float(np.median(ang[sl]))
        track[f]['su'] = np.array([np.cos(a), np.sin(a)], np.float32)
        track[f]['sr'] = float(np.median([track[g]['r'] for g in fs[sl]]))
        # smoothed depth, clamped into this frame's observed wrist edge so the line always meets it
        track[f]['sd'] = float(np.clip(np.median(d[sl]), track[f]['dmin'], track[f]['dmax']))
        track[f]['slat'] = (float(np.median(lo[sl])), float(np.median(hi[sl])))


def apply(comp, info, L):
    H, W = comp.shape
    p, r, u = info['p'], info['sr'], info['su']
    t = np.array([-u[1], u[0]], np.float32)
    yy, xx = np.mgrid[:H, :W].astype(np.float32)
    rel_x, rel_y = xx - p[0], yy - p[1]
    a = ((rel_x * u[0] + rel_y * u[1]) - info['sd']) / r     # >0 beyond the cut (palm radii)
    b = (rel_x * t[0] + rel_y * t[1]) / r
    lo, hi = info['slat'][0] / r, info['slat'][1] / r
    depth = (info['sd'] - info['dmin']) / r + 0.15            # notch depth to fill this frame
    pad = 0.9
    band = (b > lo - pad) & (b < hi + pad)
    cut = comp & band & (a > 0) & (a < 2.5)
    out = comp & ~cut
    # fill notches just before the line with the convex hull of the mask near the line
    # (arm edges are nearly straight at the wrist, so the hull follows them)
    near = out & band & (a <= 0) & (a > -max(0.5, depth))
    if near.sum() > 20:
        ys, xs = np.nonzero(near)
        hull = cv2.convexHull(np.stack([xs, ys], 1).astype(np.int32))
        hm = np.zeros((H, W), np.uint8)
        cv2.fillConvexPoly(hm, hull, 1)
        out |= (hm > 0) & band & (a <= 0)
    # keep only the component containing the palm centre (drop slivers left past the line)
    n, lab_ = cv2.connectedComponents(out.astype(np.uint8), 8)
    keep = lab_[int(p[1]), int(p[0])]
    if keep:
        # keep other pieces only if they are not beyond the line (e.g. a finger split by occlusion)
        for i in range(1, n):
            if i == keep:
                continue
            reg = lab_ == i
            if (a[reg] > -0.1).mean() > 0.5 and (band[reg]).mean() > 0.5:
                out &= ~reg
    return out


def zone(info, shape):
    H, W = shape
    p, r, u = info['p'], info['sr'], info['su']
    t = np.array([-u[1], u[0]], np.float32)
    yy, xx = np.mgrid[:H, :W].astype(np.float32)
    a = (((xx - p[0]) * u[0] + (yy - p[1]) * u[1]) - info['sd']) / r
    b = ((xx - p[0]) * t[0] + (yy - p[1]) * t[1]) / r
    lo, hi = info['slat'][0] / r, info['slat'][1] / r
    return (b > lo - 1.0) & (b < hi + 1.0) & (a > -0.1) & (a < 3)


CONTEXT = 15       # 구간 앞뒤로 시간 맞춤에 함께 쓰는 프레임 수


def process(frames, load_mask, load_image, keep=None, report=None):
    """frames: 프레임 번호들, load_mask(f)->bool HxW, load_image(f)->BGR. keep: 결과를 돌려줄 프레임(기본 전체).
    반환: ({f: 바뀐 새 마스크}, 통계). 바뀌지 않은 프레임은 넣지 않습니다(메모리를 아끼려고 프레임을 두 번 읽음)."""
    keep = set(frames) if keep is None else set(keep)
    report = report or (lambda frac: None)
    per = {}
    total = max(1, len(frames))
    for i, f in enumerate(frames):
        if i % 10 == 0:
            report(0.6 * i / total)      # 1단계(손목 찾기)가 대부분의 시간
        m = load_mask(f)
        if m is None or not m.any():
            continue
        L = lab(load_image(f))
        cl, _ = components(m)
        infos = []
        for ci, comp in enumerate(cl):
            info = analyse(comp, L)
            if info:
                info['ci'] = ci
                del info['run']
                infos.append(info)
        per[f] = infos
    tracks = link(per)
    for tr in tracks:
        smooth(tr)
    out, changed, skipped = {}, 0, 0
    for i, f in enumerate(frames):
        if i % 10 == 0:
            report(0.6 + 0.4 * i / total)
        if f not in keep or not any('su' in i and not i.get('bad') for i in per.get(f, [])):
            continue
        m = load_mask(f)
        L = lab(load_image(f))
        cl, small = components(m)
        new = np.zeros_like(m)
        done, zones = set(), []
        for info in per[f]:
            if 'su' in info and not info.get('bad'):
                comp = cl[info['ci']]
                res = apply(comp, info, L)
                px = int((res != comp).sum())
                if px > MAX_CHANGE * comp.sum():   # 지나친 변경 -> SAM3 마스크 그대로
                    skipped += 1
                    continue
                if px < MIN_SHIFT * (info['slat'][1] - info['slat'][0]):   # 이미 곧음(다시 돌려도 1px 떨림만 생기지 않게)
                    continue
                new |= res
                zones.append(zone(info, m.shape))
                done.add(info['ci'])
        for ci, comp in enumerate(cl):
            if ci not in done:
                new |= comp
        for piece in small:   # 자른 직선 너머의 작은 조각은 지우고, 나머지는 그대로
            if not any((z[piece]).mean() > 0.5 for z in zones):
                new |= piece
        px = int((new != m).sum())
        if px:
            out[f] = new
            changed += px
    return out, dict(tracks=len(tracks), analysed=sum(len(v) for v in per.values()),
                     changed_frames=len(out), changed_px=changed, skipped=skipped)


def run_job(job, out_dir):
    cam, a, b = int(job['cam']), int(job['from']), int(job['to'])
    mdir, cdir = job['mask_dir'], job['color_dir']
    have = sorted(int(n[:-4]) for n in os.listdir(mdir) if n.endswith('.png') and n[:-4].isdigit()) \
        if os.path.isdir(mdir) else []
    frames = [f for f in have if a - CONTEXT <= f <= b + CONTEXT]

    def load_mask(f):
        m = cv2.imread(os.path.join(mdir, f'{f}.png'), cv2.IMREAD_GRAYSCALE)
        return None if m is None else m > 127

    def load_image(f):
        img = cv2.imread(os.path.join(cdir, f'{f}.png'), cv2.IMREAD_COLOR)
        if img is None:
            raise FileNotFoundError(os.path.join(cdir, f'{f}.png'))
        return img
    def report(frac):
        print(json.dumps({'p': {'cam': cam, 'frac': round(frac, 3)}}), flush=True)
    new, st = process(frames, load_mask, load_image, keep=[f for f in frames if a <= f <= b], report=report)
    for f, m in new.items():
        cv2.imwrite(os.path.join(out_dir, f'{cam}_{f}.png'), m.astype(np.uint8) * 255)
    st.update(cam=cam, frames=len([f for f in frames if a <= f <= b]))
    return st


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
