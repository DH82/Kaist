"""본 SAM3(SAM3.1 predictor)의 GPU 메모리를 줄입니다. 계산 방식과 마스크는 그대로 두는 것이 목표입니다.

왜: predictor는 bf16 autocast로 계산하는데 가중치는 32비트로 GPU에 있고, autocast가 만든 16비트 사본도 계속 남아
가중치가 두 벌이 됩니다. slim()은 autocast가 어차피 16비트로 바꿔 쓰는 가중치(Linear·Conv·MultiheadAttention)를
처음부터 16비트로 둡니다. 텍스트 인코더는 새 이름이 나올 때만 GPU에 올리고, 같은 이름의 결과는 재사용합니다.
마법봉(worker/sam_wand_server.py)의 절약 모드와 같은 방법입니다.

사용: 모델을 만들기 전에 install()을 한 번 부릅니다. 이후 sam3.model_builder.build_sam3_predictor가 만드는 SAM3.1 모델에
적용됩니다. sha가 고정된 추적기 파일은 고치지 않습니다. KAIST_SAM_SLIM=0이면 아무것도 바꾸지
않습니다(이전 버전. Worker runner.py가 실행 설정의 'SAM3 버전'에 따라 넣음).
"""
import gc
import os

MAX_TEXTS = 32  # 재사용할 텍스트 특징 수(하나에 1MB 미만)


def enabled():
    return os.environ.get('KAIST_SAM_SLIM', '1') != '0'


def slim(model):
    """autocast(bf16)가 16비트로 바꿔 쓰는 가중치를 처음부터 16비트로 둡니다. 바꾼 가중치 수를 돌려줍니다.

    32비트로 남기는 것:
    - TransformerDecoderLayer의 linear1·linear2: SAM3가 autocast를 끄고 계산합니다.
    - tracker.maskmem_backbone(추적 메모리 인코더): 16비트로 바꾸면 추적 마스크가 프레임마다 몇 픽셀씩 달라집니다.
    - 정규화 층: autocast가 32비트로 계산합니다(아래 대상 종류에 들어가지 않음).
    """
    import torch
    from torch import nn
    from sam3.model.decoder import TransformerDecoderLayer
    full = {id(m) for d in model.modules() if isinstance(d, TransformerDecoderLayer) for m in (d.linear1, d.linear2)}
    full |= {id(m) for m in model.tracker.maskmem_backbone.modules()}
    changed = 0
    for m in model.modules():
        if id(m) in full:
            continue
        names = (('weight', 'bias') if isinstance(m, (nn.Linear, nn.modules.conv._ConvNd)) else
                 ('in_proj_weight', 'in_proj_bias') if isinstance(m, nn.MultiheadAttention) else ())
        for name in names:
            p = getattr(m, name, None)
            if p is not None and p.dtype == torch.float32:
                p.data = p.data.to(torch.bfloat16)
                changed += 1
    return changed


def park_text_encoder(model):
    """텍스트 인코더를 CPU에 두고 새 이름이 나올 때만 GPU에 올립니다. 같은 이름의 결과는 재사용합니다."""
    backbone = model.detector.backbone
    encoder, forward, texts = backbone.language_backbone, backbone.forward_text, {}

    def forward_text(captions, input_boxes=None, additional_text=None, device='cuda'):
        key = tuple(captions) if input_boxes is None and additional_text is None else None
        if key is None or key not in texts:
            encoder.to(model.device)
            try:
                out = forward(captions, input_boxes=input_boxes, additional_text=additional_text, device=device)
            finally:
                encoder.to('cpu')
            if key is None:
                return out
            while len(texts) >= MAX_TEXTS:
                texts.pop(next(iter(texts)))
            texts[key] = out
        return dict(texts[key])

    backbone.forward_text = forward_text
    encoder.to('cpu')


def apply(predictor):
    """만들어진 predictor에 절약 설정을 적용하고 남은 GPU 캐시를 돌려줍니다."""
    import torch
    model = predictor.model
    changed = slim(model)
    park_text_encoder(model)
    torch.clear_autocast_cache()
    gc.collect()
    torch.cuda.empty_cache()
    print(f'[SAM3 메모리 절약] 가중치 {changed}개를 16비트로 두고 텍스트 인코더는 쓸 때만 GPU에 올립니다 '
          f'(모델 {torch.cuda.memory_allocated() / 2 ** 30:.1f} GB)', flush=True)
    return predictor


def install():
    """build_sam3_predictor가 만드는 SAM3.1 모델에 apply()를 적용합니다(여러 번 불러도 한 번만)."""
    if not enabled():
        return
    import sam3.model_builder as builder
    original = builder.build_sam3_predictor
    if getattr(original, '_kaist_slim', False):
        return

    def build(*args, **kwargs):
        predictor = original(*args, **kwargs)
        return apply(predictor) if kwargs.get('version', 'sam3.1') == 'sam3.1' else predictor
    build._kaist_slim = True
    builder.build_sam3_predictor = build
