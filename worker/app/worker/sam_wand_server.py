"""SAM3.1 마법봉: 검수 화면의 클릭 한 번으로 한 프레임의 손/물체 마스크를 만듭니다.

sam-env Python에서 상주하며 표준입력으로 JSON 요청을 한 줄씩 받고, 표준출력으로 JSON 응답을 한 줄씩 냅니다.
GPU 잠금과 유휴 종료는 이 프로세스를 띄운 worker_service가 관리합니다.
--park를 붙이면 모델을 CPU 메모리에만 올려 두고 기다리다가, 첫 줄({"type": "wake"})을 받으면 GPU로 옮기고 시작합니다.

요청: {"image": "<RGB png 경로>", "points": [[x, y, label], ...], "text": "cloth" | "", "threshold": 0.5}
  - x, y는 0~1 정규화 좌표, label 1=포함(양성) 0=제외(음성)
  - text가 있으면 SAM3 개념(텍스트) 검출로 같은 종류의 물체를 모두 찾은 뒤, 첫 양성 클릭이 들어간 물체를 고르고
    나머지 클릭으로 그 물체를 다듬습니다. 클릭 위치에 해당 물체가 없으면 클릭만으로 분할합니다.
  - "near": true(빈 마스크 이어 붙이기)면 클릭 위치에 물체가 없을 때 가장 가까운 검출을 고릅니다
    (화면 대각선의 "near_max" 비율 이내, 기본 0.08). method = "text-near".
응답: {"ok": true, "mask_png": base64, "width", "height", "method", "score", "instances", "message"}

추적 일괄 교체 요청: {"type": "track", "color_dir": "<.../color/<cam>>", "start": f, "from": a, "to": b, "fps": 30,
                    "points": [...], "text": "", "threshold": 0.5, "out": "<새 폴더>"}
  - start 프레임에서 위와 같은 방법으로 시드 마스크를 만들고, SAM3 트래커로 start→to(정방향), start→from(역방향)
    전파합니다. 프레임별 마스크를 out/<프레임>.png 로 쓰고(빈 프레임은 파일 없음), 진행률은 out/progress.json.
  응답: {"ok": true, "frames": [a, b], "start", "nonempty", "empty": [...], "seed_area", "method", "message"}
"""
import base64, io, json, os, sys, time, traceback

# 응답은 원래 표준출력으로만 보내고, 라이브러리가 찍는 로그(print 포함)는 모두 표준오류로 돌립니다.
# (스크립트로 실행할 때만. dags/sam_combo.py는 이 파일을 모듈로 불러 같은 SAM3 모델로 fill()만 씁니다.)
if __name__ == '__main__':
    PROTO = os.fdopen(os.dup(1), 'w', buffering=1)
    os.dup2(2, 1)
    sys.stdout = sys.stderr

import numpy as np
from PIL import Image


def log(*a):
    print('[wand]', *a, file=sys.stderr, flush=True)


log('loading SAM3.1 predictor…')
t0 = time.monotonic()
import torch
from sam3.model_builder import build_sam3_predictor


# 상주 서버로 띄웠을 때만 쓰는 절약 모드입니다. sam_combo.py가 모듈로 불러 본 SAM3와 모델을 나눠 쓸 때는 모델을 건드리지 않습니다.
LEAN = __name__ == '__main__'


