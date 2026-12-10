# TempoCNN model

`deepsquare-k16-3.onnx` is the TempoCNN network that `beatport.py` consults
for a second opinion on otherwise-blank BPMs (step 3 of `_choose_bpm`). It is
run with ONNX Runtime, so the project doesn't need TensorFlow. TensorFlow is
about 460 MB of the 510 MB that `essentia-tensorflow` installs.

## Provenance

| | |
|---|---|
| Model | DeepSquare k16, Schreiber & Müller (SMC 2019), trained by the Essentia team |
| Source | <https://essentia.upf.edu/models/tempo/tempocnn/deepsquare-k16-3.pb> |
| Source SHA-256 | `0086829d55c252262f2f768ce5c94512bf1ed759cdeb01a863766ed071478798` |
| Converted with | tensorflow 2.22.0, tf2onnx 1.17.0, onnx 1.23.2, opset 17 (ONNX IR 8) |
| This file's SHA-256 | `024a542897d0b23f6d926ac9fe07ea23543e3b876dcc60d80bd06a60c312800d` |

`convert_tempocnn.sh` repeats the conversion. The rebuilt file has the same
weights and graph, but it is not byte-identical: tf2onnx numbers some
generated nodes differently from run to run, even with `PYTHONHASHSEED` fixed.
After a rebuild, run `TestTempoCNNOnnx` and update the SHA-256 above.
`tests/test_beatport.py` checks the committed file against this README.

## Licence

The model is distributed by the Essentia project under the **GNU Affero
General Public License v3**, the same licence as Essentia. Its text, copied
unchanged from the model's directory on essentia.upf.edu, is in `LICENSE`. The
converted file stays under that licence. The corresponding source is the
upstream `.pb` above together with `convert_tempocnn.sh`.

## Verification against TensorFlow

The ONNX path reproduces `essentia.standard.TempoCNN` at its defaults:

- Essentia's own `TensorflowInputTempoCNN` mel bands, from 1024-sample frames with a hop of 512, at 11025 Hz;
- 256-frame patches every 128 frames, discarding the last partial one;
- each patch standardised by its own mean and population standard deviation;
- the patches fed to the model as (batch, 40, 256, 1);
- the global tempo chosen by majority vote over the local tempi.

On 2026-12-10 it was compared with essentia-tensorflow 2.1b6.dev1389 running
the original `.pb`:

- **110 Beatport previews:** every local and global tempo was identical, and
  the per-patch probabilities differed by at most 1.7e-5.
- **The 70 TempoCNN readings then in `bpm_verified`:** every one was
  reproduced exactly, BPM and confidence alike.

`TestTempoCNNOnnx` pins this on a synthetic beat, against figures recorded
from TensorFlow.

## Citation

Hendrik Schreiber, Meinard Müller. *Musical Tempo and Key Estimation using
Convolutional Neural Networks with Directional Filters.* Proceedings of the
Sound and Music Computing Conference (SMC), Málaga, Spain, 2019, pp. 47–54.
