"""Kokoro via ONNX Runtime, escolha do motor e Python do backend."""
import ntpath
import os
import sys
import tempfile
import types
import unittest
from unittest import mock

import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "renpy_mod"))
import tts_engines  # noqa: E402
from tts_client_state import find_backend_python  # noqa: E402
from tts_protocol import resolve_engine_name  # noqa: E402


class FakeKokoro:
    instances = []

    def __init__(self):
        self.voices = {
            "af_heart": np.full((4,), 1.0, dtype=np.float32),
            "af_bella": np.full((4,), 3.0, dtype=np.float32),
            "am_onyx": np.full((4,), 5.0, dtype=np.float32),
        }
        self.calls = []

    @classmethod
    def from_session(cls, session, voices_path):
        instance = cls()
        instance.session = session
        instance.voices_path = voices_path
        FakeKokoro.instances.append(instance)
        return instance

    def get_voice_style(self, name):
        return self.voices[name]

    def create(self, text, voice, speed=1.0, lang="en-us", is_phonemes=False, trim=True):
        self.calls.append({"text": text, "voice": voice, "speed": speed, "lang": lang,
                           "is_phonemes": is_phonemes, "trim": trim})
        return np.ones(10, dtype=np.float32), 24000


class FakeG2P:
    def __call__(self, text):
        return "/" + text + "/", []


