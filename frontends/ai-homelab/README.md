# Frontend: local-AI homelab

Status: design.

## First screen

- Each GPU: utilization, VRAM used/total, temperature, power.
- LLM server: up/down, loaded model, tokens/s, active requests.
- GPU ownership: which service holds each GPU.
- Host: CPU load, RAM and swap, free space on the model storage volume.

## Sources

- GPU: Linux `amdgpu` sysfs (`gpu_busy_percent`, `mem_info_vram_*`, hwmon).
- LLM server: the llama.cpp backend's `/metrics` and `/slots` endpoints. The front proxy requires authentication, so the collector needs either a token or direct access to the backend.
- Host: `/proc` and `statvfs`.
