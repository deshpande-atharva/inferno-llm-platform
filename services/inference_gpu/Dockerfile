# GPU variant of services/inference (Phase 6, the "smart" pool on AWS).
# Same llama.cpp build as the CPU image (b12973), CUDA 12.8 runtime. Measured on
# AWS (2026-12-13): the ECS Managed Instances host driver is 580.178.04 (CUDA
# 13.0 capable), which runs this CUDA 12 build. It cannot run on our laptops
# (no NVIDIA GPU): build-checked locally, run only on the GPU capacity provider
# (cdk -c gpu_enabled=true).
FROM --platform=linux/amd64 ghcr.io/ggml-org/llama.cpp:server-cuda12-b12973
# The entrypoint's warm-up makes the driver JIT-compile the CUDA kernels for
# this GPU (120 MB for the T4 / 9B in the smoke test) into ~/.nv/ComputeCache;
# the real server then reuses them. Make sure the cache can hold them all.
ENV CUDA_CACHE_MAXSIZE=1073741824
COPY entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh
ENTRYPOINT ["/entrypoint.sh"]