class OnnxPipelineTest(unittest.TestCase):
    def setUp(self):
        FakeKokoro.instances = []
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        for name in (tts_engines.ONNX_MODEL_FILES["int8"], tts_engines.ONNX_VOICES_FILE):
            with open(os.path.join(self.tmp.name, name), "wb") as handle:
                handle.write(b"x")

        self.sessions = []
        test = self

        class FakeOptions:
            intra_op_num_threads = 0
            inter_op_num_threads = 0
            enable_cpu_mem_arena = False
            enable_mem_pattern = False

            def __init__(self):
                self.config_entries = {}

            def add_session_config_entry(self, key, value):
                self.config_entries[key] = value

        class FakeRunOptions:
            def __init__(self):
                self.config_entries = {}

            def add_run_config_entry(self, key, value):
                self.config_entries[key] = value

        class FakeSession:
            def __init__(self, providers):
                self._providers = [p[0] if isinstance(p, tuple) else p for p in providers]
                self.run_calls = []

            def get_providers(self):
                return list(self._providers)

            def run(self, output_names, input_feed, run_options=None):
                self.run_calls.append(run_options)
                return []

        self.available_providers = ["CPUExecutionProvider"]
        self.preload_calls = []
        self.severity_calls = []
        self.fail_cuda_once = False

        def fake_session(path, sess_options=None, providers=None):
            test.sessions.append((path, sess_options, providers))
            prov_names = [p[0] if isinstance(p, tuple) else p for p in (providers or [])]
            if test.fail_cuda_once and "CUDAExecutionProvider" in prov_names:
                test.fail_cuda_once = False
                raise RuntimeError("CUDA init failed")
            return FakeSession(providers or ["CPUExecutionProvider"])

        fake_rt = types.ModuleType("onnxruntime")
        fake_rt.SessionOptions = FakeOptions
        fake_rt.RunOptions = FakeRunOptions
        fake_rt.InferenceSession = fake_session
        fake_rt.get_available_providers = lambda: list(test.available_providers)
        fake_rt.preload_dlls = lambda **kw: test.preload_calls.append(kw)
        fake_rt.set_default_logger_severity = lambda lvl: test.severity_calls.append(lvl)
        fake_ko = types.ModuleType("kokoro_onnx")
        fake_ko.Kokoro = FakeKokoro
        patcher = mock.patch.dict(sys.modules, {"onnxruntime": fake_rt, "kokoro_onnx": fake_ko})
        patcher.start()
        self.addCleanup(patcher.stop)
        env = mock.patch.dict(os.environ, {"TTS_THREADS": "2", "TTS_LOG_DIR": self.tmp.name})
        env.start()
        self.addCleanup(env.stop)

    def _pipeline(self, g2p="misaki", lang="a", provider=None):
        import tts_onnx_pipeline
        with mock.patch.object(tts_onnx_pipeline, "_make_misaki_g2p", lambda lang: FakeG2P() if lang in ("a", "b") else None):
            return tts_engines.OnnxPipeline(lang=lang, model="int8", g2p=g2p, onnx_dir=self.tmp.name, provider=provider)

    def test_session_uses_cpu_arena_no_spinning_and_thread_limit(self):
        self._pipeline()
        path, options, providers = self.sessions[0]
        self.assertTrue(path.endswith(tts_engines.ONNX_MODEL_FILES["int8"]))
        self.assertEqual(options.intra_op_num_threads, 2)
        self.assertEqual(options.inter_op_num_threads, 1)
        self.assertTrue(options.enable_cpu_mem_arena)
        self.assertTrue(options.enable_mem_pattern)
        self.assertEqual(options.config_entries.get("session.intra_op.allow_spinning"), "0")
        self.assertEqual(providers[0][0], "CPUExecutionProvider")
        self.assertEqual(providers[0][1].get("arena_extend_strategy"), "kSameAsRequested")

    def test_session_prefers_cuda_when_available_and_honors_cpu_override(self):
        self.available_providers = ["CUDAExecutionProvider", "CPUExecutionProvider"]
        pipe = self._pipeline()
        _path, _options, providers = self.sessions[0]
        self.assertEqual(providers[0][0], "CUDAExecutionProvider")
        self.assertEqual(providers[0][1].get("cudnn_conv_algo_search"), "DEFAULT")
        self.assertEqual(pipe.active_provider, "CUDAExecutionProvider")
        self.assertTrue(self.preload_calls)

        self.sessions.clear()
        cpu_pipe = self._pipeline(provider="cpu")
        self.assertEqual(self.sessions[0][2][0][0], "CPUExecutionProvider")
        self.assertEqual(cpu_pipe.active_provider, "CPUExecutionProvider")

    def test_session_falls_back_to_cpu_when_cuda_init_fails(self):
        self.available_providers = ["CUDAExecutionProvider", "CPUExecutionProvider"]
        self.fail_cuda_once = True
        pipe = self._pipeline()
        self.assertEqual(len(self.sessions), 2)
        self.assertEqual(self.sessions[1][2][0][0], "CPUExecutionProvider")
        self.assertEqual(pipe.active_provider, "CPUExecutionProvider")

    def test_long_comma_sentence_splits_into_clauses_for_faster_first_audio(self):
        pipe = self._pipeline()
        long_line = (
            "The meeting dragged on forever, my boss kept yelling at everyone in the room, "
            "and honestly I just want to lie down and forget about everything for a while"
        )
        chunks = list(pipe(long_line, voice="af_heart", speed=1.5))
        self.assertGreaterEqual(len(chunks), 2)
        self.assertTrue(all(len(text) <= 145 for text, _, _ in chunks))

    def test_misaki_phonemes_are_sent_per_sentence_with_clamped_speed(self):
        pipe = self._pipeline()
        chunks = list(pipe("Hi there. How are you?", voice="af_heart", speed=5.0))
        calls = FakeKokoro.instances[0].calls

        self.assertEqual(len(chunks), 2)
        self.assertEqual([c["text"] for c in calls], ["/Hi there./", "/How are you?/"])
        self.assertTrue(all(c["is_phonemes"] for c in calls))
        self.assertTrue(all(c["speed"] == 2.0 for c in calls))
        self.assertTrue(all(c["trim"] is False for c in calls))

    def test_espeak_mode_and_non_english_use_espeak_language(self):
        pipe = self._pipeline(g2p="espeak")
        list(pipe("Hello.", voice="af_heart"))
        pipe.set_lang("p")
        list(pipe("Ola.", voice="af_heart"))
        calls = FakeKokoro.instances[0].calls
        self.assertEqual([(c["is_phonemes"], c["lang"]) for c in calls], [(False, "en-us"), (False, "pt-br")])

    def test_blended_and_unknown_voices(self):
        with tempfile.TemporaryDirectory() as log_dir, \
                mock.patch.dict(os.environ, {"TTS_LOG_DIR": log_dir}):
            pipe = self._pipeline()
            list(pipe("Hi.", voice="af_heart,af_bella"))
            list(pipe("Hi.", voice="nope"))
            list(pipe("Hi.", voice="am_unknown_hero"))
            calls = FakeKokoro.instances[0].calls
            np.testing.assert_allclose(calls[0]["voice"], np.full((4,), 2.0))
            np.testing.assert_allclose(calls[1]["voice"], np.full((4,), 1.0))
            np.testing.assert_allclose(calls[2]["voice"], np.full((4,), 5.0))
            with open(os.path.join(log_dir, "tts_server.log"), "r", encoding="utf-8") as handle:
                log_text = handle.read()
            self.assertIn("nope", log_text)
            self.assertIn("am_unknown_hero", log_text)

    def test_missing_model_files_fail_with_clear_path(self):
        os.remove(os.path.join(self.tmp.name, tts_engines.ONNX_VOICES_FILE))
        with self.assertRaises(FileNotFoundError) as ctx:
            self._pipeline()
        self.assertIn(tts_engines.ONNX_VOICES_FILE, str(ctx.exception))