def build_fast():
    """build_sam3_predictor와 같은 모델을 군더더기 없이 만듭니다.

    원래 빌더는 (1) 곧바로 버릴 이미지 백본을 하나 더 만들고 (2) 같은 체크포인트를 두 번 읽고 (3) 곧 덮어쓸 가중치를
    난수로 채웁니다. 여기서는 셋 다 건너뜁니다. 난수를 건너뛰므로, 체크포인트에 없는 가중치가 하나라도 있으면
    (계산으로 만드는 freqs_cis 버퍼 제외) 예외를 내고 호출한 쪽이 원래 빌더로 다시 만듭니다.
    모두 CPU 메모리에서 만들고 GPU는 건드리지 않습니다. GPU로는 wake()가 옮깁니다.
    """
    from unittest import mock
    from torch.overrides import TorchFunctionMode
    load = torch.load

    class OnCpu(TorchFunctionMode):
        """SAM3 코드가 device='cuda'로 바로 만드는 작은 표(위치 인코딩 등)도 CPU에 만듭니다."""
        def __torch_function__(self, func, types, args=(), kwargs=None):
            kwargs = dict(kwargs or {})
            if func is torch.Tensor.cuda:
                return args[0]
            if kwargs.get('device') is not None and torch.device(kwargs['device']).type == 'cuda':
                kwargs['device'] = 'cpu'
            return func(*args, **kwargs)

    keep = lambda self, *a, **k: self
    # GPU 세대만 묻는 코드(Ampere 이상인지)입니다. 실제로 물으면 GPU 메모리를 수백 MB 잡으므로, 지원하는 GPU로 답해 둡니다.
    props = type('Props', (), {'major': 8, 'minor': 9, 'name': 'parked', 'total_memory': 24 << 30})()
    with mock.patch.object(torch.cuda, 'get_device_properties', lambda *a, **k: props), \
            mock.patch.object(torch.cuda, 'is_bf16_supported', lambda *a, **k: True), OnCpu():
        import sam3.model_builder as mb
        from sam3.model.sam3_multiplex_tracking import Sam3MultiplexTrackingWithInteractivity as Demo
        tracker = mb.build_sam3_multiplex_video_model

        def light_tracker(**kw):
            # 추적기의 백본은 빌더가 바로 지우므로 만들지 않고, 가중치는 뒤의 전체 체크포인트에서 한 번만 읽습니다.
            with mock.patch.object(mb, '_create_multiplex_tri_backbone', lambda **k: None), \
                    mock.patch.object(mb, 'TriHeadVisionOnly', lambda **k: torch.nn.Identity()):
                return tracker(**{**kw, 'checkpoint_path': None, 'load_from_HF': False, 'device': 'cpu'})

        def load_weights(self, state, strict=True):
            result = torch.nn.Module.load_state_dict(self, state, strict=False)
            lost = [k for k in result.missing_keys if 'freqs_cis' not in k]
            if lost:
                raise RuntimeError(f'체크포인트에 없는 가중치: {lost[:5]}')
            return result

        with mock.patch.object(mb, 'build_sam3_multiplex_video_model', light_tracker), \
                mock.patch.object(torch, 'load', lambda f, **k: load(f, **{**k, 'mmap': True})), \
                mock.patch.object(Demo, 'load_state_dict', load_weights), mock.patch.object(Demo, 'cuda', keep), \
                mock.patch.object(torch.Tensor, 'uniform_', keep), mock.patch.object(torch.Tensor, 'normal_', keep), \
                mock.patch.object(torch.Tensor, 'erfinv_', keep):
            predictor = mb.build_sam3_predictor(version='sam3.1', use_fa3=False)
    slim(predictor.model)
    return predictor


def wake(model):
    """CPU 메모리에 만들어 둔 모델을 GPU로 옮깁니다(약 0.5초). 텍스트 인코더는 CPU에 남깁니다."""
    def moved(v):
        if isinstance(v, torch.Tensor):
            return v.cuda()
        if type(v) in (list, tuple):
            return type(v)(moved(x) for x in v)
        if type(v) is dict:
            return {k: moved(x) for k, x in v.items()}
        return v

    encoder = model.detector.backbone.language_backbone
    skip = {id(m) for m in encoder.modules()}
    for m in model.modules():
        if id(m) in skip:
            continue
        for table in (m._parameters, m._buffers):
            for v in table.values():
                if v is not None:
                    v.data = v.data.cuda()
        # 모듈에 그냥 달아 둔 텐서(미리 계산한 위치 인코딩 등)는 Module.cuda()가 옮기지 않으므로 직접 옮깁니다.
        for k, v in list(vars(m).items()):
            if k in ('_parameters', '_buffers', '_modules'):
                continue
            if k == '_device':  # SAM3가 기억해 둔 장치
                m._device = None
            elif isinstance(v, (torch.Tensor, list, tuple, dict)):
                setattr(m, k, moved(v))


