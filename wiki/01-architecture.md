# Architecture

## Runtime Shape
- Ren'Py side: `renpy_mod/tts_mod.rpy`; registers callbacks/hotkeys, starts/connects backend after Ren'Py init, sends socket commands.
- Ren'Py auto-advance: `renpy_mod/auto_advance_core.py` + `renpy_mod/auto_advance_mod.rpy`; advances the dialogue on its own when the TTS playback ends.
- Backend side: `renpy_mod/tts_server.py`; TCP server on `127.0.0.1:${TTS_PORT:-5050}`; accepts `STOP`, `SET_SPEED:<value>`, `SET_VOICE:<voice>`, `SET_LANG:<lang>`, `HELLO`, `QUIT`, text lines.
- Protocol module: `renpy_mod/tts_protocol.py`; single source of truth for the command names and for the queue rule that keeps voice/speed/language configuration across a `STOP`.
- Backend instance identity: every backend instance publishes a random token and binds exclusively (`SO_EXCLUSIVEADDRUSE` on Windows, `SO_REUSEADDR` on POSIX), so a leftover instance holding the port makes the new backend fail fast with an explicit error instead of silently sharing it; a client asks `HELLO` and receives `HELLO:<token>`.
- Engine side: `renpy_mod/tts_engines.py`; supported runtime path is `KokoroEngine`; `MockEngine` test-only via `TTS_ENGINE=mock`.
- Text cleanup: `renpy_mod/text_cleaner.py`; removes Ren'Py tags/control text, normalizes punctuation/slang/mojibake, applies default or caller-provided pronunciation overrides.
- Choice overlay: `renpy_mod/zzz_mod_choice_consequences.rpy`; Ren'Py UI/screens; delegates core lookup/formatting and additive caption construction to `renpy_mod/choice_hints_core.py`.
- Choice hint extractor: `extract_menu_hints_generic.py`; CLI accepts `--game-path` or explicit `--archive`/`--output`, extracts hints from bytes via indentation-stack menu parser, renders `GENERATED_CHOICE_HINTS` file.
- Falcom ED6 side: `falcom_mod/falcom_text_hook.py` + `falcom_mod/falcom_win32_runtime.py` + `falcom_mod/falcom_voice_map.py`; hooks TextractorCLI/memory/clipboard for Trails in the Sky and sends multi-voice commands to the TCP TTS server.
- Unity side: `unity_mod/src/KokoroTtsPlugin.cs`; BepInEx 5 plugin that captures `UI.Text`/TextMeshPro dialogue and speaks it through the same backend. The BepInEx runtime ships in `unity_mod/bepinex_pack/`.
- RPG Maker MZ side: `rpgmaker_mz_mod/TTSModMZ.js`; NW.js plugin that connects to the same backend over a TCP socket, with voices in `rpgmaker_mz_mod/voice_map.json`.
- Installer: `install_tts_mod.py`; detects engine (`renpy`, `unity`, `rpgmaker_mz`, `falcom`), copies TTS-only files by default for Ren'Py, optional choice overlay only via explicit flag. Preflight checks live in `install_preflight.py`: the Falcom engine requires the external Textractor runtime and fails fast when it is missing; the Unity engine refuses IL2CPP games, 32-bit games (the bundled BepInEx 5 pack is x64) and games that already have BepInEx 6, and keeps an existing BepInEx 5 install, adding only the plugin and backend.
- Backend failure: when the Kokoro model does not load, the backend writes `ERROR|<reason>` to `tts_ready.txt` and exits instead of publishing `READY`; the Ren'Py client shows that reason even on the silent startup connect. If synthesis raises mid-dialogue without an active `STOP`, `KokoroEngine.speak` still enqueues `FINISH_MARKER` so `PLAYBACK_DONE` reaches the client and auto-advance never stalls.
- STOP generation: every queued speech item carries the STOP generation it was enqueued in; a `STOP` bumps it, so a line the worker already dequeued is skipped and a line in synthesis is cancelled between sentences.
- Speed & voice contracts: speed is bounded to `0.5`–`2.0x` across `tts_protocol.py` (`MIN_SPEED`/`MAX_SPEED`), all game clients, `expected_duration`, and the session cache key (matching the native `ONNX_SPEED_RANGE` ceiling). `KOKORO_V1_VOICES` publishes all 54 `voices-v1.0.bin` IDs (or live `kokoro.voices` keys), `OnnxPipeline` logs unknown voices and falls back to `am_onyx` for male prefixes (`*m_`), and `TTSState.reload_voice_map` surfaces corrupted `voice_map.json` files via `tts_notify`.
- Smoke check: `smoke_check.py`; starts backend with `TTS_ENGINE=mock`, isolated port/log dir, sends socket command + `QUIT`, cleans up child process.
- Release manifest/archive: `release_manifest.py`; read-only manifest check, package/version metadata, default versioned TTS-only zip builder using manifest destinations.

## Backend Lifecycle
- Auto-connect deferred via `config.start_callbacks`; no direct `tts_connect(quiet=True)` inside init block. The start callback and the `v` key go through `tts_connect_async`, so probing the port (a closed port on Windows only refuses after the timeout) never freezes the game.
- Notifications routed through safe helper; direct `renpy.notify(...)` avoided in mod code.
- `tts_kill()` sends `QUIT\n`, closes socket, terminates process, waits briefly, escalates to kill on timeout.
- Broken socket health checks clear `tts_state.sock` before reconnect.
- The client captures the token published by the backend it spawned and refuses to speak through a backend answering with a different token.

