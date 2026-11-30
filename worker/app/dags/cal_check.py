#!/usr/bin/env python3
"""RAW 카메라 보정값(extrinsics.json) 자동 점검. RAW 전처리 단계에서 kaist_runtime.py가 부릅니다(경고만, 실행은 막지 않음).

- 기준 보정(cal_check/reference.json)과 카메라 쌍별 거리·회전 비교 → 보드 크기 오류(거리가 일정 비율), 카메라 이동
- 깊이 겹침 + 배율 탐색: 카메라 4대의 표면이 가장 잘 맞는 거리 배율. 기준 보정 없이도 거리 오류를 찾습니다.
- 이상이면 보정 제안(회전 그대로, 이동 T만 배율 적용)과, 카메라 영상 겹침 그림(현재 / 제안)을 만듭니다.

결과: <out>/cal_check.json (정상이면 이것만), 이상이면 <out>/cal_current.jpg · cal_suggested.jpg ·
cal_suggested_extrinsics.json 을 더 만들고 NAS cal_check/reports/<보정 회차>/<RAW>/ 에 복사합니다.
캘값은 절대 바꾸지 않습니다.

  python cal_check.py <RAW 폴더> <출력 폴더> [--nas /mnt/kaist-data/control/cal_check] [--raw-name ep_...]
  python cal_check.py <정상 RAW 폴더> --make-reference --nas <...>     # 기준 보정·정상 예시 그림 등록
"""
import argparse, csv, glob, hashlib, itertools, json, os, re, shutil, time
import numpy as np

# 판정 기준: 2026-11-25~30 촬영 회차(정상 4, 오류 4)로 정함
SCALE_NORMAL = 1.03       # 정상 보정에서도 배율 탐색은 1.02~1.04가 가장 잘 맞음(깊이 카메라 특성)
SCALE_TOL = 0.04          # 배율 탐색이 정상에서 이만큼 넘게 벗어나면 이상
REF_SCALE_TOL = 0.02      # 기준 대비 카메라 간 거리 비율 허용
MOVED_DEG, MOVED_DIR_DEG, MOVED_MM = 1.0, 2.0, 15.0   # 기준 대비 이보다 다르면 그 쌍은 '움직인 카메라'
SHARE_MIN, MEDIAN_MAX = 80.0, 4.0    # 깊이 겹침: 1cm 안 비율(%) / 중앙값(mm)
SCALES = np.round(np.arange(0.82, 1.2801, 0.02), 4)
RADIUS = 0.30


def load_extrinsics(path):
    """{cam_n: w2c 4x4}. transforms에 없는 카메라(기준)는 항등."""
    d = json.load(open(path))
    cams = sorted(set(d.get('cameras') or []) | set(d['transforms']), key=lambda c: int(c.split('_')[1]))
    out = {}
    for c in cams:
        M = np.eye(4); t = d['transforms'].get(c)
        if t:
            M[:3, :3] = np.array(t['R'], float).reshape(3, 3); M[:3, 3] = np.ravel(t['T'])
        out[c] = M
    return out


def scaled(w2c, f):
    out = {c: M.copy() for c, M in w2c.items()}
    for M in out.values():
        M[:3, 3] *= f
    return out


def angle(R):
    return float(np.degrees(np.arccos(np.clip((np.trace(R) - 1) / 2, -1, 1))))


def compare_reference(w2c, ref):
    """쌍별 상대 자세를 기준과 비교 → 움직이지 않은 쌍들의 거리비 중앙값"""
    pairs = []
    for a, b in itertools.combinations([c for c in w2c if c in ref], 2):
        X, Y = w2c[b] @ np.linalg.inv(w2c[a]), ref[b] @ np.linalg.inv(ref[a])
        dx, dy = np.linalg.norm(X[:3, 3]), np.linalg.norm(Y[:3, 3])
        rot = angle(X[:3, :3] @ Y[:3, :3].T)
        dire = float(np.degrees(np.arccos(np.clip(X[:3, 3] @ Y[:3, 3] / max(dx * dy, 1e-9), -1, 1))))
        pairs.append({'pair': [a, b], 'ratio': float(dx / dy), 'rot_deg': rot, 'dir_deg': dire, 'dist_mm': float(dx * 1000),
                      'ref_mm': float(dy * 1000), 'moved': rot > MOVED_DEG or dire > MOVED_DIR_DEG})
    fixed = [p for p in pairs if not p['moved']]
    cams = sorted({c for p in pairs for c in p['pair']})
    res = {'pairs': pairs, 'scale': None, 'uniform': None, 'moved_cameras': []}
    if len(fixed) >= 2:
        r = [p['ratio'] for p in fixed]
        res.update(scale=float(np.median(r)), uniform=bool(max(r) - min(r) < 0.03))
        res['moved_cameras'] = [c for c in cams if all(p['moved'] for p in pairs if c in p['pair'])]
    return res


