"""Phase 6: services/inference_gpu stays the CPU image + GPU offload, same llama.cpp build."""

import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CPU, GPU = ROOT / "services/inference", ROOT / "services/inference_gpu"


def code_lines(path: Path) -> list[str]:
    """Entrypoint lines without comments and without the GPU-only lines."""
    out = []
    for line in path.read_text().splitlines():
        # The startup log line gains one field on GPU; strip it, then drop GPU-only lines.
        line = re.sub(r',\\"n_gpu_layers\\":\$\{LLAMA_N_GPU_LAYERS\}', "", line)
        line = re.sub(r"\s+# GPU$", "", line)
        if line.lstrip().startswith("#") or re.search(r"gpu", line, re.IGNORECASE):
            continue
        out.append(line)
    return out


def from_line(dockerfile: Path) -> str:
    return next(line for line in dockerfile.read_text().splitlines() if line.startswith("FROM"))


def test_entrypoints_differ_only_in_gpu_lines():
    assert code_lines(CPU / "entrypoint.sh") == code_lines(GPU / "entrypoint.sh")
    gpu = (GPU / "entrypoint.sh").read_text()
    assert '--n-gpu-layers "${LLAMA_N_GPU_LAYERS}"' in gpu
    assert 'LLAMA_N_GPU_LAYERS="${LLAMA_N_GPU_LAYERS:-99}"' in gpu


def test_gpu_image_is_the_cpu_build_with_cuda12():
    cpu, gpu = from_line(CPU / "Dockerfile"), from_line(GPU / "Dockerfile")
    assert gpu.startswith("FROM --platform=linux/amd64 ")
    build = re.search(r":server-(b\d+)$", cpu).group(1)
    assert gpu.endswith("ghcr.io/ggml-org/llama.cpp:server-cuda12-" + build)


def test_entrypoint_is_valid_sh():
    subprocess.run(["sh", "-n", str(GPU / "entrypoint.sh")], check=True)