def slim(model):
    """autocast(bf16)가 어차피 16비트로 바꿔 쓰는 가중치를 처음부터 16비트로 둡니다(계산 결과는 같음).

    그대로 두면 32비트 원본과 autocast가 만든 16비트 사본이 함께 GPU에 남습니다. autocast를 끄고 계산하는
    디코더 FFN(linear1·linear2)과, autocast가 32비트로 계산하는 정규화 층은 32비트로 둡니다. 추적기의 메모리 인코더
    (maskmem_backbone)도 32비트로 둡니다. 16비트로 바꾸면 추적 마스크가 프레임마다 몇 픽셀씩 달라지는 것을 확인했습니다.
    """
    nn = torch.nn
    from sam3.model.decoder import TransformerDecoderLayer
    full = {id(m) for d in model.modules() if isinstance(d, TransformerDecoderLayer) for m in (d.linear1, d.linear2)}
    full |= {id(m) for m in model.tracker.maskmem_backbone.modules()}
    for m in model.modules():
        if id(m) in full:
            continue
        names = (('weight', 'bias') if isinstance(m, (nn.Linear, nn.modules.conv._ConvNd)) else
                 ('in_proj_weight', 'in_proj_bias') if isinstance(m, nn.MultiheadAttention) else ())
        for name in names:
            p = getattr(m, name, None)
            if p is not None and p.dtype == torch.float32:
                p.data = p.data.to(torch.bfloat16)


FEATURES = {'key': None, 'out': None}  # 마지막으로 본 사진 한 장의 이미지 특징
TEXTS = {}  # 이름 -> 텍스트 특징(작음)
MAX_TEXTS = 32


def install_caches(model):
    """같은 사진을 다시 클릭할 때 이미지 특징을, 같은 이름을 다시 쓸 때 텍스트 특징을 재사용합니다."""
    backbone = model.detector.backbone
    image, text, encoder = backbone.forward_image, backbone.forward_text, backbone.language_backbone

    def forward_image(samples, **kw):
        if FEATURES['key'] is None or kw:
            return image(samples, **kw)
        if FEATURES['out'] is None:
            FEATURES['out'] = image(samples)
        return dict(FEATURES['out'])

    def forward_text(captions, input_boxes=None, additional_text=None, device='cuda'):
        key = tuple(captions) if input_boxes is None and additional_text is None else None
        if key is None or key not in TEXTS:
            # 텍스트 인코더는 새 이름이 나올 때만 GPU에 올립니다.
            encoder.to(model.device)
            try:
                out = text(captions, input_boxes=input_boxes, additional_text=additional_text, device=device)
            finally:
                encoder.to('cpu')
            if key is None:
                return out
            while len(TEXTS) >= MAX_TEXTS:
                TEXTS.pop(next(iter(TEXTS)))
            TEXTS[key] = out
        return dict(TEXTS[key])

    backbone.forward_image, backbone.forward_text = forward_image, forward_text


def use_image(path):
    """지금부터 계산할 사진을 정합니다. 사진이 바뀌면 앞 사진의 특징을 버립니다. None이면 재사용하지 않습니다(영상 추적)."""
    if not LEAN:
        return
    key = None
    if path is not None:
        st = os.stat(path)
        key = (path, st.st_mtime_ns, st.st_size)
    if key != FEATURES['key']:
        FEATURES.update(key=key, out=None)


def build(before_gpu=lambda: None):
    """before_gpu: 모델을 CPU 메모리에 다 만든 뒤, GPU로 옮기기 직전에 부릅니다(대기 모드에서 신호를 기다리는 곳)."""
    if not LEAN:
        return build_sam3_predictor(version='sam3.1', use_fa3=False)
    try:
        predictor = build_fast()
    except Exception as e:  # SAM3 코드나 체크포인트가 달라졌을 때: 느리지만 원래 방법으로 만듭니다.
        log('fast build failed, using the stock builder:', repr(e))
        before_gpu()
        predictor = build_sam3_predictor(version='sam3.1', use_fa3=False)
        slim(predictor.model)
        predictor.model.detector.backbone.language_backbone.to('cpu')
        free_gpu()
    else:
        before_gpu()
        wake(predictor.model)
    install_caches(predictor.model)
    return predictor