def intrinsics(raw, cam):
    k = json.load(open(f'{raw}/{cam}_intrinsics.json'))['color_intrinsics']
    return np.array([[k['fx'], 0, k['ppx']], [0, k['fy'], k['ppy']], [0, 0, 1.0]])


def pick_frames(raw, cams, want):
    """첫 카메라의 want번째 프레임과 같은 시각(카메라 시계, 없으면 PC 시각)의 다른 카메라 프레임 번호"""
    files = {c: {int(re.search(r'(\d+)\.npy$', p).group(1)): p for p in glob.glob(f'{raw}/{c}_depth/*.npy')} for c in cams}
    ts = {}
    for c in cams:
        rows = list(csv.DictReader(open(f'{raw}/{c}_timestamps.csv')))
        key = 'hw_timestamp_ms' if all(r.get('hw_timestamp_ms') for r in rows) else 'host_time_s'
        ts[c] = (key, {int(r['frame_idx']): float(r[key]) * (0.001 if key == 'hw_timestamp_ms' else 1) for r in rows if int(r['frame_idx']) in files[c]})
    if len({k for k, _ in ts.values()}) > 1 or not all(t for _, t in ts.values()):
        raise ValueError('카메라 시각 기록이 서로 다르거나 비어 있습니다')
    idx0 = sorted(ts[cams[0]][1]); out = []
    for w in want:
        f0 = idx0[min(int(w * (len(idx0) - 1)), len(idx0) - 1)]; t0 = ts[cams[0]][1][f0]
        out.append({c: min(ts[c][1], key=lambda i: abs(ts[c][1][i] - t0)) for c in cams})
    return files, out


def lift(depth, K, step):
    v, u = np.mgrid[0:depth.shape[0]:step, 0:depth.shape[1]:step]
    z = depth[v, u].astype(float) / 1000; m = (z > .15) & (z < 1.3)
    u, v, z = u[m], v[m], z[m]
    return np.stack([(u - K[0, 2]) / K[0, 0] * z, (v - K[1, 2]) / K[1, 1] * z, z], 1)


def overlap(points, w2c, cams):
    """쌍마다 (중앙값 mm, 1cm 안 비율 %) → 평균. 카메라들이 함께 보는 중심 반경 30cm만."""
    from scipy.spatial import cKDTree
    c2w = [np.linalg.inv(w2c[c]) for c in cams]
    A, b = np.zeros((3, 3)), np.zeros(3)
    for c in c2w:
        d = c[:3, 2]; P = np.eye(3) - np.outer(d, d); A += P; b += P @ c[:3, 3]
    ctr = np.linalg.solve(A, b)
    W = [p @ c[:3, :3].T + c[:3, 3] for p, c in zip(points, c2w)]
    W = [w[np.linalg.norm(w - ctr, axis=1) < RADIUS] for w in W]
    T = [cKDTree(w) if len(w) > 200 else None for w in W]
    res = []
    for i, j in itertools.combinations(range(len(W)), 2):
        if T[i] is None or T[j] is None:
            continue
        d = np.r_[T[j].query(W[i], distance_upper_bound=.05)[0], T[i].query(W[j], distance_upper_bound=.05)[0]]
        d = d[np.isfinite(d)]
        if len(d) > 200:
            res.append((np.median(d) * 1000, (d < .01).mean() * 100))
    if not res:
        return None
    return float(np.mean([r[0] for r in res])), float(np.mean([r[1] for r in res]))


