"""CoTracker3 추적을 빠르고 작게 계산하는 엔진. 고정된 pipeline/current/.../track_object.py와 알고리즘(커버리지 빈틈 시딩,
윈도 16·간격 8·반복 6회)은 같고, 계산 방법만 다릅니다.

1) 프레임 특징(fnet)은 카메라마다 한 번만 계산해 모든 시드가 다시 씁니다. fnet의 정규화는 InstanceNorm이라 프레임끼리 독립이고,
   원본은 시드마다 같은 프레임의 특징을 (윈도가 겹쳐 2번씩) 다시 계산했습니다.
2) 모델을 한 번만 올려 카메라 4대 × 손/물체 8개를 차례로 처리합니다.
3) 메모리: 상관(correlation) 계산은 점끼리 섞이지 않으므로 점을 나눠 계산해도 식이 같습니다. 점끼리 정보를 주고받는
   트랜스포머는 나누지 않습니다(나누면 결과가 달라짐). 영상은 uint8로 CPU에 두고 특징을 만들 때만 조금씩 GPU에 올립니다.

입력은 읽기만 하고, 결과는 out/<그룹>/<카메라>.npz에만 씁니다.
"""
import argparse, json, os, sys, time
from pathlib import Path

import cv2
import numpy as np
import torch
import torch.nn.functional as F

SETTINGS = {'seed_spacing': 3., 'max_pts_per_seed': 4000, 'cov_dilate': 7, 'gap_min_area': 600, 'cooldown': 4, 'min_track_frames': 8}
GROUPS = {0: 'cotracker', 1: 'cotracker_hand'}
DEV = 'cuda' if torch.cuda.is_available() else 'cpu'  # cpu는 수치 비교 테스트용


def load_model(repo):
    sys.path.insert(0, str(repo))
    return torch.hub.load(str(repo), 'cotracker3_online', source='local').to(DEV)


