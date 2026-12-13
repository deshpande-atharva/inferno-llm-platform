# GPU variant of services/inference (Phase 6, the "smart" pool on AWS).
# Same llama.cpp build as the CPU image (b12973), CUDA 12 runtime: the ECS
# GPU-optimized AMI's NVIDIA driver runs CUDA 12 (the cuda13 images need a
# 580+ driver). It cannot run on our laptops (no NVIDIA GPU): build-checked
# locally, run only on the GPU capacity provider (cdk -c gpu_enabled=true).
FROM --platform=linux/amd64 ghcr.io/ggml-org/llama.cpp:server-cuda12-b12973
COPY entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh
ENTRYPOINT ["/entrypoint.sh"]