def best_scale(points, w2c, cams):
    """표면이 가장 잘 맞는 거리 배율. 중앙값(mm) 최소점과 1cm 비율 최대점의 평균(둘 다 포물선 보간)"""
    v = [overlap(points, scaled(w2c, s), cams) for s in SCALES]
    if any(x is None for x in v):
        return None
    def peak(y):
        k = int(np.argmax(y))
        if 0 < k < len(y) - 1:
            a, b, c = y[k - 1], y[k], y[k + 1]; den = a - 2 * b + c
            if den < 0:
                return float(SCALES[k] + (a - c) / den / 2 * (SCALES[1] - SCALES[0]))
        return float(SCALES[k])
    return (peak([-x[0] for x in v]) + peak([x[1] for x in v])) / 2


def read_color(raw, cam, frame):
    import cv2
    cap = cv2.VideoCapture(f'{raw}/{cam}.mp4'); cap.set(cv2.CAP_PROP_POS_FRAMES, frame); ok, im = cap.read(); cap.release()
    if not ok:
        raise ValueError(f'{cam} 영상 {frame} 프레임을 읽지 못했습니다')
    return im


def overlay(depth, color, K, w2c, j, i):
    """카메라 j 영상을 깊이와 보정값으로 카메라 i 시점에 옮겨 겹친 그림: 빨강=옮긴 영상, 하늘색=실제 영상, 회색=일치"""
    import cv2
    H, W = depth[j].shape
    v, u = np.mgrid[0:H, 0:W]; z = depth[j] / 1000.; m = (z > .15) & (z < 1.3); u, v, z = u[m], v[m], z[m]
    p = np.stack([(u - K[j][0, 2]) / K[j][0, 0] * z, (v - K[j][1, 2]) / K[j][1, 1] * z, z], 1)
    M = w2c[i] @ np.linalg.inv(w2c[j]); q = p @ M[:3, :3].T + M[:3, 3]
    ok = q[:, 2] > .1; q, cu, cv_ = q[ok], u[ok], v[ok]
    x = np.round(K[i][0, 0] * q[:, 0] / q[:, 2] + K[i][0, 2]).astype(int); y = np.round(K[i][1, 1] * q[:, 1] / q[:, 2] + K[i][1, 2]).astype(int)
    ok = (x >= 0) & (x < W) & (y >= 0) & (y < H); x, y, cu, cv_, zz = x[ok], y[ok], cu[ok], cv_[ok], q[ok, 2]
    o = np.argsort(-zz); im = np.zeros((H, W, 3), np.uint8); im[y[o], x[o]] = color[j][cv_[o], cu[o]]
    hole = im.sum(2) == 0; im[hole] = cv2.morphologyEx(im, cv2.MORPH_CLOSE, np.ones((3, 3)))[hole]
    g1, g2 = cv2.cvtColor(color[i], cv2.COLOR_BGR2GRAY), cv2.cvtColor(im, cv2.COLOR_BGR2GRAY)
    out = np.dstack([g1, g1, g2]); none = im.sum(2) == 0; out[none] = color[i][none] // 3
    return out


def picture(path, raw, cams, files, frame, w2c):
    import cv2
    depth = {c: np.load(files[c][frame[c]]) for c in cams}; color = {c: read_color(raw, c, frame[c]) for c in cams}
    K = {c: intrinsics(raw, c) for c in cams}
    half = len(cams) // 2
    tiles = []
    for a, b in [(k, k + half) for k in range(half)]:   # 마주 보는 카메라 쌍: 1→3, 2→4
        im = overlay(depth, color, K, w2c, cams[a], cams[b])
        cv2.putText(im, f'{cams[a]} -> {cams[b]}', (8, 22), 0, .6, (255, 255, 255), 2, cv2.LINE_AA); tiles.append(im)
    if not cv2.imwrite(str(path), np.hstack(tiles), [cv2.IMWRITE_JPEG_QUALITY, 85]):
        raise OSError(f'그림 저장 실패: {path}')


def suggested_json(raw, f):
    d = json.load(open(f'{raw}/extrinsics.json'))
    for t in d['transforms'].values():
        t['T'] = (np.array(t['T'], float) * f).tolist()
    return d


