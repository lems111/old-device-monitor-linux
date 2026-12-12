# Frontend: local-AI homelab

Status: collector implemented and measured ([numbers](../../docs/measurements/2026-11-27-collector.md)). Installed on the server as a systemd user service by `scripts/install_collector.py ai-homelab`.

## Run

```sh
cp frontends/ai-homelab/config.example.json local/ai-homelab.json   # fill in placeholders
python3 frontends/ai-homelab/collector.py --config local/ai-homelab.json --once   # print one frame
python3 frontends/ai-homelab/collector.py --config local/ai-homelab.json          # serve GET /frame
python3 -m unittest discover -s frontends/ai-homelab
```

It uses the Python 3 stdlib only and serves the [frame protocol](../../docs/frame-protocol.md).

## Screen

- LLM: whether the proxy is up, whether the model is asleep, ready, or busy, the model alias, and active and queued requests.
- Each GPU: its owner, VRAM, busy history, temperature, and power. A card in runtime suspend is shown as asleep, and its counters are not read so the card is not woken.
- Host: load, RAM, swap, and space on the model volume.

## Sources

- GPU: `amdgpu` sysfs, matched by PCI address, so the frame stays stable when card numbers change between boots. When `gpu_busy_percent` fails, the card's SMU is faulted. The card is then shown as `sensor fault`, and sensor reads are retried every 5 minutes, because each failed read logs a kernel error.
- LLM: the front proxy's `/health` (no auth), plus its `/threadline/status` and `/v1/models` (bearer token read from `key_file`). Status reports sleep state without waking the model.
- Host: `/proc/meminfo`, `/proc/loadavg`, `statvfs`.

## Gaps

- Tokens/s is not shown. The proxy answers `501` for `/metrics`, and the backend's port is not exposed. Adding it needs either a metrics passthrough in the proxy or access to the backend.