def original_module(path):
    """시딩 함수(sample_xy·coverage_mask)는 원본 파일의 것을 그대로 부릅니다."""
    import importlib.util
    spec = importlib.util.spec_from_file_location('track_object_original', path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class FastTracker:
    def __init__(self, predictor, corr_chunk=512, amp=False, fnet_batch=8, cache='gpu', point_split=0):
        self.p, self.m = predictor, predictor.model
        self.corr_chunk, self.amp, self.fnet_batch, self.cache, self.point_split = corr_chunk, amp, fnet_batch, cache, point_split
        self.fmaps = None

    def _autocast(self):
        return torch.autocast(DEV, dtype=torch.bfloat16, enabled=self.amp)

    @torch.no_grad()
    def set_video(self, frames):
        """frames: (T,H,W,3) uint8. 프레임마다 정규화된 특징(128×96×128)을 한 번만 계산해 둡니다."""
        self.T, self.H, self.W = frames.shape[:3]
        size, m, out = tuple(self.p.interp_shape), self.m, []
        self.fmaps = None
        for i in range(0, self.T, self.fnet_batch):
            x = torch.from_numpy(frames[i:i + self.fnet_batch]).to(DEV).permute(0, 3, 1, 2).float()
            x = F.interpolate(x, size, mode='bilinear', align_corners=True)
            x = 2 * (x / 255.0) - 1.0
            with self._autocast():
                f = m.fnet(x)
            f = f.float().permute(0, 2, 3, 1)
            f = f / torch.sqrt(torch.maximum(torch.sum(torch.square(f), axis=-1, keepdims=True), torch.tensor(1e-12, device=f.device)))
            f = f.permute(0, 3, 1, 2).contiguous()
            out.append(f if self.cache == 'gpu' else f.cpu())
        self.fmaps = torch.cat(out)
        if self.cache != 'gpu' and DEV == 'cuda':
            self.fmaps = self.fmaps.pin_memory()

    def _window(self, a, b):
        """전체 영상의 a..b 프레임 특징 피라미드. 16장보다 짧으면 원본처럼 마지막 프레임을 반복합니다."""
        S, L = self.m.window_len, self.m.latent_dim
        f = self.fmaps[a:b].to(DEV, non_blocking=True)
        if b - a < S:
            f = torch.cat([f, f[-1:].expand(S - (b - a), -1, -1, -1)])
        pyramid = [f[None]]
        for _ in range(self.m.corr_levels - 1):
            f = F.avg_pool2d(f, 2, stride=2)
            pyramid.append(f[None])
        return pyramid

    def _corr(self, pyramid, coords, support):
        """원본 forward_window의 상관 특징 부분을 점 corr_chunk개씩. 점마다 독립이라 나눠도 식이 같습니다."""
        m, (B, S, N, _) = self.m, coords.shape
        r = 2 * m.corr_radius + 1
        parts = []
        for j in range(0, N, self.corr_chunk or N):
            sl = slice(j, j + (self.corr_chunk or N))
            c = coords[:, :, sl].reshape(B * S, -1, 2)
            n, levels = c.shape[1], []
            for i in range(m.corr_levels):
                feat = m.get_correlation_feat(pyramid[i], c / 2 ** i)
                sup = support[i][:, :, :, sl].view(B, 1, r, r, n, m.latent_dim).squeeze(1).permute(0, 3, 1, 2, 4)
                vol = torch.einsum('btnhwc,bnijc->btnhwij', feat, sup)
                levels.append(m.corr_mlp(vol.reshape(B * S * n, r * r * r * r)))
                del feat, vol
            parts.append(torch.cat(levels, -1).view(B, S, n, -1))
        return torch.cat(parts, 2)

    def _iterate(self, pyramid, coords, support, vis, conf, iters=6):
        """원본 CoTrackerThreeBase.forward_window와 같은 식(상관만 _corr로)."""
        from cotracker.models.core.cotracker.cotracker3_online import posenc
        m, (B, S, N, _) = self.m, coords.shape
        scale = torch.tensor([m.model_resolution[1], m.model_resolution[0]], device=coords.device) / m.stride
        for _ in range(iters):
            corr = self._corr(pyramid, coords, support)
            fwd = F.pad(coords[:, :-1] - coords[:, 1:], (0, 0, 0, 0, 0, 1)) / scale
            bwd = F.pad(coords[:, 1:] - coords[:, :-1], (0, 0, 0, 0, 1, 0)) / scale
            rel = posenc(torch.cat([fwd, bwd], -1), min_deg=0, max_deg=10)
            x = torch.cat([vis, conf, corr, rel], -1).permute(0, 2, 1, 3).reshape(B * N, S, -1)
            del corr, rel
            x = (x + m.interpolate_time_embed(x, S)).view(B, N, S, -1)
            d = m.updateformer(x, add_space_attn=True).permute(0, 2, 1, 3).float()
            del x
            coords, vis, conf = coords + d[..., :2], vis + d[..., 2:3], conf + d[..., 3:]
        return coords, vis, conf

    @torch.no_grad()
    def track(self, fs, queries_xy):
        """fs 프레임의 점(x,y)을 영상 끝까지 추적. 반환: (T-fs,n,2) 좌표, (T-fs,n) 가시성. 원본 online_forward와 같은 윈도 배치."""
        if self.point_split and len(queries_xy) > self.point_split:
            # 비교용: 점을 나눠 따로 추적(점 사이 어텐션이 끊겨 결과가 달라짐)
            order = np.arange(len(queries_xy)) % int(np.ceil(len(queries_xy) / self.point_split))
            tr = vs = None
            for g in range(order.max() + 1):
                t, v = self._track(fs, queries_xy[order == g])
                if tr is None:
                    tr, vs = np.zeros((len(t), len(queries_xy), 2), np.float32), np.zeros((len(t), len(queries_xy)), bool)
                tr[:, order == g], vs[:, order == g] = t, v
            return tr, vs
        return self._track(fs, queries_xy)

    def _track(self, fs, queries_xy):
        m, p = self.m, self.p
        S, step, L = m.window_len, m.window_len // 2, self.T - fs
        hi, wi = p.interp_shape
        q = torch.tensor(np.asarray(queries_xy), dtype=torch.float32, device=DEV)[None]
        q = q * q.new_tensor([(wi - 1) / (self.W - 1), (hi - 1) / (self.H - 1)]) / m.stride
        n = q.shape[1]
        coords = q[:, None].expand(1, S, n, 2)
        vis = torch.zeros((1, S, n, 1), device=DEV)
        conf = torch.zeros_like(vis)
        out_c, out_v = torch.zeros((L, n, 2), device=DEV), torch.zeros((L, n), device=DEV)
        out_f = torch.zeros_like(out_v)
        support = None
        for ind in range(0, max(1, L - step), step):
            t = min(S, L - ind)
            pyramid = self._window(fs + ind, fs + ind + t)
            if support is None:
                zero = torch.zeros((1, n), dtype=torch.long, device=DEV)
                support = [m.get_track_feat(pyramid[i], zero, q / 2 ** i, support_radius=m.corr_radius)[1].unsqueeze(1)
                           for i in range(m.corr_levels)]
            else:
                def carry(v):
                    v = v[ind:ind + step][None]
                    return torch.cat([v, v[:, -1:].expand(-1, step, *v.shape[2:])], 1)
                # 원본은 앞 윈도의 예측(입력 해상도 px)을 stride로 나눠 초기값으로 씁니다.
                coords, vis, conf = carry(out_c) / m.stride, carry(out_v)[..., None], carry(out_f)[..., None]
            with self._autocast():
                coords, vis, conf = self._iterate(pyramid, coords, support, vis, conf)
            out_c[ind:ind + t] = coords[0, :t] * float(m.stride)
            out_v[ind:ind + t], out_f[ind:ind + t] = vis[0, :t, :, 0], conf[0, :t, :, 0]
        tr = out_c * out_c.new_tensor([(self.W - 1) / (wi - 1), (self.H - 1) / (hi - 1)])
        vs = torch.sigmoid(out_v) * torch.sigmoid(out_f) > 0.6
        return tr.cpu().numpy(), vs.cpu().numpy()


def track_masks(track, masks, T, H, W, orig, s=SETTINGS, replay=None):
    """원본 main()의 시딩 순서 그대로. track(fs, 점) → (좌표, 가시성). replay=[(프레임, 점)…]이면 그 시드를 그대로 씁니다(비교용)."""
    appear = [f for f in range(T) if masks[f] is not None and masks[f].any()]
    if not appear:
        return None
    rng = np.random.default_rng(0)
    G = [np.zeros((T, 0, 2), np.float32), np.zeros((T, 0), bool), np.zeros(0, np.int32)]
    seeds = []

    def add(fs, region=None, q=None):
        if q is None:
            if T - fs < s['min_track_frames']:
                return 0
            q = orig.sample_xy(region, s['seed_spacing'], s['max_pts_per_seed'], rng)
        if not len(q):
            return 0
        pt, pv = track(fs, q)
        tr, vs = np.zeros((T, len(q), 2), np.float32), np.zeros((T, len(q)), bool)
        tr[fs:], vs[fs:] = pt, pv
        G[0], G[1] = np.concatenate([G[0], tr], 1), np.concatenate([G[1], vs], 1)
        G[2] = np.concatenate([G[2], np.full(len(q), fs, np.int32)])
        seeds.append((fs, q))
        return len(q)

    if replay is not None:
        for fs, q in replay:
            add(fs, q=q)
        return G, seeds
    last = appear[0]
    add(last, masks[last])
    for f in range(appear[0] + 1, T):
        if masks[f] is None or not masks[f].any() or f - last < s['cooldown']:
            continue
        gap = masks[f] & ~orig.coverage_mask(*G, f, H, W, s['cov_dilate'])
        if int(gap.sum()) >= s['gap_min_area'] and add(f, gap):
            last = f
    return G, seeds


def read_masks(case, cam, obj, T):
    out = {}
    for f in range(T):
        m = cv2.imread(f'{case}/mask/{cam}/{obj}/{f}.png', 0)
        out[f] = None if m is None else m > 127
    return out


def save_npz(path, G):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name('.' + path.name)
    with tmp.open('wb') as f:
        np.savez(f, tracks=G[0][:, :, ::-1], visibility=G[1], query_frame=G[2])
    tmp.replace(path)


def serve(a):
    """track_fast_hook.py용: stdin에서 작업(JSON 한 줄)을 받아 계산하고 stdout으로 한 줄씩 답합니다. stdin이 닫히면 끝냅니다."""
    import imageio.v3 as iio
    answer = os.fdopen(os.dup(1), 'w', buffering=1)
    os.dup2(2, 1)  # 라이브러리 출력이 응답에 섞이지 않게 합니다.
    orig, tracker = original_module(a.original), None
    for line in sys.stdin:
        job = json.loads(line)
        try:
            t = time.monotonic()
            if tracker is None:
                tracker = FastTracker(load_model(a.repo), corr_chunk=a.corr_chunk, amp=a.amp, cache=a.cache)
            frames = iio.imread(f"{job['case']}/color/{job['camera']}.mp4", plugin='FFMPEG')
            T, H, W = frames.shape[:3]
            tracker.set_video(frames)
            result = track_masks(tracker.track, read_masks(job['case'], job['camera'], job['obj'], T), T, H, W, orig)
            if result is None:
                raise ValueError('마스크가 있는 프레임이 없습니다')
            save_npz(job['out'], result[0])
            info = {'seeds': len(result[1]), 'points': int(result[0][0].shape[1]), 'seconds': round(time.monotonic() - t, 2),
                    'settings': {'corr_chunk': a.corr_chunk, 'cache': a.cache, 'amp': a.amp},
                    'max_reserved_mib': torch.cuda.max_memory_reserved() >> 20}
            with open(job['log'], 'a') as f:
                f.write(f"[track_fast] obj {job['obj']} cam {job['camera']} seeds (frame, npts): {[(x, len(q)) for x, q in result[1]]}  -> "
                        f"{info['points']} tracks total · {info['seconds']}s · VRAM {info['max_reserved_mib']} MiB\n")
            answer.write(json.dumps({'ok': True, 'result': info}) + '\n')
        except Exception as ex:
            answer.write(json.dumps({'ok': False, 'error': f'{type(ex).__name__}: {ex}'}) + '\n')


def main():
    import imageio.v3 as iio
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--serve', action='store_true')
    ap.add_argument('--case', help='color/<카메라>.mp4와 mask/<카메라>/<0|1>/가 있는 폴더(읽기만 함)')
    ap.add_argument('--out')
    ap.add_argument('--repo', required=True)
    ap.add_argument('--original', required=True, help='고정된 track_object.py')
    ap.add_argument('--jobs', default='0:0,0:1,0:2,0:3,1:0,1:1,1:2,1:3', help='물체:카메라 목록')
    ap.add_argument('--corr_chunk', type=int, default=512)
    ap.add_argument('--cache', choices=['gpu', 'cpu'], default='gpu')
    ap.add_argument('--amp', action='store_true')
    a = ap.parse_args()
    if a.serve:
        return serve(a)
    t0 = time.monotonic()
    orig = original_module(a.original)
    tracker = FastTracker(load_model(a.repo), corr_chunk=a.corr_chunk, amp=a.amp, cache=a.cache)
    print(json.dumps({'load_seconds': round(time.monotonic() - t0, 2)}), flush=True)
    # 같은 카메라의 물체·손은 특징을 함께 쓰므로 카메라 순서로 돕니다.
    jobs = sorted((int(c), int(o)) for o, c in (j.split(':') for j in a.jobs.split(',')))
    now = None
    for cam, obj in jobs:
        t = time.monotonic()
        if cam != now:
            frames = iio.imread(f'{a.case}/color/{cam}.mp4', plugin='FFMPEG')
            tracker.set_video(frames)
            now = cam
        T, H, W = frames.shape[:3]
        result = track_masks(tracker.track, read_masks(a.case, cam, obj, T), T, H, W, orig)
        if result is None:
            print(f'[skip] cam {cam} obj {obj}: mask 없음', flush=True)
            continue
        G, seeds = result
        save_npz(Path(a.out) / GROUPS[obj] / f'{cam}.npz', G)
        print(json.dumps({'camera': cam, 'obj': obj, 'seeds': [(f, len(q)) for f, q in seeds], 'points': int(G[0].shape[1]),
                          'seconds': round(time.monotonic() - t, 2), 'reserved_mib': torch.cuda.max_memory_reserved() >> 20}), flush=True)


if __name__ == '__main__':
    main()
