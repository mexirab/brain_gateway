#!/bin/sh
# /usr/local/libexec/comfyui-gpu1-free on Helios: comfyui.service's ExecCondition (run as root,
# outside the unit's sandbox). Exit 0 = GPU1 (the RTX PRO 5000) is free for ComfyUI; exit 1 = skip
# the start (systemd marks the unit skipped, not failed). Fails closed: GPU1 counts as taken unless
#   - the brain unit is loaded, has DevicePolicy=closed and no /dev/nvidia1 in DeviceAllow (drop-ins
#     included: systemd reports the merged unit), and
#   - no other GPU1 tenant is enabled or running (qwen-tts = the 27B rollback's voice, voxcpm-tts =
#     the old Helios voice, vllm-primary = the oldest brain rollback, which has no device lock).
# Install: step 7 in the header of tts/comfyui-helios.service.
brain=llama-server-primary.service
[ "$(systemctl show -P LoadState "$brain")" = loaded ] || exit 1
[ "$(systemctl show -P DevicePolicy "$brain")" = closed ] || exit 1
if systemctl show -P DeviceAllow "$brain" | grep -q nvidia1; then
    exit 1
fi
for tenant in qwen-tts voxcpm-tts vllm-primary; do
    if systemctl -q is-enabled "$tenant.service" || systemctl -q is-active "$tenant.service"; then
        exit 1
    fi
done
exit 0