def problems(ref, scan, ov):
    """→ (판정 문구 목록, 거리 배율 제안 또는 None)"""
    out, f = [], None
    s = ref['scale'] if ref else None
    scan_bad = scan is not None and abs(scan - SCALE_NORMAL) > SCALE_TOL
    ref_bad = s is not None and ref['uniform'] and abs(s - 1) > REF_SCALE_TOL
    if ref_bad and (scan is None or abs(scan - SCALE_NORMAL) > 0.6 * abs(1 / s - 1) and (scan > SCALE_NORMAL) == (s < 1)):
        f = 1 / s
        out.append({'kind': 'scale', 'basis': 'reference', 'text': f'카메라 간 거리가 기준 보정의 {s:.3f}배입니다. 보정 보드(ChArUco) 크기 설정 오류로 보입니다.'})
    elif scan_bad and not (s is not None and ref['uniform'] and abs(s - 1) <= REF_SCALE_TOL):
        f = scan / SCALE_NORMAL
        out.append({'kind': 'scale', 'basis': 'depth', 'text': f'카메라 간 거리가 실제보다 {1/f:.2f}배로 보입니다(깊이 맞춤으로 추정, 오차 ±3%). 보정 보드 크기 설정을 확인하세요.'})
    elif ov and (ov[1] < SHARE_MIN or ov[0] > MEDIAN_MAX):
        out.append({'kind': 'misaligned', 'basis': 'depth', 'text': f'카메라 표면이 서로 맞지 않습니다(중앙 {ov[0]:.1f}mm, 1cm 안 {ov[1]:.0f}%). 거리 배율로는 고칠 수 없으니 카메라가 움직였는지 확인하고 다시 보정하세요.'})
    return out, f


def check(raw, reference=None):
    ext = f'{raw}/extrinsics.json'
    w2c = load_extrinsics(ext); cams = [c for c in w2c if os.path.exists(f'{raw}/{c}_intrinsics.json')]
    if len(cams) < 2:
        raise ValueError('카메라가 2대 미만입니다')
    files, frames = pick_frames(raw, cams, [0.05, 0.1, 0.15])
    K = [intrinsics(raw, c) for c in cams]
    pts = [[lift(np.load(files[c][f[c]]), k, 3) for c, k in zip(cams, K)] for f in frames]
    ovs = [o for o in (overlap(p, w2c, cams) for p in pts) if o]
    ov = tuple(np.median(ovs, axis=0)) if ovs else None
    sp = [lift(np.load(files[c][frames[1][c]]), k, 5) for c, k in zip(cams, K)]
    scan = best_scale(sp, w2c, cams)
    ref = compare_reference(w2c, reference) if reference else None
    prob, f = problems(ref, scan, ov)
    res = {'schema': 1, 'status': 'problem' if prob else 'ok', 'extrinsics_sha256': hashlib.sha256(open(ext, 'rb').read()).hexdigest(),
           'cameras': cams, 'overlap_mm': ov and round(ov[0], 2), 'overlap_share': ov and round(ov[1], 1),
           'scan_scale': scan and round(scan, 3), 'scan_normal': SCALE_NORMAL, 'reference': ref, 'problems': prob, 'frame': frames[1]}
    if ref and ref['moved_cameras']:
        res['note'] = '기준 보정 때와 위치가 다른 카메라: ' + ', '.join(ref['moved_cameras']) + ' (다시 보정했다면 정상)'
    if f:
        after = overlap(pts[1], scaled(w2c, f), cams)
        res['suggestion'] = {'factor': round(f, 5), 'method': '회전은 그대로, 이동(T)만 배율 적용', 'basis': prob[0]['basis'],
                             'overlap_mm': after and round(after[0], 2), 'overlap_share': after and round(after[1], 1),
                             'T_mm': {c: {'current': [round(x * 1000, 1) for x in w2c[c][:3, 3]], 'suggested': [round(x * f * 1000, 1) for x in w2c[c][:3, 3]]} for c in cams}}
    return res, (cams, files, frames[1], w2c, f)


