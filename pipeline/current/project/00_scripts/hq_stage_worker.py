"""HandQuery 다시점 손 피팅 단계 워커 (hamba-env 파이썬으로 실행).

  check    GPU·패키지·모델 파일 확인 (추론 없음)
  net      18 · HandQuery 신경망: 카메라 4대 영상 → MANO 정점 778개의 2D 위치·불확실도·가시성
  fit      19 · MANO 피팅(시간 평활) → 운영 형식(hand_v1/hand_reg*.pkl)으로 변환 → 구조 검증(integrity.json)
  preview  4카메라 검수 영상·프레임 이미지·validation.json

hands/ 아래 결과 파일 이름·형식은 예전(v7)과 같습니다. HandQuery 중간 결과는 hands/handquery/ 에 둡니다.
  hand_v1/hand_reg.pkl         {프레임: {'right': (778,3) world 정점}}
  hand_v1/hand_reg_params.pkl  {프레임: {'right': {global_orient (1,1,3,3), hand_pose (1,15,3,3), betas (1,10), transl (3,), verts, gt_valid (4,21,1)}}}
                               기준 카메라 좌표계. world = calibrate[기준 카메라] @ (MANO(pose2rot=False) + transl)
  hand_v1/hand_reg_cidx.pkl    {1(오른손): 기준 카메라 번호}

왼손·양손(--sides '["right","left"]' 등, 18_fit_hands.py --hand-side left|both):
  - 승인된 손 마스크(두 손 합집합)를 손별 기준 마스크(--tracks)로 나눕니다. 기준은 승인본의 손별 라벨
    (review/approved/<ver>/hand_sides/<cam>/<side>/: SAM 손별 추적을 마스크 검수에서 오른손/왼손으로 고친 것),
    라벨이 없는 승인본이면 SAM 손별 추적(<04_masks/ep>/hand_track/<cam>/sides/<side>/)입니다.
    라벨이 있는 손 픽셀은 그 손(거리 0)으로, 라벨 없는 픽셀은 가장 가까운 손으로 보내고, 어느 손에서도 SPLIT_MAX_FRAC·max(W,H)보다 먼 픽셀은 버립니다.
    손마다 그 픽셀의 bbox로 HandQuery를 돌립니다. 중간 결과는 handquery/<side>_pred2d.npz, <side>_mano_fit.npz.
  - 왼손은 MANO_LEFT로 피팅하되 shapedirs x 부호 버그를 고친 모델을 씁니다(고치지 않으면 β≠0에서 오른손 거울과 1~3 cm 어긋남).
    저장은 운영 형식(v7·mano_integrity와 같음): 오른손 MANO에 거울 회전(M·R·M, M=diag(-1,1,1))을 넣고 x를 뒤집은 뒤 transl,
    hand_reg/params의 'left' 키, hand_reg_cidx {0: 기준 카메라}.
  오른손 한 손(--sides 없음)은 예전과 같은 계산·파일입니다.
"""
import argparse, json, pickle, subprocess, sys, time
from pathlib import Path
import numpy as np

HERE = Path(__file__).resolve().parent
ALGORITHM = 'handquery-multiview-mano-v1'
TEMPORAL_W = 1e6           # 시간 평활 가중치 (2026-12-07 평가에서 고른 값)
FIT_ITERS = (150, 300, 200)
LR = 0.01
REF_CAM = 0                # 파라미터 기준 카메라
MIN_MASK_PX = 50           # 손 마스크가 이보다 작으면 그 카메라·프레임은 쓰지 않음
SPLIT_MAX_FRAC = 0.04      # 양손 나누기: 손별 추적 마스크에서 이 비율·max(W,H)보다 먼 손 마스크 픽셀은 어느 손에도 넣지 않음
MIRROR = np.diag([-1.0, 1.0, 1.0]).astype(np.float32)


def sides_of(a): return json.loads(a.sides) if getattr(a, 'sides', None) else ['right']


def mano_dir(mono): return mono / 'data_process/Hamba/_DATA/data/mano'


