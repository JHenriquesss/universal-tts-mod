import abc
import atexit
from collections import OrderedDict
import os
import queue
import sys
import time

from tts_onnx_pipeline import (
    DEFAULT_KOKORO_VOICE, ESPEAK_LANGS, KOKORO_V1_VOICES, ONNX_DIR_PARTS,
    ONNX_G2P_MODES, ONNX_MODEL_FILES, ONNX_SPEED_RANGE, ONNX_VOICES_FILE,
    OnnxPipeline, _import_misaki, _log_engine, _make_misaki_g2p,
    resolve_onnx_dir, resolve_onnx_options,
)
from tts_protocol import clamp_speed, trim_working_set

# Vozes padrao suportadas pelo Kokoro ONNX v1.0 (54 vozes em voices-v1.0.bin).
DEFAULT_VOICE_MAP = {voice_name: voice_name for voice_name in KOKORO_V1_VOICES}

# Versao do modelo de sintese. Entra na chave do cache em disco (junto com a
# variante e a pronuncia): sem isso, uma troca de modelo continuaria servindo o
# audio antigo sem nenhum aviso.
MODEL_VERSION = "kokoro-v1.0-onnx"

# Cache efemero em RAM para rollback imediato: enxuto (~8 MB max) e sem escrita
# de .npy em disco durante a sessao (evita I/O e varredura do antivirus por fala).
SESSION_CACHE_MAX_FILES = 32
SESSION_CACHE_MAX_MB = 8
AUDIO_STREAM_IDLE_SECONDS = 15.0
_REGISTERED_CACHE_DIRS = set()


def get_available_voices(engine=None):
    kokoro_obj = getattr(getattr(engine, "pipeline", None), "kokoro", None)
    live_voices = getattr(kokoro_obj, "voices", None)
    if isinstance(live_voices, dict) and live_voices:
        return sorted(live_voices.keys())
    return list(DEFAULT_VOICE_MAP.keys())


def clear_cache_dir(cache_dir, remove_dir_if_empty=False):
    """Remove artefatos de audio (.npy/.wav) de ``cache_dir`` sem tocar outros arquivos."""
    if not cache_dir or not os.path.isdir(cache_dir):
        return 0
    removed = 0
    try:
        for name in os.listdir(cache_dir):
            if name.endswith((".npy", ".wav")):
                try:
                    os.remove(os.path.join(cache_dir, name))
                    removed += 1
                except OSError:
                    pass
        if remove_dir_if_empty and not os.listdir(cache_dir):
            try:
                os.rmdir(cache_dir)
            except OSError:
                pass
    except Exception as exc:
        _log_engine(f"Erro ao limpar cache efemero: {exc}")
    return removed


def _register_ephemeral_cache_cleanup(cache_dir):
    if not cache_dir:
        return
    normalized = os.path.normcase(os.path.abspath(cache_dir))
    if normalized in _REGISTERED_CACHE_DIRS:
        return
    _REGISTERED_CACHE_DIRS.add(normalized)
    atexit.register(clear_cache_dir, cache_dir, True)


class TTSEngine(abc.ABC):
    def __init__(self):
        self._player = None
        self._default_device_id = None
        self._cache_device()

    def _cache_device(self):
        try:
            import sounddevice as sd
            self._default_device_id = sd.default.device[1]
            _log_engine(f"Dispositivo de saída cacheado: {self._default_device_id}")
        except Exception as e:
            _log_engine(f"Erro ao cachear dispositivo: {e}")
            self._default_device_id = -1

    def set_player(self, player):
        self._player = player

    def _play(self, audio_data, samplerate):
        if self._player:
            self._player(audio_data, samplerate)
            return
        try:
            import sounddevice as sd
            dev = self._default_device_id if isinstance(self._default_device_id, int) and self._default_device_id >= 0 else None
            sd.stop()
            sd.play(audio_data, samplerate=samplerate, device=dev)
        except Exception as e:
            _log_engine(f"Erro na reprodução: {e}")

    @abc.abstractmethod
    def speak(self, text, voice=None, speed=1.0, cancelled=None):
        pass

    def stop(self):
        try:
            import sounddevice as sd
            sd.stop()
        except Exception:
            pass


