#!/usr/bin/env bash
# Lingo installer (per device, idempotent). Nothing is installed system-wide; no sudo.
#
#   bash install.sh                   # check everything; install launcher, desktop entry, icon, hotkey <Super>t
#   bash install.sh --all             # + build llama.cpp, download the model, build the dictionary
#   bash install.sh --llama           # build llama-server (CUDA if NVIDIA + nvcc, else Vulkan if available, else CPU)
#   bash install.sh --model [q4|q5]   # download Qwen3.5-4B GGUF (default: q5 with >= 5 GB VRAM, else q4)
#   bash install.sh --dict            # download ECDICT + CC-CEDICT and build the offline dictionary
#   bash install.sh --key "<Super>g"  # other hotkey
#
# Layout: models + dictionary ~/.local/share/lingo, llama.cpp source ~/.local/src/llama.cpp,
# llama-server ~/.local/opt/llama.cpp-<commit>/bin, launcher ~/.local/bin/lingo, config ~/.config/lingo.
set -u
HERE="$(cd "$(dirname "$0")" && pwd)"
KEY="<Super>t"
DATA="${XDG_DATA_HOME:-$HOME/.local/share}/lingo"
DO_LLAMA=0; DO_MODEL=0; DO_DICT=0; QUANT=""
while [ $# -gt 0 ]; do
  case "$1" in
    --all) DO_LLAMA=1; DO_MODEL=1; DO_DICT=1 ;;
    --llama) DO_LLAMA=1 ;;
    --model) DO_MODEL=1; case "${2:-}" in q4|q5) QUANT="$2"; shift ;; esac ;;
    --dict) DO_DICT=1 ;;
    --key) KEY="$2"; shift ;;
    -h|--help) sed -n '2,13p' "$0"; exit 0 ;;
    *) echo "unknown option $1 (see --help)"; exit 1 ;;
  esac
  shift
done
PY="env -u PYTHONPATH /usr/bin/python3"
ok()   { echo "  OK    $*"; }
miss() { echo "  MISS  $*"; }
vram_mb() {
  if command -v nvidia-smi >/dev/null; then
    nvidia-smi --query-gpu=memory.total --format=csv,noheader,nounits 2>/dev/null | head -1
  else echo 0; fi
}

# ------------------------------------------------------------------ llama.cpp
build_llama() {
  echo "== build llama-server"
  for t in git cmake g++; do
    command -v $t >/dev/null || { miss "$t  (sudo apt install git cmake build-essential)"; return 1; }
  done
  SRC="$HOME/.local/src/llama.cpp"
  if [ -d "$SRC/.git" ]; then git -C "$SRC" pull --ff-only; else git clone --depth 1 https://github.com/ggml-org/llama.cpp "$SRC"; fi
  COMMIT=$(git -C "$SRC" rev-parse --short HEAD)
  DEST="$HOME/.local/opt/llama.cpp-$COMMIT"
  if [ -x "$DEST/bin/llama-server" ]; then ok "already built: $DEST"; return 0; fi
  ARGS=(-DLLAMA_CURL=OFF -DLLAMA_BUILD_TESTS=OFF -DLLAMA_BUILD_EXAMPLES=OFF -DCMAKE_BUILD_TYPE=Release)
  if command -v nvidia-smi >/dev/null && command -v nvcc >/dev/null; then
    CU=$(nvcc --version | sed -n 's/.*release \([0-9]*\)\..*/\1/p')
    ARGS+=(-DGGML_CUDA=ON -DCMAKE_CUDA_ARCHITECTURES=native)
    if [ "${CU:-0}" -lt 13 ]; then  # CUDA 12.x rejects gcc >= 14 as host compiler
      for h in g++-13 g++-12; do
        command -v $h >/dev/null && { ARGS+=(-DCMAKE_CUDA_HOST_COMPILER="$(command -v $h)"); break; }
      done
    fi
    echo "  backend: CUDA $CU"
  elif command -v nvidia-smi >/dev/null; then
    echo "  NVIDIA GPU but no nvcc: CPU build now; for GPU speed install the CUDA toolkit and rerun --llama"
  elif command -v glslc >/dev/null && pkg-config --exists vulkan 2>/dev/null; then
    ARGS+=(-DGGML_VULKAN=ON); echo "  backend: Vulkan"
  else
    echo "  backend: CPU (GPU via Vulkan needs: sudo apt install libvulkan-dev glslc)"
  fi
  cmake -S "$SRC" -B "$SRC/build" "${ARGS[@]}" || return 1
  cmake --build "$SRC/build" --target llama-server -j "$(nproc)" || return 1
  mkdir -p "$DEST" && cp -a "$SRC/build/bin" "$DEST/" && ok "installed $DEST/bin/llama-server"
}

# ------------------------------------------------------------------ model
get_model() {
  echo "== model"
  mkdir -p "$DATA/models"
  if [ -z "$QUANT" ]; then if [ "$(vram_mb)" -ge 5000 ]; then QUANT=q5; else QUANT=q4; fi; fi
  if [ "$QUANT" = q5 ]; then F=Qwen3.5-4B-Q5_K_M.gguf; else F=Qwen3.5-4B-Q4_K_M.gguf; fi
  if [ -s "$DATA/models/$F" ]; then ok "$F present"; return 0; fi
  AVAIL=$(df -Pm "$DATA" | awk 'NR==2{print $4}')
  if [ "$AVAIL" -lt 4000 ]; then miss "only ${AVAIL} MB free in $DATA (need ~3.5 GB)"; return 1; fi
  curl -L --fail -o "$DATA/models/$F.part" "https://huggingface.co/unsloth/Qwen3.5-4B-GGUF/resolve/main/$F" \
    && mv "$DATA/models/$F.part" "$DATA/models/$F" && ok "downloaded $F"
}

