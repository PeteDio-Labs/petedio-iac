#!/usr/bin/env bash
# Writes nvidia_smi_* textfile metrics for node-exporter. Managed by Ansible: roles/nvidia-gpu-metrics.
#
# A failed read exits non-zero and writes nothing new, so the old file ages instead of showing stale numbers
# as fresh: nvidia_smi_last_ok_timestamp_seconds is written only on success, and the alert rule watches it.
set -euo pipefail

out="${NVIDIA_GPU_METRICS_OUT:?NVIDIA_GPU_METRICS_OUT is not set}"
tmp="$(mktemp "${out}.XXXXXX")"
trap 'rm -f "$tmp"' EXIT

rows="$(nvidia-smi --query-gpu=index,name,uuid,temperature.gpu,memory.used,memory.total,power.draw,utilization.gpu --format=csv,noheader,nounits)"
if [ -z "$rows" ]; then
  echo "nvidia-smi listed no GPUs" >&2
  exit 1
fi

{
  echo '# HELP nvidia_smi_temperature_gpu GPU temperature in degrees Celsius.'
  echo '# TYPE nvidia_smi_temperature_gpu gauge'
  echo '# HELP nvidia_smi_memory_used_bytes GPU memory in use.'
  echo '# TYPE nvidia_smi_memory_used_bytes gauge'
  echo '# HELP nvidia_smi_memory_total_bytes GPU memory installed.'
  echo '# TYPE nvidia_smi_memory_total_bytes gauge'
  echo '# HELP nvidia_smi_power_draw_watts GPU power draw.'
  echo '# TYPE nvidia_smi_power_draw_watts gauge'
  echo '# HELP nvidia_smi_utilization_gpu_ratio GPU utilization, 0 to 1.'
  echo '# TYPE nvidia_smi_utilization_gpu_ratio gauge'
  n=0
  while IFS=, read -r idx name uuid temp used total power util; do
    idx="${idx// /}"; uuid="${uuid// /}"; name="${name#"${name%%[![:space:]]*}"}"
    name="${name//\"/}"
    l="{index=\"${idx}\",name=\"${name}\",uuid=\"${uuid}\"}"
    num() { local v="${1// /}"; [[ "$v" =~ ^[0-9]+(\.[0-9]+)?$ ]] && echo "$v" || echo NaN; }
    echo "nvidia_smi_temperature_gpu${l} $(num "$temp")"
    mu="$(num "$used")"; mt="$(num "$total")"
    echo "nvidia_smi_memory_used_bytes${l} $([ "$mu" = NaN ] && echo NaN || awk -v v="$mu" 'BEGIN{printf "%.0f", v*1048576}')"
    echo "nvidia_smi_memory_total_bytes${l} $([ "$mt" = NaN ] && echo NaN || awk -v v="$mt" 'BEGIN{printf "%.0f", v*1048576}')"
    echo "nvidia_smi_power_draw_watts${l} $(num "$power")"
    uu="$(num "$util")"
    echo "nvidia_smi_utilization_gpu_ratio${l} $([ "$uu" = NaN ] && echo NaN || awk -v v="$uu" 'BEGIN{printf "%.2f", v/100}')"
    n=$((n + 1))
  done <<< "$rows"
  echo '# HELP nvidia_smi_gpus The number of GPUs this run read.'
  echo '# TYPE nvidia_smi_gpus gauge'
  echo "nvidia_smi_gpus ${n}"
  echo '# HELP nvidia_smi_last_ok_timestamp_seconds Unix time of the last good read.'
  echo '# TYPE nvidia_smi_last_ok_timestamp_seconds gauge'
  echo "nvidia_smi_last_ok_timestamp_seconds $(date +%s)"
} > "$tmp"

chmod 0644 "$tmp"
mv "$tmp" "$out"
trap - EXIT
echo "nvidia-gpu-metrics: wrote ${n} GPUs to ${out}"