class KokoroEngine(TTSEngine):
    """Kokoro-82M no ONNX Runtime, com fila de playback em streaming e cache de sessao."""

    ENGINE_LABEL = "Kokoro ONNX Engine"

    def __init__(self, lang="a", model=None, g2p=None, provider=None):
        super().__init__()
        self.audio_queue = queue.Queue()
        self.stop_flag = False
        self.on_playback_done = None
        self.load_error = None
        self._ram_cache = OrderedDict()
        self._ram_cache_bytes = 0
        self.onnx_model, self.onnx_g2p = resolve_onnx_options(model, g2p)

        try:
            _log_engine(f"Inicializando Kokoro ONNX (modelo={self.onnx_model}, pronuncia={self.onnx_g2p}, lang={lang})...")
            self.pipeline = OnnxPipeline(lang=lang, model=self.onnx_model, g2p=self.onnx_g2p, provider=provider)
            self.lang = lang
            self.samplerate = 24000

            # Cache efemero: zera restos de sessoes anteriores no boot para nao
            # acumular GBs em disco entre execucoes e registra limpeza na saida.
            cache_base = os.environ.get("TTS_CACHE_DIR") or os.environ.get("TTS_LOG_DIR") or os.path.dirname(os.path.abspath(__file__))
            self.cache_dir = os.path.join(cache_base, ".tts_cache")
            try:
                os.makedirs(self.cache_dir, exist_ok=True)
                removed = self.clear_cache()
                if removed:
                    _log_engine(f"Cache de sessao anterior limpo no boot ({removed} arquivos).")
                _register_ephemeral_cache_cleanup(self.cache_dir)
            except Exception:
                pass

            # Inicializa a thread de playback streaming
            import threading
            self.play_thread = threading.Thread(target=self._playback_worker, daemon=True)
            self.play_thread.start()

            # Descarta os buffers mortos do carregamento antes do jogo precisar da RAM.
            trim_working_set()
            active_ep = getattr(self.pipeline, "active_provider", "CPUExecutionProvider")
            _log_engine(f"{self.ENGINE_LABEL} carregada com sucesso (provider={active_ep}).")
        except Exception as e:
            _log_engine(f"Erro ao carregar Kokoro: {e}")
            self.load_error = str(e) or type(e).__name__
            self.pipeline = None

    def set_lang(self, lang):
        if not self.pipeline:
            return False
        if lang == getattr(self, "lang", None):
            return True
        _log_engine(f"KokoroEngine alterando idioma para: {lang}")
        try:
            # Troca so a pronuncia: a sessao do modelo e as vozes continuam carregadas.
            self.pipeline.set_lang(lang)
            self.lang = lang
            return True
        except Exception as e:
            _log_engine(f"Erro ao alterar idioma no KokoroEngine: {e}")
            return False

    def clear_cache(self, remove_dir_if_empty=False):
        ram_cache = getattr(self, "_ram_cache", None)
        if ram_cache is not None:
            ram_cache.clear()
            self._ram_cache_bytes = 0
        return clear_cache_dir(getattr(self, "cache_dir", None), remove_dir_if_empty=remove_dir_if_empty)

    def _prune_ram_cache(self, max_files, max_size_mb):
        ram_cache = getattr(self, "_ram_cache", None)
        if not ram_cache:
            return 0
        max_bytes = max_size_mb * 1024 * 1024
        removed = 0
        while ram_cache and (len(ram_cache) > max_files or getattr(self, "_ram_cache_bytes", 0) > max_bytes):
            _old_key, old_audio = ram_cache.popitem(last=False)
            self._ram_cache_bytes = max(0, getattr(self, "_ram_cache_bytes", 0) - getattr(old_audio, "nbytes", 0))
            removed += 1
        return removed

    def clean_cache(self, max_files=SESSION_CACHE_MAX_FILES, max_size_mb=SESSION_CACHE_MAX_MB):
        try:
            if getattr(self, "_ram_cache", None) is not None:
                return self._prune_ram_cache(max_files, max_size_mb)
            cache_dir = getattr(self, "cache_dir", None)
            if not cache_dir or not os.path.isdir(cache_dir):
                return 0
            entries, total_size, removed = [], 0, 0
            for name in os.listdir(cache_dir):
                if name.endswith((".npy", ".wav")):
                    p = os.path.join(cache_dir, name)
                    try:
                        st = os.stat(p)
                        entries.append((st.st_mtime, st.st_size, p))
                        total_size += st.st_size
                    except OSError:
                        pass
            max_bytes = max_size_mb * 1024 * 1024
            if len(entries) > max_files or total_size > max_bytes:
                entries.sort(key=lambda x: x[0])
                for _mtime, size, p in entries:
                    if len(entries) - removed <= max_files and total_size <= max_bytes:
                        break
                    try:
                        os.remove(p)
                        total_size -= size
                        removed += 1
                    except OSError:
                        pass
            return removed
        except Exception as e:
            _log_engine(f"Erro na limpeza de cache: {e}")
            return 0

    @staticmethod
    def _close_stream(stream):
        if stream is not None:
            try:
                stream.stop()
                stream.close()
            except Exception:
                pass
        return None

    def _ensure_stream(self, sd, stream):
        if stream is not None:
            if stream.active:
                return stream
            try:
                stream.start()
                return stream
            except Exception:
                stream = self._close_stream(stream)
        dev = self._default_device_id if isinstance(self._default_device_id, int) and self._default_device_id >= 0 else None
        try:
            stream = sd.OutputStream(samplerate=self.samplerate, channels=1, dtype="float32", device=dev)
            stream.start()
            return stream
        except Exception as dev_err:
            _log_engine(f"Dispositivo padrão falhou ({dev_err}), atualizando...")
            self._cache_device()
            stream = sd.OutputStream(samplerate=self.samplerate, channels=1, dtype="float32", device=None)
            stream.start()
            return stream

    def _playback_worker(self):
        import sounddevice as sd
        stream = None
        while True:
            try:
                try:
                    timeout = AUDIO_STREAM_IDLE_SECONDS if stream is not None else None
                    chunk = self.audio_queue.get(timeout=timeout)
                except queue.Empty:
                    stream = self._close_stream(stream)
                    continue

                if chunk is None:
                    stream = self._close_stream(stream)
                    break

                if isinstance(chunk, str) and chunk == "STOP":
                    if stream is not None:
                        try:
                            if stream.active:
                                stream.abort()
                        except Exception:
                            stream = self._close_stream(stream)
                    self.audio_queue.task_done()
                    continue

                if isinstance(chunk, str) and chunk == "FINISH_MARKER":
                    if not self.stop_flag:
                        time.sleep(0.15)
                        if not self.stop_flag and self.on_playback_done:
                            try:
                                self.on_playback_done()
                            except Exception:
                                pass
                    self.audio_queue.task_done()
                    continue

                if not self.stop_flag:
                    try:
                        stream = self._ensure_stream(sd, stream)
                        chunk_2d = chunk.reshape(-1, 1)
                        block_size = 2400  # 100ms em 24000Hz
                        for i in range(0, len(chunk_2d), block_size):
                            if self.stop_flag:
                                break
                            stream.write(chunk_2d[i:i + block_size])
                    except Exception as e:
                        _log_engine(f"Erro no playback_worker: {e}")
                        stream = self._close_stream(stream)
                self.audio_queue.task_done()
            except Exception as e:
                _log_engine(f"Erro no loop do playback_worker: {e}")
                stream = self._close_stream(stream)

    def stop(self):
        self.stop_flag = True
        try:
            while not self.audio_queue.empty():
                try:
                    self.audio_queue.get_nowait()
                    self.audio_queue.task_done()
                except Exception:
                    break
            self.audio_queue.put("STOP")
        except Exception:
            pass

    def _get_cache_key(self, text, voice=None, speed=1.0):
        import hashlib
        actual_voice = voice if voice and voice != "None" else DEFAULT_KOKORO_VOICE
        low, high = ONNX_SPEED_RANGE
        effective_speed = clamp_speed(speed, default=1.0, low=low, high=high)
        model_version = "{}-{}-{}".format(
            MODEL_VERSION, getattr(self, "onnx_model", "fp32"), getattr(self, "onnx_g2p", "misaki")
        )
        return hashlib.md5(f"{model_version}_{actual_voice}_{effective_speed:.2f}_{text}".encode("utf-8")).hexdigest()

    def _get_from_cache(self, cache_key):
        ram_cache = getattr(self, "_ram_cache", None)
        if ram_cache is not None and cache_key in ram_cache:
            ram_cache.move_to_end(cache_key)
            cached = ram_cache[cache_key]
            if len(cached) > 0:
                return cached
        cache_dir = getattr(self, "cache_dir", None)
        if cache_dir:
            cache_file = os.path.join(cache_dir, f"{cache_key}.npy")
            if os.path.isfile(cache_file):
                try:
                    import numpy as np
                    cached = np.load(cache_file)
                    if len(cached) > 0:
                        return cached
                except Exception as e:
                    _log_engine(f"Erro ao ler cache: {e}")
        return None

    def _save_to_cache(self, cache_key, audio_data):
        try:
            if getattr(self, "_ram_cache", None) is None:
                self._ram_cache = OrderedDict()
                self._ram_cache_bytes = 0
            old = self._ram_cache.pop(cache_key, None)
            if old is not None:
                self._ram_cache_bytes = max(0, self._ram_cache_bytes - getattr(old, "nbytes", 0))
            self._ram_cache[cache_key] = audio_data
            self._ram_cache_bytes += getattr(audio_data, "nbytes", 0)
        except Exception as ex:
            _log_engine(f"Erro ao salvar cache: {ex}")
            return
        self.clean_cache()

    def speak(self, text, voice=None, speed=1.0, cancelled=None):
        """Sintetiza e enfileira a fala.

        ``cancelled`` e chamado entre as frases: o servidor passa uma checagem
        da geracao do STOP, que continua valendo mesmo quando o STOP chegou
        antes deste metodo zerar o ``stop_flag``.
        """
        if not self.pipeline:
            print("[ERRO] Pipeline Kokoro nao inicializado!")
            return False

        def interrupted():
            return self.stop_flag or (cancelled is not None and cancelled())

        # Voz padrão se não for especificada
        actual_voice = voice if voice and voice != "None" else DEFAULT_KOKORO_VOICE

        self.stop_flag = False
        self.audio_queue.put("STOP")
        if interrupted():
            return False

        # 1. Checagem de cache da sessao (RAM LRU)
        cache_key = self._get_cache_key(text, actual_voice, speed)
        cached_audio = self._get_from_cache(cache_key)
        if cached_audio is not None:
            self.audio_queue.put(cached_audio)
            self.audio_queue.put("FINISH_MARKER")
            print(f"[CACHE HIT] Audio carregado instantaneamente ({actual_voice})")
            return True

        print(f"[*] Gerando audio (Voz: {actual_voice}, Speed: {speed})...")

        try:
            import numpy as np
            start_time = time.time()
            count = 0
            collected_chunks = []
            for _, _, audio in self.pipeline(text, voice=actual_voice, speed=speed, split_pattern=r'(?<=[.!?])\s+'):
                if interrupted():
                    break
                audio_np = np.asarray(audio, dtype=np.float32).reshape(-1)
                del audio
                if len(audio_np) > 0:
                    self.audio_queue.put(audio_np)
                    collected_chunks.append(audio_np)
                count += 1

            if interrupted():
                print(f"[STOP] Geracao interrompida ({count} segmentos antes do STOP)")
                return False

            self.audio_queue.put("FINISH_MARKER")
            elapsed = time.time() - start_time
            print(f"[OK] Geracao concluida em {elapsed:.2f}s ({count} segmentos)")

            # Salvar no cache se geração concluiu com sucesso
            if collected_chunks:
                full_audio = np.concatenate(collected_chunks)
                self._save_to_cache(cache_key, full_audio)

            return True
        except Exception as e:
            print(f"[ERRO] Falha na geracao Kokoro: {e}")
            _log_engine(f"Kokoro error (voice={actual_voice}, speed={speed}): {e}")
            # Sem o FINISH_MARKER o cliente que espera PLAYBACK_DONE trava no auto-advance.
            if not interrupted():
                self.audio_queue.put("FINISH_MARKER")
        return False

    def speak_to_file(self, text, output_path, voice=None, speed=1.0):
        """Sintetiza áudio e salva diretamente em arquivo (ex: OGG/WAV)."""
        if not self.pipeline:
            return False
        actual_voice = voice if voice and voice != "None" else DEFAULT_KOKORO_VOICE
        try:
            import numpy as np
            collected = [
                np.asarray(audio, dtype=np.float32).reshape(-1)
                for _, _, audio in self.pipeline(text, voice=actual_voice, speed=speed)
            ]
            if collected:
                import soundfile as sf
                full_audio = np.concatenate(collected)
                os.makedirs(os.path.dirname(os.path.abspath(output_path)), exist_ok=True)
                sf.write(output_path, full_audio, self.samplerate)
                return True
        except Exception as e:
            _log_engine(f"speak_to_file error: {e}")
        return False


def get_tts_engine(lang="a"):
    """Factory method para obter a engine Kokoro inicializada."""
    return KokoroEngine(lang=lang)


class MockEngine(TTSEngine):
    """Test-only engine selected by TTS_ENGINE=mock."""
    def __init__(self):
        self._player = None
        self._default_device_id = -1
        self.on_playback_done = None

    def speak(self, text, voice=None, speed=1.0, cancelled=None):
        if cancelled is not None and cancelled():
            return False
        if self.on_playback_done:
            try:
                self.on_playback_done()
            except Exception:
                pass
        return True

    def set_lang(self, lang):
        self.lang = lang
        _log_engine(f"MockEngine lang set to {lang}")
        return True

    def stop(self):
        # Sem audio real: nao carrega o PortAudio so para parar o nada.
        pass
