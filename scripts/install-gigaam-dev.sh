#!/bin/bash
# Install the local ASR runtime for the patched Freefall macOS app.
set -euo pipefail
stage=$(mktemp -d)
trap 'rm -rf "$stage"' EXIT
cd "$stage"
git init -q
git fetch --depth 1 https://github.com/anomalyco/transcribe.cpp.git e5570b1e4584eacfb075d245366dc22a940e0f6e
git checkout --detach FETCH_HEAD
cmake -S . -B build -DCMAKE_BUILD_TYPE=Release -DTRANSCRIBE_BUILD_TESTS=OFF -DTRANSCRIBE_METAL=OFF
cmake --build build --target transcribe-cli -j 8
curl -fsSL --retry 2 https://huggingface.co/alesha-pro/GigaAM-Dev-GGUF/resolve/main/GigaAM-Dev-Q8_0.gguf -o model.gguf
echo '058bf20a7e3ad2184b25178aa4ec00fcaf6f7622d4563641521d0e98f6b7448b  model.gguf' | shasum -a 256 -c -
d="$HOME/Library/Application Support/Freefall/GigaAM-Dev"
mkdir -p "$d"
install -m 755 build/bin/transcribe-cli "$d/transcribe-cli"
install -m 644 model.gguf "$d/GigaAM-Dev-Q8_0.gguf"
install -m 644 LICENSE "$d/transcribe-LICENSE"