def scene(prepared):
    meta = json.loads((prepared / 'metadata.json').read_text())
    with open(prepared / 'calibrate.pkl', 'rb') as f: c2w = np.asarray(pickle.load(f), np.float64)
    return meta, int(meta['frame_num']), c2w


def production_mano(mono):
    sys.path.insert(0, str(mono / 'data_process'))
    from models.mano_wrapper import MANO
    return MANO(model_path=str(mano_dir(mono)), gender='neutral', num_hand_joints=15, create_body_pose=False).cpu()


def check(a):
    import torch, cv2, smplx, pytorch3d  # noqa: F401
    if not torch.cuda.is_available(): raise ValueError('CUDA GPU unavailable')
    for p in (a.ckpt, mano_dir(a.mono) / 'MANO_RIGHT.pkl', mano_dir(a.mono) / 'MANO_LEFT.pkl', a.mono / 'data/mano_faces.pkl'):
        if not Path(p).is_file(): raise ValueError('Model missing: ' + str(p))
    from handquery import HandQueryPipeline, fit_sequence  # noqa: F401
    print('GPU: ' + torch.cuda.get_device_name(0) + '; HandQuery/MANO core files available')


def net(a):
    import cv2, torch
    from handquery import HandQueryPipeline
    meta, T, c2w = scene(a.prepared)
    K = np.asarray(meta['intrinsics'], np.float32)
    w2c = np.linalg.inv(c2w); R = w2c[:, :3, :3].astype(np.float32); t = w2c[:, :3, 3].astype(np.float32)
    C = len(K); ids = json.loads(a.hand_ids); sides = sides_of(a)
    if sides == ['right']:
        boxes = np.full((C, T, 4), np.nan, np.float32)
        for c in range(C):
            for f in range(T):
                m = hand_union(a, ids, c, f)
                if m is None or int((m > 127).sum()) < MIN_MASK_PX: continue
                ys, xs = np.nonzero(m > 127); boxes[c, f] = [xs.min(), ys.min(), xs.max() + 1, ys.max() + 1]
        by_side, split = {'right': boxes}, None
    else:
        by_side, split = split_boxes(a, ids, sides, C, T, meta['WH'])
    for side, boxes in by_side.items():
        if not ((~np.isnan(boxes[..., 0])).sum(0) >= 2).any():
            raise ValueError('HandQuery: no frame with the hand mask in two or more cameras' + ('' if sides == ['right'] else f' ({side} hand)') + '. Check the hand masks; fitting stopped.')
    out = a.out / 'handquery'; out.mkdir(parents=True, exist_ok=True)
    paths = [[str(a.prepared / f'color/{c}/{f}.png') for f in range(T)] for c in range(C)]
    for c in range(C):
        for f in (0, T - 1):
            if not Path(paths[c][f]).is_file(): raise ValueError('Missing colour frame: ' + paths[c][f])
    if sides == ['right']:
        np.savez(out / 'scene_inputs.npz', K=K, R=R, t=t, boxes=by_side['right'])
    else:
        np.savez(out / 'scene_inputs.npz', K=K, R=R, t=t, **{f'boxes_{s}': b for s, b in by_side.items()})
    t0 = time.time()
    pipe = HandQueryPipeline.from_pretrained(str(a.ckpt), mano_root=str(mano_dir(a.mono).parent), device='cuda')
    stats = {}
    for side, boxes in by_side.items():
        res = pipe.reconstruct(paths, K=K, R=R, t=t, boxes=boxes, side=side, fit_mano=False)
        for k in ('lm', 'sigma', 'vis'):
            if not np.isfinite(res[k]).all(): raise ValueError('HandQuery: non-finite network output ' + k)
        np.savez(out / f'{side}_pred2d.npz', lm=res['lm'], sigma=res['sigma'], vis=res['vis'], valid=res['valid'], vert_ids=res['vert_ids'])
        cover = (~np.isnan(boxes[..., 0])); observed = np.asarray(res['valid']).astype(bool).sum(0) >= 2
        stats[side] = {'box_cov': cover.sum(1).tolist(), 'vis_frac': float((res['vis'] > 0.5).mean()), 'observed_frames': int(observed.sum())}
        name = '' if sides == ['right'] else ('오른손 ' if side == 'right' else '왼손 ')
        print(f'HandQuery 2D 추정 완료: {name}{T}프레임 · 카메라별 손 마스크 프레임 {stats[side]["box_cov"]} · 2대 이상에서 보인 프레임 {stats[side]["observed_frames"]}/{T} · {time.time() - t0:.1f}초', flush=True)
    if sides == ['right']:
        (out / 'net.json').write_text(json.dumps({'seconds': round(time.time() - t0, 1), **stats['right'], 'frames': T}))
    else:
        (out / 'net.json').write_text(json.dumps({'seconds': round(time.time() - t0, 1), 'frames': T, 'sides': stats, 'split': split}))
    del pipe; torch.cuda.empty_cache()


