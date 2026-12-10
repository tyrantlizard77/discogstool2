#!/bin/bash
# Rebuild models/deepsquare-k16-3.onnx from Essentia's published TensorFlow
# graph.  Only needed to re-derive the committed file; nothing at run time
# uses TensorFlow.  The result is equivalent but not byte-identical to the
# committed file: tf2onnx numbers some generated nodes differently from run
# to run (even with PYTHONHASHSEED fixed), though weights and graph are the
# same.  After rebuilding, run TestTempoCNNOnnx (it holds the model to
# figures recorded from TensorFlow) and update the SHA-256 in README.md.
#
#   models/convert_tempocnn.sh            # uses python3.13 from PATH
#   PYTHON=/path/to/python3.13 models/convert_tempocnn.sh
set -euo pipefail

PB_URL="https://essentia.upf.edu/models/tempo/tempocnn/deepsquare-k16-3.pb"
PB_SHA256="0086829d55c252262f2f768ce5c94512bf1ed759cdeb01a863766ed071478798"
PYTHON="${PYTHON:-python3.13}"

here="$(cd "$(dirname "$0")" && pwd)"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT

echo "Creating a throwaway converter venv (TensorFlow is large; this takes a while)"
"$PYTHON" -m venv "$work/venv"
"$work/venv/bin/pip" install -q tensorflow==2.22.0 tf2onnx==1.17.0 onnx==1.23.2

mkdir "$work/in"
curl -fsSL -o "$work/in/deepsquare-k16-3.pb" "$PB_URL"
echo "$PB_SHA256  $work/in/deepsquare-k16-3.pb" | shasum -a 256 -c -

cd "$work/in"
TF_CPP_MIN_LOG_LEVEL=3 "$work/venv/bin/python" -I -m tf2onnx.convert \
    --graphdef deepsquare-k16-3.pb --inputs input:0 --outputs output:0 \
    --opset 17 --output "$work/deepsquare-k16-3.onnx"

cp "$work/deepsquare-k16-3.onnx" "$here/deepsquare-k16-3.onnx"
shasum -a 256 "$here/deepsquare-k16-3.onnx"
