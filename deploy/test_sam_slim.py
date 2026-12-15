"""본 SAM3 메모리 절약(sam_slim.py) 단위 시험. GPU·체크포인트 없이 돌아갑니다(torch와 sam3가 있는 sam-env 필요).

  sam-env/bin/python deploy/test_sam_slim.py
"""
import importlib.util, os, sys, unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'worker/app/dags'))
import sam_slim

HAVE = all(importlib.util.find_spec(m) for m in ('torch', 'sam3'))


@unittest.skipUnless(HAVE, 'torch/sam3 없음(sam-env에서 실행)')
class SlimTests(unittest.TestCase):
    def model(self):
        import torch
        from torch import nn
        from sam3.model.decoder import TransformerDecoderLayer

        class Layer(TransformerDecoderLayer):
            def __init__(self):
                nn.Module.__init__(self)
                self.linear1, self.linear2 = nn.Linear(4, 4), nn.Linear(4, 4)
                self.attn, self.norm = nn.MultiheadAttention(4, 2), nn.LayerNorm(4)

        class Text(nn.Module):
            def __init__(self):
                super().__init__()
                self.fc, self.calls = nn.Linear(4, 4), 0

        m = nn.Module()
        m.device = torch.device('cpu')
        m.layer, m.conv = Layer(), nn.Conv2d(1, 1, 1)
        m.tracker = nn.Module()
        m.tracker.maskmem_backbone = nn.Sequential(nn.Conv2d(1, 1, 1), nn.Linear(4, 4))
        m.detector = nn.Module()
        m.detector.backbone = b = nn.Module()
        b.language_backbone = Text()

        def forward_text(captions, input_boxes=None, additional_text=None, device='cuda'):
            b.language_backbone.calls += 1
            return {'language_features': list(captions)}
        b.forward_text = forward_text
        return m

    def test_dtypes(self):
        import torch
        m = self.model()
        self.assertGreater(sam_slim.slim(m), 0)
        half, full = torch.bfloat16, torch.float32
        self.assertEqual(m.conv.weight.dtype, half)
        self.assertEqual(m.layer.attn.in_proj_weight.dtype, half)
        self.assertEqual(m.layer.attn.in_proj_bias.dtype, half)
        self.assertEqual(m.detector.backbone.language_backbone.fc.weight.dtype, half)
        for p in (*m.layer.linear1.parameters(), *m.layer.linear2.parameters(), *m.layer.norm.parameters(),
                  *m.tracker.maskmem_backbone.parameters()):
            self.assertEqual(p.dtype, full)
        self.assertEqual(sam_slim.slim(m), 0)   # 다시 불러도 바뀌지 않음

    def test_text_reused_and_not_shared(self):
        m = self.model()
        sam_slim.park_text_encoder(m)
        b = m.detector.backbone
        first = b.forward_text(['hand'], device='cpu')
        first['language_features'] = 'changed'   # 받은 쪽이 항목을 바꿔도 저장된 결과는 그대로
        self.assertEqual(b.forward_text(['hand'])['language_features'], ['hand'])
        self.assertEqual(b.language_backbone.calls, 1)
        b.forward_text(['cloth'])
        b.forward_text(['hand'], additional_text=['x'])   # 덧붙인 텍스트가 있으면 재사용하지 않음
        self.assertEqual(b.language_backbone.calls, 3)

    def test_install_once_and_switch(self):
        import sam3.model_builder as builder
        stock = lambda **kw: SimpleNamespace(**kw)
        with patch.object(builder, 'build_sam3_predictor', stock), patch.object(sam_slim, 'apply', lambda p: ('slim', p)):
            with patch.dict(os.environ, {'KAIST_SAM_SLIM': '0'}):
                sam_slim.install()
                self.assertIs(builder.build_sam3_predictor, stock)
            with patch.dict(os.environ):
                os.environ.pop('KAIST_SAM_SLIM', None)   # 설정이 없으면 새 버전
                sam_slim.install()
                wrapped = builder.build_sam3_predictor
                sam_slim.install()
                self.assertIs(builder.build_sam3_predictor, wrapped)
                self.assertEqual(wrapped(version='sam3.1')[0], 'slim')
                self.assertEqual(wrapped(version='sam3').version, 'sam3')   # 다른 모델은 그대로


if __name__ == '__main__':
    unittest.main()
