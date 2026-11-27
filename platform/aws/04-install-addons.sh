#!/usr/bin/env bash
# [AWS, untested] Installs the NVIDIA device plugin (EKS AMIs do not ship it). Cost: $0.
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
. "$HERE/env.sh"
kubectl apply -f "$HERE/../k8s/02-nvidia-device-plugin.yaml"
kubectl -n kube-system rollout status ds/nvidia-device-plugin-daemonset --timeout=120s || true
kubectl get ds -n kube-system nvidia-device-plugin-daemonset
echo "With the GPU group at 0 nodes the DaemonSet shows DESIRED 0. That is correct."
