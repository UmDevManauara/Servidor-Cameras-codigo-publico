#!/usr/bin/env bash
set -euo pipefail

DS_DIR="${DS_DIR:-/opt/nvidia/deepstream/deepstream}"
APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

if [[ ! -d "$DS_DIR" ]]; then
  echo "DeepStream nao encontrado em $DS_DIR. Rode dentro do container DeepStream." >&2
  exit 1
fi

CFLAGS="$(pkg-config --cflags gstreamer-1.0 gstreamer-base-1.0 glib-2.0)"
LIBS="$(pkg-config --libs gstreamer-1.0 gstreamer-base-1.0 glib-2.0)"

gcc \
  "$APP_DIR/gstyoumotiongate.c" \
  -o "$APP_DIR/libgstyoumotiongate.so" \
  -fPIC -shared -O2 -Wall -Wextra \
  -I"$DS_DIR/sources/includes" \
  $CFLAGS \
  $LIBS \
  -L"$DS_DIR/lib" \
  -lnvdsgst_meta -lnvds_meta -lm \
  -Wl,-rpath,"$DS_DIR/lib"

g++ \
  "$APP_DIR/yolo11_person_parser.cpp" \
  -o "$APP_DIR/libnvds_yolo11_person_parser.so" \
  -fPIC -shared -O2 -Wall -Wextra \
  -I"$DS_DIR/sources/includes" \
  -I/usr/local/cuda/include \
  -L"$DS_DIR/lib" \
  -Wl,-rpath,"$DS_DIR/lib"

gcc \
  "$APP_DIR/run_motion_gate_3cams.c" \
  -o "$APP_DIR/run_motion_gate_3cams" \
  -O2 -Wall -Wextra \
  $CFLAGS \
  $LIBS

gcc \
  "$APP_DIR/run_motion_person_3cams.c" \
  -o "$APP_DIR/run_motion_person_3cams" \
  -O2 -Wall -Wextra \
  $CFLAGS \
  $LIBS

echo "Build OK:"
echo "  $APP_DIR/libgstyoumotiongate.so"
echo "  $APP_DIR/libnvds_yolo11_person_parser.so"
echo "  $APP_DIR/run_motion_gate_3cams"
echo "  $APP_DIR/run_motion_person_3cams"
