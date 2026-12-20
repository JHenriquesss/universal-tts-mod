# Universal TTS Mod (Ren'Py + Unity + Falcom ED6 + RPG Maker MZ) - Kokoro Socket Backend

Reads dialogue aloud in real time using a local Kokoro TTS backend. The game-side mod sends dialogue over a local TCP socket to avoid blocking the game UI while audio is generated.

Supports **Ren'Py**, **Unity**, **RPG Maker MZ**, with experimental **Falcom ED6 (Trails in the Sky FC / SC / the 3rd)** integration.

## Current Architecture

- `renpy_mod/tts_mod.rpy`: Ren'Py client integration, hotkeys, dialogue callback.
- `renpy_mod/tts_server.py`: Local socket server on `127.0.0.1:5050` by default.
- `renpy_mod/tts_engines.py`: Kokoro playback engine plus test mock (`TTS_VOICE = "af_heart"`).
- `renpy_mod/text_cleaner.py`: Removes tags/control text and normalizes punctuation before speech.
- `unity_mod/KokoroTtsPlugin.dll`: Unity BepInEx plugin C# assembly for capturing UI.Text and TextMeshPro dialogue.
- `rpgmaker_mz_mod/TTSModMZ.js`: RPG Maker MZ plugin connecting to the Kokoro TTS server over NW.js TCP socket.
- `falcom_mod/falcom_textractor.py`: Finds the full-dialogue ED6 hook by executable signature and writes a clean Textractor configuration.
- `falcom_mod/falcom_text_hook.py`: Reads only the private UTF-16 output pipe of `TextractorCLI.exe`, filters duplicate captures, and sends dialogue to the TTS backend.
- `falcom_mod/falcom_launcher.py`: Owns the backend, game, and private Textractor bridge processes and captures their console logs.
- `falcom_mod/JOGAR_COM_TTS.bat`: 1-click launcher for the Trails in the Sky ED6 games.
- `install_tts_mod.py`: Universal installer script with automatic engine detection (Ren'Py vs Unity vs Falcom vs RPG Maker MZ).

### Required files

- `tts_mod.rpy`
- `tts_server.py`
- `tts_engines.py`
- `tts_onnx_pipeline.py`
- `text_cleaner.py`
- `tts_protocol.py`
- `tts_client_state.py`
- `tts_client_voice.py`
- `tts_client_hooks.py`
- `tts_client_auto.py`
- `tts_client_commands.py`
- `tts_client_speech.py`

### Optional choice overlay files

- `choice_hints_core.py`
- `zzz_mod_choice_consequences.rpy`
- `zzz_mod_choice_hints_generated.rpy`

Protocol commands sent to the backend:

- `STOP`: Stop current playback and clear queued speech.
- `SET_SPEED:<value>`: Update speech speed.
- `SET_VOICE:<voice>`: Update Kokoro voice for future speech (default `TTS_VOICE = "af_heart"`).
- `HELLO` or `HELLO:<token>`: Ask which backend instance is answering. The backend replies `HELLO:<token>` with its own instance token, so a client can tell a live backend apart from a leftover one still holding the port.
- `SET_LANG:<lang>`: Change the synthesis language at runtime (for example `SET_LANG:pt-br`).
- any other non-empty line: Clean and speak that dialogue line.
- `QUIT`: Shut down the backend.

The backend also sends `PLAYBACK_DONE` back to the client when a line finishes playing, which is what drives the auto-advance mode.

Each backend instance binds the port exclusively. When another instance is already holding it, the new backend stops with an explicit error instead of starting a second, half-working copy.

## Installation

### 1. First-Time Setup (Shared Runtime & Model)

Run `instalar.bat` once from the repository root to create the lightweight shared ONNX Runtime environment in `%LOCALAPPDATA%\UniversalKokoroTTS\runtime` and download the Kokoro-82M model (`kokoro-v1.0.onnx` and `voices-v1.0.bin`) into `%LOCALAPPDATA%\UniversalKokoroTTS\onnx` (without PyTorch).

### 2. Install Into a Game (Automatic Installer — Recommended)

Run `INSTALAR_TTS_MOD.bat` or run the universal installer on any game folder:

```bat
python install_tts_mod.py --game-folder "path\to\GameFolder"
```

The installer detects whether the game is **Ren'Py**, **Unity**, **RPG Maker MZ**, or **Falcom (Trails in the Sky)** automatically:
- **Ren'Py**: Copies `.rpy` scripts, client modules, backend files into `game/`, and root launchers (`run_backend.bat`, `JOGAR_COM_TTS.bat`, `jogar.bat`).
- **Unity**: Installs **BepInEx 5** framework and `KokoroTtsPlugin.dll` into `BepInEx/plugins/`.
- **RPG Maker MZ**: Copies backend and `JOGAR_COM_TTS.bat` launcher, installs `TTSModMZ.js` in `js/plugins/`, registers the plugin in `js/plugins.js`, and configures `voice_map.json`.
- **Falcom ED6**: Copies the backend and `JOGAR_COM_TTS.bat` launcher, installs `TextractorCLI.exe` and its runtime in `tts_textractor`, and generates the correct dialogue hook automatically from the installed executable.

## TTS-Only Install And Run

1. Run `instalar.bat` once on the machine (if not already set up).
2. Run `INSTALAR_TTS_MOD.bat` or run:
   ```bat
   python install_tts_mod.py --game-folder "path\to\GameFolder"
   ```
3. Verify backend with:
   ```bat
   python smoke_check.py
   ```
4. Launch the game via `JOGAR_COM_TTS.bat` (Ren'Py, RPG Maker MZ, and Falcom ED6) or run `run_backend.bat` in the target game root folder and launch the game manually.
5. In game (Ren'Py), press `v` to connect/reconnect (check `game/tts_server.log` if needed).

### In-Game Hotkeys (Ren'Py)

| Key | Action |
|---|---|
| `V` | Connect / reconnect to the TTS backend |
| `A` | Toggle auto-advance when TTS finishes speaking |
| `T` or `M` | Mute / unmute TTS audio (stops backend while muted) |
| `+` / `-` | Adjust speech speed (bounded between `0.5x` and `2.0x`) |

For the Falcom ED6 games, the same installation and launcher workflow applies to:

- **Trails in the Sky FC**
- **Trails in the Sky SC**
- **Trails in the Sky the 3rd**

Run the installer against that game's own root folder, then start it with the generated `JOGAR_COM_TTS.bat`. `falcom_textractor.py` regenerates the correct dialogue hook automatically for the installed executable, including the supported ED6 engine variants, so manual hook searches or Textractor configuration should not be needed.

The Falcom bridge requires the external **Textractor 5.2.0 x86 runtime**, which is a large third-party binary and is therefore not bundled with this repository. The installer validates that runtime up front and refuses to install a silently inoperable bridge. If the runtime lives somewhere other than `tools/Textractor-5.2.0/Textractor/x86`, point the installer at it:

```bat
python install_tts_mod.py --game-folder "path\to\GameFolder" --textractor-runtime "path\to\Textractor\x86"
```

The Falcom bridge does not use the Windows clipboard. It receives only the private output of `TextractorCLI.exe`, so text copied or typed in a browser or another application cannot be sent to TTS. The `falcom_launcher.py` supervisor records launcher output in `tts_backend_console.log` and bridge diagnostics in `falcom_text_hook.log`; it stops only the processes it created when the game exits.

## Backend Resource Use

The backend runs the Kokoro-82M model on **ONNX Runtime**, without PyTorch, and is tuned to share the PC with the game and other heavy programs:

- **Automatic GPU acceleration (NVIDIA CUDA) with CPU fallback**: When `onnxruntime-gpu` and the CUDA 13 runtime DLLs are installed in the shared runtime, `OnnxPipeline` automatically uses `CUDAExecutionProvider` (capped at 1 GB VRAM via `gpu_mem_limit`, `cudnn_conv_algo_search="DEFAULT"`). If CUDA is unavailable or fails to initialize, it falls back seamlessly to `CPUExecutionProvider`.
  - To enable GPU acceleration in an existing shared runtime (NVIDIA GPUs with recent drivers):
    ```bat
    "%LOCALAPPDATA%\UniversalKokoroTTS\runtime\Scripts\python.exe" -m pip install --upgrade onnxruntime-gpu nvidia-cublas nvidia-cuda-runtime nvidia-cudnn-cu13 nvidia-cufft nvidia-cuda-nvrtc nvidia-nvjitlink
    ```
- **CPU tuning**: On CPU, synthesis uses about a quarter of the logical cores (at most 4; override with `TTS_THREADS=<n>`), disables intra-op spin-waiting (`allow_spinning=0`), and uses `kSameAsRequested` arena allocation with periodic/long-segment arena shrinkage to avoid OS page-fault storms and RAM spikes.
- **Low interference**: The process runs at below-normal priority (`TTS_PRIORITY=normal` to turn this off), reuses a single `sounddevice.OutputStream` across `STOP` events (closed after 15 seconds idle), keeps a bounded in-memory LRU session cache (32 items / 8 MB max, zero `.npy` disk writes during gameplay), and trims idle RAM back to Windows after loading and after 300 seconds (5 minutes) without speech.
- `instalar.bat` creates the shared lightweight runtime in `%LOCALAPPDATA%\UniversalKokoroTTS\runtime`, cleans up legacy PyTorch leftovers, and downloads the model (`kokoro-v1.0.onnx`, ~310 MB, plus `voices-v1.0.bin`) into `%LOCALAPPDATA%\UniversalKokoroTTS\onnx` (or `TTS_ONNX_DIR`). The Ren'Py client and `run_backend.bat` use that runtime before any global Python.
- English pronunciation comes from misaki, the same converter the original Kokoro package uses. Other languages use espeak-ng.

### Optional model settings

In the game's `game` folder, `tts_config.json` can pick another model variant, pronunciation backend, or execution provider:

```json
{"onnx_model": "fp32", "onnx_g2p": "misaki", "onnx_provider": "auto"}
```

- `onnx_model`: `fp32` (default, original weights) or `int8` (about 200 MB less RAM, slightly lower fidelity). Download `kokoro-v1.0.int8.onnx` from the [kokoro-onnx model release](https://github.com/thewh1teagle/kokoro-onnx/releases/tag/model-files-v1.0) into the model folder first.
- `onnx_g2p`: `misaki` (default) or `espeak` (faster startup, different English pronunciation).
- `onnx_provider` (or env var `TTS_ONNX_PROVIDER`): `auto` (default — uses CUDA GPU if available, otherwise CPU), `cuda`, or `cpu`.

To compare delay, memory and quality of the variants side by side, run `tools\tts_ab_test.py` with the runtime Python. It writes WAV files and `samples\ab_test\index.html`.

## Choice Hint Extraction

Extract choice hints from script archives:

```bat
python extract_menu_hints_generic.py --game-path "path\to\game" --output "zzz_mod_choice_hints_generated.rpy"
python extract_menu_hints_generic.py --archive "path\to\archive.rpa" --output "zzz_mod_choice_hints_generated.rpy"
```

## Backend Smoke Check

Test backend startup and synthesis without opening a game:

```bat
set TTS_ENGINE=mock
python smoke_check.py
```
This check does not require the Kokoro model to pass when running with mock engine.

## Release Hygiene

Check release directory cleanliness:

```bat
python release_manifest.py --check
```

## Release Archives

Create versioned release archives for distribution:

```bat
python release_manifest.py --archive
```
This produces `tts_mod_release.zip` and versioned archive `renpy-tts-mod-1.0.0.zip`.

## Final Release Checklist

1. `python -m unittest discover -s tests` passes completely.
2. `python smoke_check.py` succeeds in mock mode.
3. `python release_manifest.py --check` confirms exactly matches the release manifest.
4. `python release_manifest.py --archive` creates clean TTS-only zip without generated runtime test artifacts.

## Release Status

TTS-only release work is complete. Distribution package is available as `renpy-tts-mod-1.0.0.zip`. The optional choice overlay remains opt-in.

## Tests

Run the test suite with:

```bat
python -m unittest discover -s tests
```