class OnnxOptionsTest(unittest.TestCase):
    def test_defaults_and_invalid_values_fall_back_to_fp32_misaki(self):
        with mock.patch.dict(os.environ, {"TTS_ONNX_MODEL": "", "TTS_ONNX_G2P": ""}):
            self.assertEqual(tts_engines.resolve_onnx_options(), ("fp32", "misaki"))
            self.assertEqual(tts_engines.resolve_onnx_options("FP32", "Espeak"), ("fp32", "espeak"))
            self.assertEqual(tts_engines.resolve_onnx_options("fp64", "x"), ("fp32", "misaki"))

    def test_onnx_dir_defaults_to_local_app_data(self):
        env = {"LOCALAPPDATA": "C:\\Users\\x\\AppData\\Local"}
        self.assertEqual(
            tts_engines.resolve_onnx_dir(env),
            os.path.join("C:\\Users\\x\\AppData\\Local", "UniversalKokoroTTS", "onnx"),
        )
        self.assertEqual(tts_engines.resolve_onnx_dir({"TTS_ONNX_DIR": " D:\\m "}), "D:\\m")


class EngineNameTest(unittest.TestCase):
    def test_only_kokoro_and_mock_exist_and_old_onnx_config_still_works(self):
        self.assertEqual(resolve_engine_name(None, None), "kokoro")
        self.assertEqual(resolve_engine_name("kokoro", "ONNX"), "kokoro")
        self.assertEqual(resolve_engine_name("kokoro", "torch"), "kokoro")
        self.assertEqual(resolve_engine_name(" Mock ", "onnx"), "mock")
        self.assertEqual(resolve_engine_name("kokoro", "mock"), "mock")


class BackendPythonTest(unittest.TestCase):
    LOCAL = "C:\\Users\\x\\AppData\\Local"

    def _find(self, existing=(), on_path=()):
        with mock.patch.object(os, "path", ntpath):
            return find_backend_python(
                {"LOCALAPPDATA": self.LOCAL},
                lambda p: p in existing,
                lambda name: name if name in on_path else None,
                "nt",
            )

    def test_dedicated_runtime_wins_over_global_python(self):
        runtime = ntpath.join(self.LOCAL, "UniversalKokoroTTS", "runtime", "Scripts", "pythonw.exe")
        self.assertEqual(self._find(existing={runtime}, on_path={"pythonw.exe"}), runtime)

    def test_falls_back_to_path_then_python312(self):
        self.assertEqual(self._find(on_path={"python.exe"}), "python.exe")
        py312 = ntpath.join(self.LOCAL, "Programs", "Python", "Python312", "python.exe")
        self.assertEqual(self._find(existing={py312}), py312)
        self.assertEqual(self._find(), "pythonw.exe")

    def test_non_windows_uses_python3(self):
        self.assertEqual(find_backend_python({}, lambda p: False, lambda n: None, "posix"), "python3")


if __name__ == "__main__":
    unittest.main()