def hand_union(a, ids, c, f):
    """승인된 손 마스크(카메라 c, 프레임 f, 손 ID 전부의 최댓값). 없으면 None."""
    import cv2
    m = None
    for mid in ids[str(c)]:
        x = cv2.imread(str(a.case / 'mask' / str(c) / str(mid) / f'{f}.png'), 0)
        if x is not None: m = x if m is None else np.maximum(m, x)
    return m


def side_track_path(tracks, c, side, f):
    """손별 기준 마스크 경로. 승인본 손별 라벨(.../hand_sides/<cam>/<side>/<f>.png) 또는 SAM 손별 추적(.../hand_track/<cam>/sides/<side>/<f>.png).
    18_fit_hands.hand_side_dir와 같은 규칙입니다."""
    tracks = Path(tracks)
    return (tracks / str(c) / side if tracks.name == 'hand_sides' else tracks / str(c) / 'sides' / side) / f'{f}.png'


def split_boxes(a, ids, sides, C, T, wh):
    """양손: 승인된 손 마스크를 손별 기준 마스크(승인 라벨 또는 SAM 손별 추적)로 나눈 손별 bbox (C,T,4)와 통계."""
    import cv2
    limit = SPLIT_MAX_FRAC * max(wh)
    boxes = {s: np.full((C, T, 4), np.nan, np.float32) for s in sides}
    stats = {'max_px': round(limit, 1), 'assigned_px': {s: 0 for s in sides}, 'dropped_px': 0, 'frames_without_tracks': 0}
    for c in range(C):
        for f in range(T):
            u = hand_union(a, ids, c, f)
            if u is None or int((u > 127).sum()) < MIN_MASK_PX: continue
            u = u > 127
            dist = []
            for side in sides:
                x = cv2.imread(str(side_track_path(a.tracks, c, side, f)), 0)
                if x is not None and x.shape != u.shape:  # 손 단계 리사이즈 사본(848x480)과 원본 해상도 라벨
                    x = cv2.resize(x, (u.shape[1], u.shape[0]), interpolation=cv2.INTER_NEAREST)
                if x is None or int((x > 127).sum()) < MIN_MASK_PX:
                    dist.append(np.full(u.shape, np.inf, np.float32)); continue
                dist.append(cv2.distanceTransform((x <= 127).astype(np.uint8), cv2.DIST_L2, 5))
            dist = np.stack(dist)
            if np.isinf(dist).all():
                stats['frames_without_tracks'] += 1; stats['dropped_px'] += int(u.sum()); continue
            near = dist.argmin(0); keep = u & (dist.min(0) <= limit)
            stats['dropped_px'] += int((u & ~keep).sum())
            for k, side in enumerate(sides):
                m = keep & (near == k)
                stats['assigned_px'][side] += int(m.sum())
                if int(m.sum()) < MIN_MASK_PX: continue
                ys, xs = np.nonzero(m); boxes[side][c, f] = [xs.min(), ys.min(), xs.max() + 1, ys.max() + 1]
    total = sum(stats['assigned_px'].values()) + stats['dropped_px']
    print(f'양손 나누기: 손 마스크 픽셀 ' + ', '.join(f'{s} {v / max(total, 1):.1%}' for s, v in stats['assigned_px'].items())
          + f', 버림 {stats["dropped_px"] / max(total, 1):.1%} · 손별 추적이 없는 카메라·프레임 {stats["frames_without_tracks"]}', flush=True)
    return boxes, stats


