"""Перевод SAMP-Net в Core ML. Входы: снимок 224x224 в долях единицы и карта заметности. Выход: балл от 1 до 5.

Нужен один раз, приложению не требуется. Порядок:
  git clone https://github.com/bcmi/Image-Composition-Assessment-Dataset-CADB repo
  git -C repo checkout b8f80be379d4a4caf9d045db3187cb60bcaca583
  скачать samp_net.pth (183 МБ) по ссылке из repo/README.md
  /usr/bin/python3 -m venv venv
  venv/bin/pip install torch==2.7.0 torchvision==0.22.0 coremltools==9.0 einops
  venv/bin/python convert_composition.py repo samp_net.pth models
"""
import hashlib, sys, types, shutil
import numpy as np, torch, coremltools as ct
repo, weights, target = sys.argv[1:4]
WEIGHTS_SHA256 = 'd3d02f36967734fd6f0d2770380a04b777b5cd800a9ba68d4ccc9656f6fef603'
if hashlib.sha256(open(weights, 'rb').read()).hexdigest() != WEIGHTS_SHA256:
    raise SystemExit('Контрольная сумма весов не совпала, файл не использован')
sys.path.append(repo + '/SAMPNet')
class Cfg:
    score_level = 5; resnet_layers = 18; dropout = 0.5; pool_dropout = 0.5; pattern_list = list(range(1, 9)); pattern_fuse = 'sum'
    use_weighted_loss = use_attribute = use_channel_attention = use_saliency = use_multipattern = use_pattern_weight = True
    num_attributes = 6
sys.modules['config'] = types.SimpleNamespace(Config=Cfg)
import samp_module
import torch.nn.functional as RealF

def adaptive_max_pool1d(x, output_size):
    """То же, что в torch, но с постоянными индексами окон: обычный вариант не переводится в Core ML."""
    n, out = int(x.shape[-1]), int(output_size)
    windows = [(i * n // out, -(-(i + 1) * n // out)) for i in range(out)]
    width = max(e - s for s, e in windows)
    index = torch.tensor([[min(s + k, e - 1) for k in range(width)] for s, e in windows])
    return x.index_select(-1, index.flatten()).reshape(int(x.shape[0]), int(x.shape[1]), out, width).amax(dim=-1)

class Shim:
    def __getattr__(self, name):
        return adaptive_max_pool1d if name == 'adaptive_max_pool1d' else getattr(RealF, name)

from samp_net import SAMPNet
net = SAMPNet(Cfg(), pretrained=False)
net.load_state_dict(torch.load(weights, map_location='cpu', weights_only=True), strict=True)

class Scorer(torch.nn.Module):
    def __init__(self, net):
        super().__init__(); self.net = net
        self.register_buffer('mean', torch.tensor([0.485, 0.456, 0.406]).view(1, 3, 1, 1))
        self.register_buffer('std', torch.tensor([0.229, 0.224, 0.225]).view(1, 3, 1, 1))
    def forward(self, image, saliency):
        dist = self.net((image - self.mean) / self.std, saliency)[2]
        return (dist * torch.arange(1, 6, dtype=torch.float32)).sum(dim=1)

model = Scorer(net).eval()
torch.manual_seed(0)
sample = (torch.rand(1, 3, 224, 224), torch.rand(1, 1, 224, 224))
checks = [(torch.rand(1, 3, 224, 224), torch.rand(1, 1, 224, 224)) for _ in range(20)]
with torch.no_grad(): original = [float(model(a, b)[0]) for a, b in checks]
def constant(t):
    return torch.tensor(t.tolist(), dtype=torch.long)

class TorchShim:
    """Индексы и маски в узорах зависят только от размеров, поэтому при переводе записываются постоянными."""
    def __getattr__(self, name):
        if name in ('triu_indices', 'tril_indices'):
            real = getattr(torch, name)
            return lambda row, col, offset=0, **kw: constant(real(int(row), int(col), offset=int(offset)))
        if name == 'where':
            return lambda *args: tuple(constant(t) for t in torch.where(*args)) if len(args) == 1 else torch.where(*args)
        return getattr(torch, name)

samp_module.F = Shim()
samp_module.torch = TorchShim()
with torch.no_grad(): patched = [float(model(a, b)[0]) for a, b in checks]
print('замена пулинга: макс. расхождение', max(abs(x - y) for x, y in zip(original, patched)))
traced = torch.jit.trace(model, sample, check_trace=False)
ml = ct.convert(traced, inputs=[ct.TensorType(name='image', shape=sample[0].shape), ct.TensorType(name='saliency', shape=sample[1].shape)],
                outputs=[ct.TensorType(name='score')], convert_to='mlprogram', compute_precision=ct.precision.FLOAT16,
                minimum_deployment_target=ct.target.macOS13)
ml.short_description = 'SAMP-Net: оценка композиции от 1 до 5. Zhang, Niu, Zhang, BMVC 2021, лицензия MIT'
compiled = ml.get_compiled_model_path()
shutil.rmtree(target + '/composition.mlmodelc', ignore_errors=True)
shutil.copytree(compiled, target + '/composition.mlmodelc')
diff = []
for (x, y), want in zip(checks, original):
    got = float(ml.predict({'image': x.numpy(), 'saliency': y.numpy()})['score'][0])
    diff.append(abs(want - got))
print('сверка Core ML с кодом авторов на случайных входах: макс. расхождение', round(max(diff), 4))
