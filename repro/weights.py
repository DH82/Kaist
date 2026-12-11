"""Resolve independently located model assets without copying them into the repo."""
from pathlib import Path

# key, Compose variable, path relative to a legacy workspace, description
ASSETS = [
    ('hf-hub', 'WEIGHT_HF_HUB', 'hf-cache/hub', 'SAM3.1 / TRELLIS / DINOv2 Hugging Face hub cache'),
    ('torch-hub', 'WEIGHT_TORCH_HUB', 'runtime-cache/torch/hub', 'CoTracker checkpoint and DINOv2 torch hub cache'),
    ('vitdet', 'WEIGHT_VITDET', 'runtime-cache/iopath', 'ViTDet iopath cache'),
    ('mano', 'WEIGHT_MANO', 'kaist-full/PhysTwin/Mono/data_process/Hamba/_DATA/data/mano', 'MANO_LEFT.pkl and MANO_RIGHT.pkl directory'),
    ('mano-mean', 'WEIGHT_MANO_MEAN', 'kaist-full/PhysTwin/Mono/data_process/Hamba/_DATA/data/mano_mean_params.npz', 'mano_mean_params.npz file'),
    ('vitpose', 'WEIGHT_VITPOSE', 'kaist-full/PhysTwin/Mono/data_process/Hamba/_DATA/vitpose_ckpts', 'ViTPose checkpoint directory'),
    ('hamba', 'WEIGHT_HAMBA', 'kaist-full/PhysTwin/Mono/data_process/Hamba/ckpts/hamba/checkpoints', 'directory containing hamba.ckpt'),
    ('superglue', 'WEIGHT_SUPERGLUE', 'kaist-full/PhysTwin/data_process/models/weights', 'SuperPoint / SuperGlue weights directory'),
    ('mano-faces', 'WEIGHT_MANO_FACES', 'kaist-full/PhysTwin/data/mano_faces.pkl', 'mano_faces.pkl file'),
    ('mano-faces-mono', 'WEIGHT_MANO_FACES_MONO', 'kaist-full/PhysTwin/Mono/data/mano_faces.pkl', 'Mono mano_faces.pkl file (normally same as mano-faces)'),
    ('handquery', 'WEIGHT_HANDQUERY', 'handquery/checkpoints', 'directory containing handquery_vitb.pt (HandQuery hand fit)'),
]

# (gpu/env/weights.txt에는 넣지 않습니다: 그 파일이 바뀌면 Python 환경 3개를 처음부터 다시 빌드합니다. 코드가 마운트 위치에서 직접 읽습니다.)
# 나중에 추가된 weight: 이 PC에 없으면 NAS <저장소>/Weight/<상대경로>에서 받아 둡니다(업데이트만으로 다른 PC에도 반영되도록).
# key -> {파일 이름: (크기, sha256)}
NAS_FETCH = {
    'handquery': {'handquery_vitb.pt': (631871563, '3180962d6c794ae8a44ee481f3b49419a991b42802272312d29a21f00509df81')},
}


def _sha256(path):
    import hashlib
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(1 << 20), b''):
            h.update(chunk)
    return h.hexdigest()


def fetch_missing(root, values, nas, fallback, log=print):
    """NAS_FETCH의 weight가 이 PC에 없으면 NAS Weight 폴더에서 복사하고 sha256을 확인합니다.
    위치: 저장된 WEIGHT_* 값 → weight 폴더(root)/<상대경로> → fallback/<상대경로>. root 밖에 둔 경우만 {변수: 경로}를 돌려줍니다.
    NAS에 파일이 없으면 아무것도 하지 않습니다(뒤따르는 resolve_weights가 빠진 weight를 알려 줍니다)."""
    import os
    import shutil
    added = {}
    for key, variable, relative, _ in ASSETS:
        files = NAS_FETCH.get(key)
        if not files:
            continue
        saved = values.get(variable)
        target = Path(saved).expanduser() if saved else (Path(root) / relative if root is not None else Path(fallback) / relative)
        source = Path(nas) / 'Weight' / relative
        for name, (size, sha) in files.items():
            dst = target / name
            if dst.is_file() and dst.stat().st_size == size:
                continue
            src = source / name
            if not src.is_file():
                log(f'weight {key}: {dst} 없음, NAS에도 없음({src})')
                continue
            log(f'weight {key}: NAS에서 받는 중 {src} → {dst} ({size / 1e6:.0f} MB)')
            target.mkdir(parents=True, exist_ok=True)
            tmp = target / f'.{name}.{os.getpid()}.part'
            try:
                shutil.copyfile(src, tmp)
                if _sha256(tmp) != sha:
                    raise ValueError(f'weight {key}: NAS 파일의 sha256이 다릅니다: {src}')
                tmp.replace(dst)
            finally:
                if tmp.exists():
                    tmp.unlink()
        if not saved and root is None and target.is_dir():
            added[variable] = str(target.resolve())
    return added


def resolve_weights(root, values, overrides=(), interactive=False):
    supplied = {}
    keys = {item[0] for item in ASSETS}
    for item in overrides:
        key, separator, value = item.partition('=')
        if not separator or key not in keys or not value:
            raise ValueError('--weight expects NAME=PATH. Names: ' + ', '.join(sorted(keys)))
        supplied[key] = value
    resolved, missing = {}, []
    for key, variable, relative, description in ASSETS:
        value = supplied.get(key) or values.get(variable)
        if key == 'mano-faces-mono' and not value:
            value = supplied.get('mano-faces') or (resolved.get('WEIGHT_MANO_FACES') if root is None else None)
        if not value and root is not None:
            value = str(root / relative)
        path = Path(value).expanduser().resolve() if value else None
        if (path is None or not path.exists()) and interactive:
            answer = input(f'{key} — {description}\n경로: ').strip()
            path = Path(answer).expanduser().resolve() if answer else None
        is_file = relative.endswith(('.pkl', '.npz'))
        if path is None or not (path.is_file() if is_file else path.is_dir()):
            missing.append(f'{key}: {description}')
        else:
            resolved[variable] = str(path)
    if missing:
        raise ValueError('Missing weights. Set --weights ROOT or --weight NAME=PATH:\n' + '\n'.join(missing))
    return resolved
