"""Run the vision model from LM Studio on 127.0.0.1 only."""
import json, os, re, subprocess, time, urllib.request
from contextlib import contextmanager
from pathlib import Path


MODELS_DIR = Path(os.environ.get("PHOTOTRIAGE_MODELS", Path(__file__).parent / "models")) / "4B"
BASE_URL = "https://huggingface.co/lmstudio-community/Qwen3.5-4B-GGUF/resolve/main"
WEIGHTS, PROJECTOR = "Qwen3.5-4B-Q4_K_M.gguf", "mmproj-Qwen3.5-4B-BF16.gguf"
DEFAULT_CTX = 4096
BUNDLED = Path(__file__).parent / "bin" / "llama-server"
LLAMA_SERVER = str(BUNDLED) if BUNDLED.exists() else "llama-server"


def model_files(progress=False):
    """Файлы модели по умолчанию. При первом запуске скачиваются, 3,4 ГБ. Обрыв не теряет скачанное."""
    MODELS_DIR.mkdir(parents=True, exist_ok=True)
    for name in (WEIGHTS, PROJECTOR):
        target = MODELS_DIR / name
        if target.exists():
            continue
        part = target.with_name(name + ".part")
        result = subprocess.run(["curl", "--progress-bar" if progress else "-sS", "-fL", "-C", "-", "--connect-timeout", "20", "--speed-limit", "100000", "--speed-time", "45",
                                 "--retry", "6", "--retry-all-errors", "--retry-delay", "3", "-o", str(part), f"{BASE_URL}/{name}"])
        if result.returncode != 0:
            raise SystemExit(f"Не удалось скачать модель {name}, проверьте интернет и запустите снова")
        part.rename(target)
    return str(MODELS_DIR / WEIGHTS), str(MODELS_DIR / PROJECTOR)


@contextmanager
def local_server(port, ctx=DEFAULT_CTX):
    weights, projector = model_files()
    server = subprocess.Popen([LLAMA_SERVER, "-m", weights, "--mmproj", projector, "--host", "127.0.0.1", "--port", str(port),
                               "-c", str(ctx), "-np", "1", "-ngl", "99", "--jinja", "--no-webui", "--log-disable"],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(300):
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=2) as resp:
                    if resp.status == 200:
                        break
            except OSError:
                time.sleep(1)
            if server.poll() is not None:
                raise SystemExit(f"Сервер модели завершился с кодом {server.returncode}")
        else:
            raise SystemExit("Сервер модели не запустился")
        yield
    finally:
        server.terminate()
        server.wait(timeout=30)


def chat(port, payload):
    req = urllib.request.Request(f"http://127.0.0.1:{port}/v1/chat/completions", json.dumps(payload).encode(), {"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=600) as resp:
        data = json.load(resp)
    return json.loads(re.sub(r"^.*</think>", "", data["choices"][0]["message"]["content"], flags=re.S))