def write_json(path, d):
    tmp = f'{path}.{os.getpid()}.tmp'
    with open(tmp, 'w') as h:
        json.dump(d, h, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def main():
    p = argparse.ArgumentParser()
    p.add_argument('raw'); p.add_argument('out', nargs='?')
    p.add_argument('--nas'); p.add_argument('--raw-name'); p.add_argument('--pc', default='')
    p.add_argument('--extrinsics', help='시험용: RAW의 extrinsics.json 대신 쓸 파일'); p.add_argument('--make-reference', action='store_true')
    a = p.parse_args(); t0 = time.time(); raw = a.raw.rstrip('/')
    if a.extrinsics:   # 시험용: RAW는 그대로 두고 링크 폴더에서 보정 파일만 바꿔 점검
        link = os.path.join(a.out, '_raw'); shutil.rmtree(link, ignore_errors=True); os.makedirs(link)
        for n in os.listdir(raw):
            if n != 'extrinsics.json':
                os.symlink(os.path.join(os.path.abspath(raw), n), os.path.join(link, n))
        shutil.copy(a.extrinsics, link + '/extrinsics.json'); name = a.raw_name or os.path.basename(raw); raw = link
    else:
        name = a.raw_name or os.path.basename(raw)
    ref_file = os.path.join(a.nas, 'reference.json') if a.nas else ''
    if a.make_reference:
        res, (cams, files, frame, w2c, _) = check(raw)
        if res['status'] != 'ok':
            raise SystemExit('정상이 아닌 보정은 기준으로 등록하지 않습니다: ' + json.dumps(res['problems'], ensure_ascii=False))
        os.makedirs(a.nas, exist_ok=True)
        picture(a.nas + '/reference.jpg', raw, cams, files, frame, w2c)
        write_json(ref_file, {'raw': name, 'made': time.time(), 'extrinsics_sha256': res['extrinsics_sha256'], 'extrinsics': json.load(open(raw + '/extrinsics.json')),
                              'overlap_mm': res['overlap_mm'], 'overlap_share': res['overlap_share'], 'scan_scale': res['scan_scale']})
        print('기준 보정 등록:', name); return
    reference = None
    if ref_file and os.path.exists(ref_file):
        tmp = os.path.join(a.out, '_ref.json'); os.makedirs(a.out, exist_ok=True)
        write_json(tmp, json.load(open(ref_file))['extrinsics']); reference = load_extrinsics(tmp); os.remove(tmp)
    res, (cams, files, frame, w2c, f) = check(raw, reference)
    os.makedirs(a.out, exist_ok=True)
    res.update(raw=name, pc=a.pc, at=time.time()); names = ['cal_check.json']
    for n in ('cal_current.jpg', 'cal_suggested.jpg', 'cal_suggested_extrinsics.json'):
        if os.path.exists(f'{a.out}/{n}'):
            os.remove(f'{a.out}/{n}')
    if res['status'] == 'problem':
        picture(f'{a.out}/cal_current.jpg', raw, cams, files, frame, w2c); names.append('cal_current.jpg')
        if f:
            picture(f'{a.out}/cal_suggested.jpg', raw, cams, files, frame, scaled(w2c, f))
            write_json(f'{a.out}/cal_suggested_extrinsics.json', suggested_json(raw, f)); names += ['cal_suggested.jpg', 'cal_suggested_extrinsics.json']
    res['seconds'] = round(time.time() - t0, 2)
    write_json(f'{a.out}/cal_check.json', res)
    if a.extrinsics:
        shutil.rmtree(raw, ignore_errors=True)
    if res['status'] == 'problem' and a.nas:
        dst = os.path.join(a.nas, 'reports', res['extrinsics_sha256'][:12], name); os.makedirs(dst, exist_ok=True)
        for n in names[1:] + names[:1]:   # cal_check.json을 마지막에: 화면은 이 파일이 있는 것만 보여 줍니다.
            shutil.copyfile(f'{a.out}/{n}', f'{dst}/.{n}.tmp'); os.replace(f'{dst}/.{n}.tmp', f'{dst}/{n}')
    print('보정값 점검:', '이상' if res['status'] == 'problem' else '정상', '| 겹침', res['overlap_mm'], 'mm', res['overlap_share'], '% | 배율', res['scan_scale'],
          '|', ' / '.join(x['text'] for x in res['problems']) or '-', '|', res['seconds'], 's', flush=True)


if __name__ == '__main__':
    main()