def convert(z, p2, T, c2w, model, side='right'):
    """HandQuery 피팅(world 좌표, 축-각도) → 운영 hand_reg_params 형식(기준 카메라 좌표계, 회전행렬).
    왼손: 운영 형식은 오른손 MANO 결과의 x를 뒤집은 것이므로 회전을 거울(M·R·M)로 바꿔 오른손 모델에 넣습니다."""
    import torch
    from smplx.lbs import batch_rodrigues
    if z['verts'].shape != (T, 778, 3) or not np.isfinite(z['verts']).all(): raise ValueError(f'Invalid MANO vertices from HandQuery fit {z["verts"].shape}')
    cam = c2w[REF_CAM]; w2c = np.linalg.inv(cam)
    Rg_w = batch_rodrigues(torch.tensor(z['global_orient'], dtype=torch.float64)).numpy()
    Rg_c = np.einsum('ij,tjk->tik', cam[:3, :3].T, Rg_w).astype(np.float32)
    hp = batch_rodrigues(torch.tensor(z['hand_pose'].reshape(-1, 3), dtype=torch.float64)).numpy().reshape(T, 15, 3, 3).astype(np.float32)
    if side == 'left':
        Rg_c = MIRROR @ Rg_c @ MIRROR; hp = MIRROR @ hp @ MIRROR   # 부호만 바뀌므로 정확합니다
    betas = torch.tensor(z['betas'], dtype=torch.float32)
    with torch.no_grad():
        local = model(global_orient=torch.tensor(Rg_c)[:, None], hand_pose=torch.tensor(hp), betas=betas.expand(T, -1), pose2rot=False).vertices.numpy()
    if side == 'left': local[..., 0] *= -1   # mano_integrity와 같은 운영 규칙
    Vw = z['verts'].astype(np.float64)
    target = np.einsum('ij,tvj->tvi', w2c[:3, :3], Vw) + w2c[:3, 3]
    tc = (target - local).mean(1).astype(np.float32)
    # 운영 검증(mano_integrity)과 같은 계산으로 world 정점을 다시 만들어, 저장한 파라미터와 정점이 정확히 맞게 합니다.
    world = (np.einsum('ij,tvj->tvi', cam[:3, :3], (local + tc[:, None]).astype(np.float64)) + cam[:3, 3]).astype(np.float32)
    deviation = float(np.abs(world - Vw).max())
    if deviation > 1e-5: raise ValueError(f'Invalid MANO conversion: HandQuery mesh differs from production-format mesh by {deviation} m')
    # gt_valid (4,21,1): v7은 카메라별 MediaPipe 관절 신뢰도였고, 여기서는 카메라별 관절 가시성(정점 가시성의 관절 가중합, 무효 카메라는 0)입니다.
    Wj = np.concatenate([model.J_regressor.numpy(), np.eye(778, dtype=np.float32)[model.extra_joints_idxs.numpy()]], 0)[model.joint_map.numpy()]
    vis = np.clip(np.einsum('jv,ctv->ctj', Wj, p2['vis'].astype(np.float32)), 0, 1) * p2['valid'].astype(np.float32)[..., None]
    reg, params = {}, {}
    for f in range(T):
        reg[f] = {side: world[f]}
        params[f] = {side: {
            'global_orient': torch.tensor(Rg_c[f][None, None], device='cuda'),
            'hand_pose': torch.tensor(hp[f][None], device='cuda'),
            'betas': betas.clone().to('cuda'),
            'transl': torch.tensor(tc[f], device='cuda').requires_grad_(True),  # v7 파일과 같은 텐서 속성
            'verts': world[f].copy(),
            'gt_valid': torch.tensor(vis[:, f, :, None].astype(np.float32), device='cuda')}}
    return reg, params, {1 if side == 'right' else 0: REF_CAM}, deviation


