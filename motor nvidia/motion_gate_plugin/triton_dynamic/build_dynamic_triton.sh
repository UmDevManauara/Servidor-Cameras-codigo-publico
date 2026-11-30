#!/usr/bin/env bash
set -euo pipefail

DS_DIR="${DS_DIR:-/opt/nvidia/deepstream/deepstream}"
APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PARENT_DIR="$(cd "$APP_DIR/.." && pwd)"

if [[ ! -d "$DS_DIR" ]]; then
  echo "DeepStream nao encontrado em $DS_DIR." >&2
  exit 1
fi

"$PARENT_DIR/build_motion_gate.sh"

CFLAGS="$(pkg-config --cflags gstreamer-1.0 gstreamer-base-1.0 gstreamer-app-1.0 gstreamer-video-1.0 gstreamer-pbutils-1.0 glib-2.0)"
LIBS="$(pkg-config --libs gstreamer-1.0 gstreamer-base-1.0 gstreamer-app-1.0 gstreamer-video-1.0 gstreamer-pbutils-1.0 glib-2.0)"

# A implementacao oficial abandona o callback quando o GstDiscoverer nao
# reconhece um arquivo que o muxer ja fechou. Isso deixa a camera presa em
# `closing`. Compilamos a mesma fonte distribuida com o DeepStream, aplicando
# apenas a garantia de callback e a limpeza da descoberta que falhou.
NVDSSR_SOURCE="$DS_DIR/sources/libs/gst-nvdssr/gst-nvdssr.c"
NVDSSR_PATCH="$APP_DIR/gst-nvdssr-callback-fallback.patch"
NVDSSR_BUILD_SOURCE="$(mktemp --suffix=.c)"
cleanup_nvdssr_source() {
  rm -f "$NVDSSR_BUILD_SOURCE"
}
trap cleanup_nvdssr_source EXIT
cp "$NVDSSR_SOURCE" "$NVDSSR_BUILD_SOURCE"
patch --silent "$NVDSSR_BUILD_SOURCE" "$NVDSSR_PATCH"

g++ \
  "$APP_DIR/yolo11_triton_process.cpp" \
  -o "$APP_DIR/libyolo11_triton_process.so" \
  -std=c++17 -fPIC -shared -O2 -Wall -Wextra \
  -I"$DS_DIR/sources/includes" \
  -I"$DS_DIR/sources/includes/nvdsinferserver" \
  $CFLAGS \
  -L"$DS_DIR/lib" \
  -lnvds_meta \
  $LIBS \
  -Wl,-rpath,"$DS_DIR/lib"

gcc \
  "$NVDSSR_BUILD_SOURCE" \
  "$APP_DIR/run_dynamic_triton_3cams.c" \
  -o "$APP_DIR/run_dynamic_triton_3cams" \
  -O2 -g1 -fno-omit-frame-pointer -Wall -Wextra \
  -I"$DS_DIR/sources/includes" \
  -I"$DS_DIR/sources/apps/apps-common/includes" \
  -I"$DS_DIR/sources/gst-plugins/gst-nvurisrcbin" \
  $CFLAGS \
  $LIBS \
  -L"$DS_DIR/lib" \
  -lnvdsgst_meta -lnvdsgst_customhelper -lnvds_meta \
  -Wl,-rpath,"$DS_DIR/lib"

echo "Build dinamico OK:"
echo "  $APP_DIR/libyolo11_triton_process.so"
echo "  $APP_DIR/run_dynamic_triton_3cams"