SESSIONS = {}  # image path -> session id (가장 최근 몇 개만 유지)
MAX_SESSIONS = 1 if LEAN else 4  # 사진을 다시 읽는 시간은 짧고, 열린 세션마다 GPU 메모리를 약 270MB씩 씁니다.
CLICK_OBJ = 1000  # 클릭 전용 물체 번호 (텍스트 검출 번호와 겹치지 않게)


def session_for(path):
    use_image(path)
    sid = SESSIONS.pop(path, None)
    if sid is None:
        sid = PREDICTOR.handle_request(request=dict(type='start_session', resource_path=path,
                                                    offload_video_to_cpu=True))['session_id']
    SESSIONS[path] = sid  # 최근 사용 순서로 다시 넣음
    while len(SESSIONS) > MAX_SESSIONS:
        old_path, old = next(iter(SESSIONS.items()))
        SESSIONS.pop(old_path)
        try:
            PREDICTOR.handle_request(request=dict(type='close_session', session_id=old))
        except Exception:
            pass
    return sid


def free_gpu(close_sessions=False):
    """GPU 캐시 메모리 정리. close_sessions=True면 마법봉 이미지 세션도 모두 닫습니다."""
    import gc
    if close_sessions:
        for sid in list(SESSIONS.values()):
            try:
                PREDICTOR.handle_request(request=dict(type='close_session', session_id=sid))
            except Exception:
                pass
        SESSIONS.clear()
    gc.collect()
    if torch.cuda.is_available():
        torch.cuda.empty_cache()


def reset(sid):
    PREDICTOR.handle_request(request=dict(type='reset_session', session_id=sid))


def masks_of(outputs):
    """add_prompt 결과 -> [(obj_id, bool mask, score)]"""
    result = []
    ids = list(outputs.get('out_obj_ids', []))
    probs = outputs.get('out_probs')
    for i, oid in enumerate(ids):
        m = np.asarray(outputs['out_binary_masks'][i]).astype(bool)
        if m.ndim == 3:
            m = m[0]
        score = float(np.asarray(probs[i]).reshape(-1)[0]) if probs is not None and len(probs) > i else None
        result.append((int(oid), m, score))
    return result


def add(sid, **kw):
    return PREDICTOR.handle_request(request=dict(type='add_prompt', session_id=sid, frame_index=0, **kw))['outputs']


def wait_for_wake():
    """--park로 띄웠으면 {"type": "wake"}가 올 때까지 GPU를 쓰지 않고 기다립니다. 입력이 닫히면 그대로 끝냅니다."""
    if not (LEAN and '--park' in sys.argv[1:]):
        return
    # 32비트 원본을 읽으며 쓴 메모리를 운영체제에 돌려줍니다(안 하면 기다리는 동안 2GB 남짓 더 잡고 있음).
    import ctypes, gc
    gc.collect()
    try:
        ctypes.CDLL('libc.so.6').malloc_trim(0)
    except (OSError, AttributeError):
        pass
    log(f'parked in RAM after {time.monotonic() - t0:.1f}s')
    if not sys.stdin.readline():
        sys.exit(0)


PREDICTOR = build(wait_for_wake)
log(f'ready in {time.monotonic() - t0:.1f}s')


def segment(req):
    mask, info = seed_mask(req)
    out = io.BytesIO()
    Image.fromarray((mask.astype(np.uint8) * 255)).save(out, format='PNG')
    return {'ok': True, 'mask_png': base64.b64encode(out.getvalue()).decode(), **info}


