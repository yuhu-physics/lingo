# Lingo

Local English check, Chinese ↔ English translation and dictionary for the Linux desktop.
Select text anywhere, press a hotkey, and get it corrected or translated, using only your own
computer. No text leaves the machine.

![Lingo](docs/screenshot.png)

## What it does
- **English → corrected English**: problems are underlined in red, as in Grammarly. Hover (or click)
  one for a small translucent card with the fix: click the fix to accept it (Ctrl+Z undoes), or
  Dismiss. "Accept all" / "Dismiss all" sit in the pane header. Your text stays plain and editable
  at all times. A switch turns grammar checking off, and Preferences → Correction strength sets how
  much is changed: **Essential** (default, real errors only), **Standard** (also awkward phrasing) or
  **Native** (make it sound native).
- **Live update while typing**: about 0.7 s after you stop typing, only the sentences you changed are
  re-translated and re-checked (results are cached per sentence); if most of a paragraph changed, that
  paragraph is re-translated as a whole. The sentence you are still writing is checked after a longer
  pause, so underlines never appear under your cursor. Typical cost: one sentence ≈ 0.3–0.6 s of GPU.
  Can be turned off in Preferences (then ▶ updates).
- **English → 中文**: a faithful Chinese translation of what you wrote (it keeps your mistakes, so
  you can check what your English really says).
- **中文 → English**: translation for academic writing, email or chat.
- **Linked sentences**: hover a sentence on either side and it and its translation are highlighted.
  Line breaks, lists, numbering and headings are kept on both sides.
- **Dictionary**: double-click a word for its IPA / pinyin, meanings and word forms (offline
  ECDICT + CC-CEDICT), plus what the word means in this sentence.
- **Rewrite** (on request): 3 alternative versions (formal / concise / natural) with a short note
  on each.
- Long text is processed paragraph by paragraph and shown as it arrives. Copy puts the result in both
  the selection (middle-click) and the clipboard (Ctrl+V).
- Themes (System / Light / Dark, accent and background colours), text zoom, protected terms (never
  changed or translated), a writer / field profile for the prompts. All settings, window size and the
  header choices are remembered across restarts.

## Resource use
The model runs in [llama.cpp](https://github.com/ggml-org/llama.cpp)'s `llama-server`, which Lingo
starts on the first hotkey press. The model leaves GPU memory after 5 min idle; the server and the
app exit after 30 min with the window hidden, so nothing stays running in the background.
Default model: Qwen3.5-4B GGUF (Q5_K_M ≈ 3.6 GB VRAM, or Q4_K_M), ~60 tokens/s on an RTX 3060
laptop GPU. A CPU-only setup works, more slowly.

## Install (per computer)
Needs Linux with GTK 4 + libadwaita ≥ 1.5 Python bindings (Ubuntu 24.04+, Fedora 40+).
```
sudo apt install python3-gi gir1.2-gtk-4.0 gir1.2-adw-1 wl-clipboard fonts-noto-cjk \
                 git cmake build-essential            # build tools for llama.cpp
git clone https://github.com/yuhu-physics/lingo && cd lingo
bash install.sh --all        # build llama-server, download the model (~3 GB) + dictionary (~75 MB), add hotkey
```
`bash install.sh` alone only checks the setup and (re)installs the launcher, desktop entry, icon and
the GNOME hotkey (Super+T; change with `--key "<Super>g"`). Steps can also be run separately:
`--llama`, `--model q4|q5`, `--dict`. For an NVIDIA GPU install the CUDA toolkit first (CUDA 12
needs `g++-13` or older as host compiler; the script picks it up). Without CUDA the build uses
Vulkan if `libvulkan-dev` + `glslc` are present, else the CPU.

Files: launcher `~/.local/bin/lingo`, config `~/.config/lingo/config.json` (only non-default values;
everything is also in Preferences), models + dictionary `~/.local/share/lingo/`,
llama.cpp source `~/.local/src/llama.cpp` → `~/.local/opt/llama.cpp-<commit>/bin`.

## Use
| Key | Action |
|---|---|
| Super+T | open Lingo on the current mouse selection (the only key Lingo sets) |
| Ctrl+wheel | text size |
| double-click a word | dictionary |

In-app keyboard shortcuts are empty by default, so Lingo never takes keys from you. To add any,
put a `shortcuts` map in `~/.config/lingo/config.json` (GTK accelerator syntax), for example:

```json
"shortcuts": {"run": "<Control>Return", "grab": "<Control>r", "copy_main": "<Control>1",
              "copy_second": "<Control>2", "commit": "<Control>e", "zoom_in": "<Control>plus",
              "zoom_out": "<Control>minus", "zoom_reset": "<Control>0", "prefs": "<Control>comma",
              "hide": "Escape"}
```

Use only the ones you want. Menu → Keyboard shortcuts lists what is currently set.

`lingo --text "..."`, `lingo --empty`, `lingo --prefs`, `lingo --stop` (stop the model now),
`lingo --version`.

## License
MIT (see `LICENSE`), including the icon `lingo.svg`. The model and dictionaries are not part of this
repository; they keep their own licenses (below).

## Credits
- [llama.cpp](https://github.com/ggml-org/llama.cpp) (MIT), [Qwen3.5](https://huggingface.co/Qwen) (Apache-2.0),
  GGUF builds by [unsloth](https://huggingface.co/unsloth/Qwen3.5-4B-GGUF).
- [ECDICT](https://github.com/skywind3000/ECDICT) (MIT),
  [CC-CEDICT](https://www.mdbg.net/chinese/dictionary?page=cedict) (CC BY-SA 4.0); both are downloaded
  at install time, not included here.
- GTK 4 / libadwaita via PyGObject.

## Development notes
One file, `lingo.py`: system Python 3 + PyGObject, no other dependencies. Test hooks are environment
variables (see `_test_hooks` in `lingo.py`): run a second instance with its own `LINGO_APP_ID` and
`LINGO_CONFIG` (with another `port`), `LINGO_TEST=1`, and `LINGO_SNAPSHOT=/tmp/x.png` to render the
window to a PNG after a run.