def fix_left_shapedirs():
    """HandQuery 피팅 레이어의 왼손 MANO shapedirs x 부호를 고칩니다(handquery.mano.Mano(fix_left_shapedirs=True)와 같은 판정).
    MANO_LEFT.pkl의 shapedirs x 성분은 오른손과 부호가 같게 들어 있어, 고치지 않으면 β≠0에서 왼손이 오른손의 거울이 되지 않고
    운영 형식(오른손 MANO + x 반전)으로 정확히 옮길 수 없습니다. 오른손 피팅에는 영향이 없습니다."""
    import torch
    import handquery.fit as hf
    base = hf.ManoPCALayer
    if getattr(base, 'kaist_left_fix', False): return

    class Layer(base):
        kaist_left_fix = True

        def __init__(self, mano_root, side, device='cuda'):
            super().__init__(mano_root, side, device)
            if side.lower() == 'left':
                right = base(mano_root, 'right', device).layer.shapedirs
                sd = self.layer.shapedirs
                with torch.no_grad():
                    if float((sd[:, 0, :] - right[:, 0, :]).abs().sum()) < 1.0: sd[:, 0, :] *= -1
    hf.ManoPCALayer = Layer


def fit(a):
    import hashlib
    from handquery.fit import fit_sequence
    from mano_integrity import validate_fit_integrity
    meta, T, c2w = scene(a.prepared); sides = sides_of(a)
    hq = a.out / 'handquery'; hv = a.out / 'hand_v1'; hv.mkdir(parents=True, exist_ok=True)
    s = np.load(hq / 'scene_inputs.npz')
    C = len(s['K']); E = np.tile(np.eye(4, dtype=np.float32), (C, 1, 1)); E[:, :3, :3] = s['R']; E[:, :3, 3] = s['t']
    if 'left' in sides: fix_left_shapedirs()
    reg, params, cidx, rows, betas = {f: {} for f in range(T)}, {f: {} for f in range(T)}, {}, {}, {}
    model = None
    for side in sides:
        p = np.load(hq / f'{side}_pred2d.npz')
        if p['lm'].shape[1] != T or p['lm'].shape[2] != 778: raise ValueError(f'HandQuery: unexpected network output shape {p["lm"].shape}')
        t0 = time.time()
        r = fit_sequence(lm=p['lm'], sig=p['sigma'], vis=p['vis'], valid=p['valid'].astype(np.float32), Ks=list(s['K']), Es=list(E), side=side,
                         mano_root=str(mano_dir(a.mono).parent), lm_idx=p['vert_ids'], iters=FIT_ITERS, lr=LR, temporal_w=TEMPORAL_W, device='cuda')
        for k in ('verts', 'betas', 'global_orient', 'hand_pose', 'transl'):
            if not np.isfinite(r[k]).all(): raise ValueError('Invalid MANO fit: non-finite ' + k)
        np.savez(hq / f'{side}_mano_fit.npz', **{k: r[k] for k in ('verts', 'joints21', 'faces', 'betas', 'global_orient', 'pca', 'hand_pose', 'transl')})
        seconds = round(time.time() - t0, 1)
        model = model or production_mano(a.mono)
        part, part_params, part_cidx, deviation = convert(np.load(hq / f'{side}_mano_fit.npz'), p, T, c2w, model, side)
        for f in range(T): reg[f].update(part[f]); params[f].update(part_params[f])
        cidx.update(part_cidx); betas[side] = [float(b) for b in np.asarray(r['betas']).reshape(-1)[:10]]
        rows[side] = {'temporal_w': TEMPORAL_W, 'seconds': seconds, 'reproj_px': float(r['reproj_px']), 'tri_ok_frac': float(r['tri_ok_frac']),
                      'hq_to_production_max_vertex_deviation_m': deviation}
    for name, obj in (('hand_reg.pkl', reg), ('hand_reg_params.pkl', params), ('hand_reg_cidx.pkl', cidx)):
        with open(hv / name, 'wb') as f: pickle.dump(obj, f)
    sha = lambda q: hashlib.sha256(Path(q).read_bytes()).hexdigest()
    (hv / 'shape_profile_used.json').write_text(json.dumps({
        'algorithm': ALGORITHM, 'profile_id': None, 'profile_path': None, 'profile_sha256': None,
        'betas': betas, 'profile': None,
        'mano_model': {n: sha(mano_dir(a.mono) / n) for n in ('MANO_LEFT.pkl', 'MANO_RIGHT.pkl')},
        'source': 'HandQuery sequence fit (no operator shape profile)'}, indent=2))
    report = validate_fit_integrity(a.prepared, hv, a.mono, T, sides)
    (hv / 'integrity.json').write_text(json.dumps(report, indent=2))
    (hq / 'fit.json').write_text(json.dumps(rows['right'] if sides == ['right'] else {'sides': rows}))
    for side, row in rows.items():
        name = '' if sides == ['right'] else ('오른손 ' if side == 'right' else '왼손 ')
        print(f'MANO 피팅 완료: {name}재투영 오차 {row["reproj_px"]:.2f}px · 변환 오차 {row["hq_to_production_max_vertex_deviation_m"]:.1e} m · 파라미터→정점 재현 오차 {report["params_forward_max_error_m"]:.1e} m · {row["seconds"]}초', flush=True)