# ------------------------------------------------------------------ dictionary
get_dict() {
  echo "== dictionary"
  mkdir -p "$DATA/dict/src"
  ( cd "$DATA/dict/src" &&
    { [ -s ecdict.csv ] || curl -L --fail -o ecdict.csv \
        https://raw.githubusercontent.com/skywind3000/ECDICT/master/ecdict.csv; } &&
    { [ -s cedict.txt.gz ] || curl -L --fail -o cedict.txt.gz \
        https://www.mdbg.net/chinese/export/cedict/cedict_1_0_ts_utf-8_mdbg.txt.gz; } ) \
    && $PY "$HERE/build_dict.py" && rm -rf "$DATA/dict/src" && ok "dictionary built (downloads removed)"
}

[ $DO_LLAMA = 1 ] && build_llama
[ $DO_MODEL = 1 ] && get_model
[ $DO_DICT = 1 ] && get_dict

# ------------------------------------------------------------------ checks
echo "== checks"
if $PY "$HERE/lingo.py" --check-gui; then ok "GTK4 + libadwaita (>= 1.5) python bindings"
else miss "GTK4/libadwaita >= 1.5  (sudo apt install python3-gi gir1.2-gtk-4.0 gir1.2-adw-1)"; fi
S=$(ls -t "$HOME"/.local/opt/llama.cpp-*/bin/llama-server 2>/dev/null | head -1)
[ -z "$S" ] && S=$(command -v llama-server)
if [ -n "$S" ]; then ok "llama-server $S"; else miss "llama-server  -> bash install.sh --llama"; fi
if ls "$DATA"/models/*.gguf >/dev/null 2>&1; then ok "model: $(cd "$DATA/models" && ls *.gguf | tr '\n' ' ')"
else miss "model  -> bash install.sh --model"; fi
if [ -s "$DATA/dict/lingo_dict.sqlite" ]; then ok "dictionary"
else miss "dictionary (optional, for double-click lookup)  -> bash install.sh --dict"; fi
if command -v wl-copy >/dev/null; then ok "wl-clipboard"
else miss "wl-clipboard (recommended on Wayland: sudo apt install wl-clipboard)"; fi
if fc-list :lang=zh-cn family | grep -qi "CJK SC"; then ok "Chinese font (Noto Sans CJK SC)"
else miss "Chinese font (sudo apt install fonts-noto-cjk)"; fi

# ------------------------------------------------------------------ desktop integration
echo "== launcher, desktop entry, icon"
mkdir -p "$HOME/.local/bin" "$HOME/.local/share/applications" "$HOME/.local/share/icons/hicolor/scalable/apps"
cat > "$HOME/.local/bin/lingo" <<EOF
#!/bin/sh
# Lingo launcher: system python, no foreign PYTHONPATH
exec env -u PYTHONPATH /usr/bin/python3 "$HERE/lingo.py" "\$@"
EOF
chmod +x "$HOME/.local/bin/lingo"
cp "$HERE/lingo.svg" "$HOME/.local/share/icons/hicolor/scalable/apps/io.github.yuhu_physics.Lingo.svg"
cat > "$HOME/.local/share/applications/io.github.yuhu_physics.Lingo.desktop" <<EOF
[Desktop Entry]
Name=Lingo
Comment=Local English check, Chinese-English translation and dictionary
Exec=$HOME/.local/bin/lingo
Icon=io.github.yuhu_physics.Lingo
Terminal=false
Type=Application
Categories=Utility;Office;Dictionary;
Keywords=translate;grammar;dictionary;chinese;english;
StartupNotify=true
EOF
ok "~/.local/bin/lingo + desktop entry"

echo "== hotkey $KEY"
if command -v gsettings >/dev/null && gsettings list-schemas | grep -q settings-daemon.plugins.media-keys; then
  BASE=org.gnome.settings-daemon.plugins.media-keys
  P=/org/gnome/settings-daemon/plugins/media-keys/custom-keybindings/lingo/
  CUR=$(gsettings get $BASE custom-keybindings)
  case "$CUR" in
    *"$P"*) ;;
    "@as []"|"[]") gsettings set $BASE custom-keybindings "['$P']" ;;
    *) gsettings set $BASE custom-keybindings "${CUR%]}, '$P']" ;;
  esac
  gsettings set $BASE.custom-keybinding:$P name "Lingo (check / translate selection)"
  gsettings set $BASE.custom-keybinding:$P command "$HOME/.local/bin/lingo"
  gsettings set $BASE.custom-keybinding:$P binding "$KEY"
  ok "GNOME: $KEY -> lingo"
else
  echo "  not GNOME: bind a key to ~/.local/bin/lingo in your desktop's keyboard settings"
fi
echo "done. Select text anywhere and press $KEY."