def seed_mask(req):
    path = req['image']
    if not os.path.isfile(path):
        raise ValueError('원본 RGB 프레임이 없습니다.')
    pts = req.get('points') or []
    if not pts or not any(int(p[2]) == 1 for p in pts):
        raise ValueError('포함할 위치를 한 번 이상 클릭하세요.')
    xy = [[min(1.0, max(0.0, float(p[0]))), min(1.0, max(0.0, float(p[1])))] for p in pts]
    labels = [1 if int(p[2]) == 1 else 0 for p in pts]
    text = str(req.get('text') or '').strip()[:120]
    thr = float(req.get('threshold') or 0.5)
    with Image.open(path) as im:
        W, H = im.size
    first = next(i for i, l in enumerate(labels) if l == 1)
    px, py = min(W - 1, int(xy[first][0] * W)), min(H - 1, int(xy[first][1] * H))
    sid = session_for(path)
    method, mask, score, instances, message = None, None, None, 0, ''

    if text:
        reset(sid)
        found = masks_of(add(sid, text=text, output_prob_thresh=thr))
        instances = len(found)
        hit = [f for f in found if f[1].shape == (H, W) and f[1][py, px]]
        if hit:
            oid, mask, score = max(hit, key=lambda f: (f[2] or 0))
            method = 'text'
            message = f'"{text}" 검출 {instances}개 중 클릭한 물체를 선택했습니다.'
            if len(pts) > 1:
                # 같은 물체(obj_id)에 클릭을 더해 경계를 다듬습니다.
                try:
                    refined = [f for f in masks_of(add(sid, points=xy, point_labels=labels, obj_id=oid))
                               if f[0] == oid]
                    if refined and refined[0][1].any():
                        mask, method = refined[0][1], 'text+points'
                        message += ' 추가 클릭으로 다듬었습니다.'
                except Exception as e:  # 다듬기 실패 시 텍스트 결과를 그대로 씁니다.
                    log('refine failed:', e)
                    message += ' (클릭 다듬기는 실패해 이름 검출 결과를 사용)'
        elif req.get('near') and found:
            # 빈 마스크 이어 붙이기: 점은 이웃 프레임 마스크에서 옮겨 온 위치라 손이 조금 움직이면 손 밖에 떨어집니다.
            # 그때는 점에서 가장 가까운 검출을 고르되, 화면 대각선의 near_max(기본 8%) 안에 있을 때만 씁니다.
            limit = float(req.get('near_max') or 0.08) * (W * W + H * H) ** 0.5
            best = None
            for f in found:
                if f[1].shape != (H, W):
                    continue
                ys, xs = np.nonzero(f[1])
                if not len(xs):
                    continue
                d = float(np.sqrt(((xs - px) ** 2 + (ys - py) ** 2).min()))
                if best is None or d < best[0]:
                    best = (d, f)
            if best and best[0] <= limit:
                _, mask, score = best[1]
                method = 'text-near'
                message = f'"{text}" 검출 {instances}개 중 점에서 가장 가까운 것({best[0]:.0f}px)을 선택했습니다.'
            else:
                message = (f'"{text}"(으)로 {instances}개를 찾았지만 점 근처에 없어 클릭만으로 분할했습니다.')
        else:
            message = (f'"{text}"(으)로 {instances}개를 찾았지만 클릭 위치에 없어 클릭만으로 분할했습니다.'
                       if instances else f'"{text}"(으)로 찾지 못해 클릭만으로 분할했습니다.')

    if mask is None:
        # SAM3.1 다중 물체 모델은 텍스트 검출을 한 번 거친 세션에서만 점 프롬프트를 받습니다.
        # 이름이 없으면 검출 결과와 무관한 일반어로 세션을 초기화하고, 새 물체 번호로 클릭만 사용합니다.
        if not text:
            reset(sid)
            add(sid, text='object', output_prob_thresh=thr)
        got = [f for f in masks_of(add(sid, points=xy, point_labels=labels, obj_id=CLICK_OBJ))
               if f[0] == CLICK_OBJ and f[1].shape == (H, W)]
        if not got or not got[0][1].any():
            raise ValueError('클릭한 위치에서 영역을 찾지 못했습니다. 다른 위치를 클릭해 보세요.')
        _, mask, score = max(got, key=lambda f: f[1].sum())
        method = 'points'
        message = message or '클릭 위치로 분할했습니다.'

    return mask, {'width': W, 'height': H, 'method': method, 'score': score, 'instances': instances,
                  'area': int(mask.sum()), 'message': message}