## Packaging Boundary
- TTS-only deploy payload: `game/tts_mod.rpy`, `game/tts_server.py`, `game/tts_engines.py`, `game/tts_onnx_pipeline.py`, `game/text_cleaner.py`, `game/tts_protocol.py`, `game/tts_client_state.py`, `game/tts_client_voice.py`, `game/tts_client_hooks.py`, `game/tts_client_auto.py`, `game/tts_client_commands.py`, `game/tts_client_speech.py`, root `run_backend.bat`.
- The Ren'Py client is split into modules that sit next to `tts_mod.rpy` in `game/`: `tts_client_state.py` holds the shared state, `tts_client_voice.py` the voice resolution rules, `tts_client_hooks.py` the Ren'Py hooks, `tts_client_auto.py` the auto-advance rules, `tts_client_commands.py` the speed/auto/audio commands and `tts_client_speech.py` the speech payload. All of them take their dependencies by injection, so they can be tested without Ren'Py, and a guard fails the build if an imported module is not part of the install payload.
- The client adds the game folder to `sys.path` before importing those modules, so the import does not depend on how the host Ren'Py build sets up the path.
- `tts_mod.rpy` keeps the orchestration only: backend lifecycle, socket, keymap and the overlay screen. A guard keeps it under the file size limit of `GEMINI.md` 1.4.
- `install_tts_mod.py --game-folder <folder>` copies same payload into detected game root; default excludes choice overlay.
- `release_manifest.py --check` verifies payload sources exist without mutating game folders.
- `release_manifest.py --archive <zip>` writes zip entries exactly matching manifest destinations; `--archive` without value writes default `renpy-tts-mod-1.0.0.zip`.
- Generated release artifact: `renpy-tts-mod-1.0.0.zip`; TTS-only; verified entries match `release_manifest.py` (`game/tts_mod.rpy`, `game/tts_client_*.py`, `game/tts_server.py`, `game/tts_engines.py`, `game/tts_onnx_pipeline.py`, `game/text_cleaner.py`, `game/tts_protocol.py`, `run_backend.bat`, `JOGAR_COM_TTS.bat`, `jogar.bat`).
- Final release checklist in README requires full suite, `smoke_check.py`, `release_manifest.py --check`, `release_manifest.py --archive`, exact manifest-content guarantee, artifact exclusions.
- Choice overlay files only if using choice-hint feature: `choice_hints_core.py`, `zzz_mod_choice_consequences.rpy`, generated hints.
- Tests enforce no `renpy_mod/__pycache__`, `*.pyc`, `*.log`, or `tts_ready.txt` artifacts.
- Requirements/install path: Kokoro, sounddevice, soundfile, numpy. Edge/Sherpa/cache paths removed.
- Backend runtime: `instalar.bat` builds `%LOCALAPPDATA%\UniversalKokoroTTS\runtime` (onnxruntime, kokoro-onnx, misaki without the `[en]` extra, spacy, num2words, audio libs; no PyTorch) and downloads the Kokoro-82M ONNX model and voices into `%LOCALAPPDATA%\UniversalKokoroTTS\onnx`. It also uninstalls leftovers of the old PyTorch engine from runtimes built by earlier versions. `tts_client_state.find_backend_python` and `run_backend.bat` prefer this runtime over any global Python.
- Engines: `KokoroEngine` runs Kokoro-82M on ONNX Runtime through `OnnxPipeline` (sentence + long-clause split, misaki G2P for English with espeak fallback, espeak-ng for other languages, blended voices, auto `CUDAExecutionProvider` with graceful `CPUExecutionProvider` fallback via `TTS_ONNX_PROVIDER`/`onnx_provider`, `allow_spinning=0`, and CPU arena `kSameAsRequested` + periodic/long-segment shrinkage) plus a reused `sounddevice.OutputStream` (idle-closed after 15s) and an in-memory LRU session cache (32 items / 8 MB max, zero disk `.npy` writes during gameplay). `MockEngine` is test-only. `tts_protocol.resolve_engine_name` returns `mock` only when `TTS_ENGINE` or `tts_config.json` ask for it; anything else (including the old `onnx` value) is `kokoro`. `tts_config.json` may set `onnx_model` (`fp32`/`int8`), `onnx_g2p` (`misaki`/`espeak`), and `onnx_provider` (`auto`/`cpu`/`cuda`). The PyTorch engine (`kokoro` package, `KPipeline`) was removed on 2026-11-07 after the in-game A/B test. `tools/tts_ab_test.py` compares the ONNX variants.
- The `qwen_voice_pro/` spike and the per-game one-off scripts in `tools/` were removed on 2026-11-07; `extract_menu_hints_generic.py` covers choice-hint extraction for any game.

## Configuration
- `TTS_ENGINE = "kokoro"`; tests set `TTS_ENGINE=mock`.
- `TTS_LANG = "en"` passed to backend.
- `TTS_PORT = 5050`; tests isolate with free ephemeral port.
- `TTS_VOICE = "af_heart"`; runtime can change voice with `SET_VOICE:<voice>`.
- Speed stored in `persistent.tts_speed`; runtime sends `SET_SPEED:<value>`.
- Language can change at runtime with `SET_LANG:<lang>`; the backend answers `PLAYBACK_DONE` when a line finishes.

## Cross-Refs
- Tests: [[02-test-tree.md#test-tree]]
- Decisions: [[04-decisions.md#decisions]]
- Glossary: [[05-glossary.md#glossary]]
