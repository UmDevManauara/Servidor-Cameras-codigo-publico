#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ONNX="$ROOT/triton_dynamic/yolo11n_dynamic_raw_input.onnx"
MODEL_DIR="$ROOT/triton_dynamic/model_repository/yolo11_person_dynamic/1"
ENGINE="${ENGINE:-$MODEL_DIR/model.plan}"

mkdir -p "$MODEL_DIR"

trtexec \
  --onnx="$ONNX" \
  --saveEngine="$ENGINE" \
  --fp16 \
  --minShapes=images:1x3x640x640 \
  --optShapes=images:8x3x640x640 \
  --maxShapes=images:16x3x640x640 \
  --builderOptimizationLevel=5 \
  --memPoolSize=workspace:2048 \
  --skipInference

echo "Engine dinamico criado: $ENGINE"