def validate_fit(a):
    """저장된 결과 다시 검사 (재개로 19를 건너뛴 경우)."""
    from mano_integrity import validate_fit_integrity, read
    _, T, _ = scene(a.prepared); hv = a.out / 'hand_v1'
    report = validate_fit_integrity(a.prepared, hv, a.mono, T, sides_of(a))
    reg = read(hv / 'hand_reg.pkl')
    if set(reg) != set(range(T)): raise ValueError('Incomplete MANO frame sequence')
    return reg, report, T


def preview(a):
    import cv2, torch
    from pytorch3d.structures import Meshes, join_meshes_as_scene
    from pytorch3d.renderer import PerspectiveCameras, RasterizationSettings, MeshRenderer, MeshRasterizer, SoftPhongShader, PointLights
    from pytorch3d.renderer.mesh import TexturesVertex
    reg, report, T = validate_fit(a)
    meta, _, c2w = scene(a.prepared); W, H = meta['WH']; Ks = meta['intrinsics']; C = len(Ks)
    if C != 4: raise ValueError('Four cameras are required for the review video')
    folder = a.out / 'review'; folder.mkdir(exist_ok=True); frames = folder / 'frames'; frames.mkdir(exist_ok=True)
    sides = sides_of(a)
    with open(a.mono / 'data/mano_faces.pkl', 'rb') as f: face_sets = pickle.load(f)
    # v7 렌더와 같음: x,y를 뒤집으므로 오른손에 'left' 면, 왼손에 'right' 면
    faces = {s: torch.tensor(face_sets['left' if s == 'right' else 'right'], dtype=torch.int64, device='cuda')[None] for s in sides}
    colors = {'right': [0.8, 0.5, 0.8], 'left': [0.4, 0.8, 0.7]}
    def renderer(K):
        cams = PerspectiveCameras(focal_length=((K[0][0], K[1][1]),), principal_point=((K[0][2], K[1][2]),), image_size=((H, W),), device='cuda', in_ndc=False)
        return MeshRenderer(rasterizer=MeshRasterizer(cameras=cams, raster_settings=RasterizationSettings(image_size=(H, W), blur_radius=0.0, faces_per_pixel=1, bin_size=None)),
                            shader=SoftPhongShader(device='cuda', cameras=cams, lights=PointLights(device='cuda', location=[[-2.0, -2.0, 2.0]])))
    rends = [renderer(Ks[c]) for c in range(C)]; w2cs = [np.linalg.inv(c2w[c]) for c in range(C)]
    proc = subprocess.Popen(['ffmpeg', '-nostdin', '-v', 'error', '-y', '-f', 'rawvideo', '-pix_fmt', 'bgr24', '-s', '1272x720', '-r', '15', '-i', '-', '-an',
                             '-c:v', 'libx264', '-crf', '20', '-pix_fmt', 'yuv420p', str(folder / 'mano_review.mp4')], stdin=subprocess.PIPE)
    try:
        for f in range(T):
            tiles = []
            for c in range(C):
                parts = []
                for side in sides:
                    vc = (np.c_[np.asarray(reg[f][side]), np.ones(778)] @ w2cs[c].T)[:, :3]
                    v = torch.tensor(vc, dtype=torch.float32, device='cuda')[None]; v[..., :2] *= -1
                    parts.append(Meshes(verts=v, faces=faces[side], textures=TexturesVertex(verts_features=torch.tensor(colors[side], device='cuda').expand_as(v))))
                mesh = parts[0] if len(parts) == 1 else join_meshes_as_scene(parts)
                rgba = rends[c](mesh).cpu().numpy()[0]
                alpha = np.repeat(rgba[..., 3:4], 3, -1); alpha[alpha > 0.3] = 1.
                bg = cv2.imread(str(a.prepared / f'color/{c}/{f}.png'))
                if bg is None: raise ValueError(f'Missing colour frame: camera {c} frame {f}')
                comp = rgba[..., :3] * alpha + bg.astype(np.float32) / 255.0 * (1 - alpha)
                tile = cv2.resize((comp * 255).astype(np.uint8), (636, 360))
                cv2.rectangle(tile, (0, 0), (636, 30), (20, 20, 20), -1)
                cv2.putText(tile, f'MANO | CAM {c + 1} | frame {f}' + ('' if sides == ['right'] else ' | R purple / L green'), (8, 22), cv2.FONT_HERSHEY_SIMPLEX, .6, (255, 255, 255), 1)
                tiles.append(tile)
            mosaic = np.vstack([np.hstack(tiles[:2]), np.hstack(tiles[2:])]); proc.stdin.write(mosaic.tobytes()); cv2.imwrite(str(frames / f'{f:06d}.jpg'), mosaic)
        proc.stdin.close()
        if proc.wait(): raise ValueError('Preview video encode failed')
    except BaseException:
        proc.kill(); proc.wait(); raise
    for stale in frames.glob('*.jpg'):
        if int(stale.stem) >= T: stale.unlink()
    (folder / 'validation.json').write_text(json.dumps({'frames': T, 'sides': sides, 'vertices_per_hand': 778,
        'checks': 'complete frames, expected sides, finite vertices, SO3, CPU parameters-to-mesh reproduction, all four-camera projection images',
        'algorithm': json.loads((a.out / 'settings.json').read_text()).get('algorithm', ALGORITHM), 'integrity': report, 'accuracy_approved': False}, indent=2))


if __name__ == '__main__':
    p = argparse.ArgumentParser()
    p.add_argument('action', choices=['check', 'net', 'fit', 'validate', 'preview'])
    p.add_argument('--mono', type=Path, required=True); p.add_argument('--ckpt', type=Path, required=True)
    p.add_argument('--out', type=Path); p.add_argument('--case', type=Path); p.add_argument('--prepared', type=Path)
    p.add_argument('--hand-ids', help='JSON {"0": ["1"], ...}: 카메라별 손 마스크 ID')
    p.add_argument('--sides', help='JSON ["right","left"] 등: 왼손·양손일 때만(없으면 오른손 한 손)')
    p.add_argument('--tracks', type=Path, help='양손 나누기 기준: 승인본 hand_sides (카메라별 <side>/<f>.png) 또는 04_masks/<ep>/hand_track (카메라별 sides/<side>/<f>.png)')
    a = p.parse_args()
    sys.path.insert(0, str(HERE))
    {'check': check, 'net': net, 'fit': fit, 'validate': validate_fit, 'preview': preview}[a.action](a)