def track_feats(model, state, f, reverse):
    """추적에 쓰는 프레임 f의 이미지 특징만 준비합니다.

    SAM3의 _prepare_backbone_feats는 추적에 쓰지 않는 물체 검출까지 16프레임씩 함께 돌립니다. 여기서는 특징만 계산해
    feature_cache에 같은 형식(sam3_multiplex_base.run_backbone_and_detection의 Step 3)으로 넣습니다.
    """
    if not LEAN:
        return model._prepare_backbone_feats(state, f, reverse)
    from sam3.model.data_misc import NestedTensor
    cache = state['feature_cache']
    if f not in cache:
        frame = state['input_batch'].img_batch.tensors[f]
        out = model.detector.backbone.forward_image(frame.unsqueeze(0).to(model.device, torch.float32), need_sam3_out=False)
        packed = {}
        for name, part, dec in (('interactive', 'interactive', model.tracker.interactive_sam_mask_decoder),
                                ('sam2_backbone_out', 'sam2_backbone_out', model.tracker.sam_mask_decoder)):
            fpn = [x.tensors for x in out[part]['backbone_fpn']]
            fpn = [dec.conv_s0(fpn[0]), dec.conv_s1(fpn[1]), fpn[2]]
            packed[name] = {'vision_features': fpn[-1], 'vision_mask': None, 'vision_pos_enc': out[part]['vision_pos_enc'],
                            'backbone_fpn': [NestedTensor(x, None) for x in fpn]}
        cache[f] = (frame, packed)
    cache.pop(f + 1 if reverse else f - 1, None)


def track(req):
    """클릭한 프레임의 시드 마스크를 SAM3 트래커로 앞뒤로 전파합니다(sam_object_point_track.py와 같은 추적 경로)."""
    import subprocess
    color, out = req['color_dir'], req['out']
    a, b, s = int(req['from']), int(req['to']), int(req['start'])
    if not (0 <= a <= s <= b):
        raise ValueError('추적 구간이 잘못되었습니다.')
    os.makedirs(out)  # 새 폴더만 사용
    n = b - a + 1
    def progress(done, phase):
        tmp = os.path.join(out, '.progress.tmp')
        with open(tmp, 'w') as f:
            json.dump({'done': done, 'total': n, 'phase': phase}, f)
        os.replace(tmp, os.path.join(out, 'progress.json'))
    progress(0, 'seed')
    # GPU 초기화: 마법봉 이미지 세션(최근 몇 개 캐시)을 모두 닫고 캐시 메모리를 비운 뒤 시작합니다.
    free_gpu(close_sessions=True)
    if torch.cuda.is_available():
        torch.cuda.reset_peak_memory_stats()
    seed, info = seed_mask(dict(req, image=os.path.join(color, f'{s}.png')))
    H, W = seed.shape
    if LEAN:  # 시드를 만든 사진의 특징과 세션은 추적에 쓰지 않으므로 먼저 비웁니다.
        use_image(None)
        free_gpu(close_sessions=True)
    # 구간만 무손실 mp4로 만듭니다(원본 PNG는 바꾸지 않음). 영상 안 프레임 번호 = 원래 번호 - a
    video = os.path.join(out, 'track_input.mp4')
    subprocess.run(['ffmpeg', '-v', 'error', '-n', '-framerate', str(req.get('fps') or 30), '-start_number', str(a),
                    '-i', os.path.join(color, '%d.png'), '-frames:v', str(n), '-c:v', 'libx264rgb', '-crf', '0',
                    '-preset', 'fast', video], check=True)
    sid = PREDICTOR.handle_request(request=dict(type='start_session', resource_path=video,
                                                offload_video_to_cpu=True))['session_id']
    model = PREDICTOR.model
    nonempty, empty, done, last = 0, [], 0, 0.0
    try:
        state = PREDICTOR._get_session(sid)['state']
        init = torch.from_numpy(seed.astype(np.float32) * 2 - 1).to(model.device)[None]
        # 정방향(start→to), 역방향(start→from). 방향마다 시드에서 새 추적을 시작합니다.
        for reverse, frames in ((False, range(s - a, n)), (True, range(s - a, -1, -1))):
            # 방향마다 프레임 특징 캐시를 비우고 시작합니다(정방향에서 남은 특징이 역방향에 쌓이지 않게).
            for k in [k for k in state['feature_cache'] if isinstance(k, int)]:
                state['feature_cache'].pop(k, None)
            if torch.cuda.is_available():
                torch.cuda.empty_cache()
            track_feats(model, state, s - a, reverse)
            trackers = model._tracker_add_new_objects(
                frame_idx=s - a, num_frames=n, new_obj_ids=[0], new_obj_masks=init, tracker_states_local=[],
                orig_vid_height=H, orig_vid_width=W, feature_cache=state['feature_cache'])
            for f in frames:
                # reverse를 정확히 넘겨야 SAM3가 지난 프레임 특징을 지웁니다(틀리면 역방향에서 GPU 메모리가 계속 늘어남).
                track_feats(model, state, f, reverse)
                ids, low, _ = model._propogate_tracker_one_frame_local_gpu(
                    trackers, frame_idx=f, reverse=reverse, run_mem_encoder=True)
                if reverse and f == s - a:
                    continue  # 시작 프레임은 정방향에서 이미 저장
                if list(ids) != [0]:
                    raise RuntimeError(f'추적 결과가 예상과 다릅니다: {ids} (프레임 {f + a})')
                # 시작 프레임은 화면에서 확인한 시드 마스크를 그대로 씁니다.
                m = seed if f == s - a else model._convert_low_res_mask_to_video_res(low[0], state).detach().cpu().numpy().astype(bool).squeeze()
                if m.shape != (H, W):
                    raise RuntimeError(f'마스크 크기가 다릅니다: {m.shape}')
                if m.any():
                    Image.fromarray(m.astype(np.uint8) * 255).save(os.path.join(out, f'{f + a}.png'))
                    nonempty += 1
                else:
                    empty.append(f + a)
                done += 1
                if time.monotonic() - last > 1.5:
                    progress(done, 'track'); last = time.monotonic()
    finally:
        try:
            PREDICTOR.handle_request(request=dict(type='close_session', session_id=sid))
        except Exception:
            pass
        if os.path.exists(video):
            os.unlink(video)
    progress(n, 'done')
    peak = int(torch.cuda.max_memory_allocated() / 2**20) if torch.cuda.is_available() else None
    free_gpu()
    return {'ok': True, 'peak_mb': peak, 'frames': [a, b], 'start': s, 'nonempty': nonempty, 'empty': sorted(empty),
            'seed_area': int(seed.sum()), 'method': info['method'], 'message': info['message']}


def fill(req):
    """SAM3 직후 빈 마스크 자동 채우기(이어 붙이기). 클릭 없이 SAM3가 만든 이웃 프레임 마스크를 기준으로 씁니다.

    요청: {"type": "fill", "out": "<새 폴더>", "min_px": 64, "gap": 10, "threshold": 0.5,
           "jobs": [{"cam", "obj", "text", "frames", "areas": [프레임별 픽셀 수, -1=파일 없음],
                     "mask_dir", "other_dir", "color_dir"}]}
    - 앞으로 한 번(이전 프레임 기준), 뒤로 한 번(다음 프레임 기준) 훑으며, 비어 있는(min_px 미만) 프레임마다
      gap 프레임 안의 가장 가까운 마스크(원래 있거나 방금 채운 것)를 기준으로 삼습니다.
    - 이름(text)으로 검출한 것 중, 기준 마스크를 움직임 여유만큼 넓힌 영역과 10% 이상 겹치는 것을 모두 합칩니다
      (두 손이 한 마스크에 있어도 둘 다 채움). 다른 대상(손↔물체) 마스크 안에 절반 이상 들어가는 검출은 뺍니다.
    - 결과는 out/<cam>_<obj>_<frame>.png 로만 씁니다. 실제 저장(수정 이력 포함)은 mask_editor.py apply_fill이 합니다.
    """
    import cv2
    out = req['out']
    os.makedirs(out, exist_ok=True)
    min_px = int(req.get('min_px') or 64)
    gap = int(req.get('gap') or 10)
    thr = float(req.get('threshold') or 0.5)
    jobs = req['jobs']
    total = sum(sum(1 for a in j['areas'] if a < min_px) for j in jobs)
    done, last, summary = 0, 0.0, []

    def progress():
        with open(os.path.join(out, 'progress.json.tmp'), 'w') as fh:
            json.dump({'done': done, 'total': total}, fh)
        os.replace(os.path.join(out, 'progress.json.tmp'), os.path.join(out, 'progress.json'))

    def load(path):
        if not os.path.isfile(path):
            return None
        with Image.open(path) as im:
            return np.asarray(im.convert('L')) > 0

    for job in jobs:
        cam, obj, text, n = int(job['cam']), int(job['obj']), str(job['text']).strip()[:120], int(job['frames'])
        areas = list(job['areas'])
        empty = [f for f in range(n) if areas[f] < min_px]
        stat = {'cam': cam, 'obj': obj, 'empty': len(empty), 'filled': 0, 'no_anchor': 0, 'not_found': 0}
        if not text or not empty:
            summary.append(stat)
            continue
        filled, cache, detections, tried = {}, {}, {}, set()

        def mask_at(g):
            if g in filled:
                return filled[g]
            if areas[g] < min_px:
                return None
            if g not in cache:
                cache[g] = load(os.path.join(job['mask_dir'], f'{g}.png'))
                if len(cache) > 2 * gap + 4:
                    cache.pop(next(iter(cache)))
            return cache.get(g)

        def anchor(f, back):
            for d in range(1, gap + 1):
                g = f - back * d
                if 0 <= g < n:
                    m = mask_at(g)
                    if m is not None and m.any():
                        return g, d, m
            return None

        def detect(f):
            if f not in detections:
                path = os.path.join(job['color_dir'], f'{f}.png')
                found = []
                if os.path.isfile(path):
                    sid = session_for(path)
                    reset(sid)
                    found = [m for _, m, _ in masks_of(add(sid, text=text, output_prob_thresh=thr)) if m.any()]
                detections.clear()  # 메모리 절약: 마지막 프레임 결과만 보관(뒤로 훑을 때 다시 검출될 수 있음)
                detections[f] = found
            return detections[f]

        for back, order in ((1, range(n)), (-1, range(n - 1, -1, -1))):
            for f in order:
                if areas[f] >= min_px or f in filled:
                    continue
                a = anchor(f, back)
                if a is None:
                    continue
                g, d, base = a
                tried.add(f)
                found = detect(f)
                H, W = base.shape
                r = max(3, int(round(0.025 * (W * W + H * H) ** 0.5 * min(d, 4))))
                grown = cv2.dilate(base.astype(np.uint8), cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * r + 1, 2 * r + 1))) > 0
                other = load(os.path.join(job['other_dir'], f'{f}.png'))
                union = np.zeros((H, W), bool)
                for m in found:
                    if m.shape != (H, W):
                        continue
                    area = int(m.sum())
                    if (m & grown).sum() < 0.1 * area:
                        continue
                    if other is not None and (m & other).sum() > 0.5 * area:
                        continue
                    union |= m
                if int(union.sum()) < min_px:
                    continue
                filled[f] = union
                Image.fromarray(union.astype(np.uint8) * 255).save(os.path.join(out, f'{cam}_{obj}_{f}.png'))
                done += 1
                if time.monotonic() - last > 1.5:
                    progress(); last = time.monotonic()
        stat['filled'] = len(filled)
        stat['no_anchor'] = sum(1 for f in empty if f not in tried)
        stat['not_found'] = len(tried) - len(filled)
        summary.append(stat)
        free_gpu(close_sessions=True)
    done = total
    progress()
    peak = int(torch.cuda.max_memory_allocated() / 2**20) if torch.cuda.is_available() else None
    return {'ok': True, 'peak_mb': peak, 'jobs': summary}


def serve():
    PROTO.write(json.dumps({'ready': True}) + '\n'); PROTO.flush()
    for line in sys.stdin:
        if not line.strip():
            continue
        try:
            with torch.inference_mode():
                req = json.loads(line)
                kind = req.get('type')
                resp = track(req) if kind == 'track' else fill(req) if kind == 'fill' else segment(req)
        except Exception as e:
            traceback.print_exc(file=sys.stderr)
            resp = {'ok': False, 'error': str(e)}
        if torch.cuda.is_available():
            torch.cuda.empty_cache()
        PROTO.write(json.dumps(resp) + '\n'); PROTO.flush()


if __name__ == '__main__':
    serve()
