import os
import re
import unittest


ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TTS_MOD_PATH = os.path.join(ROOT_DIR, "renpy_mod", "tts_mod.rpy")


def read_client_module(filename):
    """Fonte de um modulo do cliente Ren'Py."""
    with open(os.path.join(ROOT_DIR, "renpy_mod", filename), "r", encoding="utf-8") as f:
        return f.read()


def _recording_thread(threads):
    """Dublê de ``threading.Thread`` que so registra: o teste decide quando rodar."""

    class RecordingThread:
        def __init__(self, target=None, args=(), daemon=None):
            self.target = target
            self.args = args
            self.daemon = daemon

        def start(self):
            threads.append(self)

    return RecordingThread


def _run_connect_threads(threads, ns):
    """Roda, na ordem, as threads de conexao registradas (menos o listener do socket)."""
    index = 0
    while index < len(threads):
        thread = threads[index]
        index += 1
        if thread.target is not ns["_tts_socket_listener"]:
            thread.target(*thread.args)


class TestRenpyStartupSafety(unittest.TestCase):
    def test_auto_connect_is_deferred_outside_init_block(self):
        with open(TTS_MOD_PATH, "r", encoding="utf-8") as f:
            source = f.read()

        init_match = re.search(r"init\s+(?:999|1000)\s+python(?:\s+in\s+\w+)?:\s*(.*)\Z", source, re.S)
        self.assertIsNotNone(init_match, "expected tts_mod.rpy to keep its init block")
        init_body = init_match.group(1)

        self.assertNotIn(
            "tts_connect(quiet=True)",
            init_body,
            "auto-connect must be deferred; calling tts_connect during init can crash renpy.notify",
        )
        self.assertIsNone(
            re.search(r"^\s+tts_start_callback\(\)\s*$", init_body, re.M),
            "tts_start_callback must stay deferred to start_callbacks, not executed inside init",
        )
        self.assertIn(
            "config.start_callbacks.append",
            source,
            "startup connect should be registered for post-init execution",
        )

    def test_notify_calls_go_through_safe_helper(self):
        with open(TTS_MOD_PATH, "r", encoding="utf-8") as f:
            source = f.read()

        direct_notify_calls = re.findall(r"(?<!def\s)renpy\.notify\(", source)
        self.assertEqual(
            [],
            direct_notify_calls,
            "use a safe notification helper instead of direct renpy.notify calls",
        )


class TestRenpyBackendLifecycle(unittest.TestCase):
    def _source(self):
        with open(TTS_MOD_PATH, "r", encoding="utf-8") as f:
            return f.read()

    def _module_source(self, filename):
        return read_client_module(filename)

    def _function_body(self, name):
        source = self._source()
        match = re.search(r"(?ms)^    def " + re.escape(name) + r"\([^)]*\):\n(.*?)(?=^    def |^    class |\Z)", source)
        self.assertIsNotNone(match, f"expected function {name} in tts_mod.rpy")
        return match.group(1)

    def test_tts_kill_sends_quit_before_closing_socket(self):
        body = self._function_body("tts_kill")

        self.assertIn('sendall(b"QUIT\\n")', body)
        self.assertLess(body.index('sendall(b"QUIT\\n")'), body.index("tts_state.sock.close()"))

    def test_tts_kill_waits_then_escalates_backend_process_shutdown(self):
        body = self._function_body("tts_kill")

        self.assertIn("tts_state.proc.terminate()", body)
        self.assertIn("tts_state.proc.wait", body)
        self.assertIn("tts_state.proc.kill()", body)
        self.assertLess(body.index("tts_state.proc.terminate()"), body.index("tts_state.proc.wait"))
        self.assertLess(body.index("tts_state.proc.wait"), body.index("tts_state.proc.kill()"))

    def test_socket_health_check_clears_bad_socket_reference(self):
        body = self._function_body("tts_connect")
        bad_socket_block = re.search(r"(?ms)if tts_state\.sock:.*?except.*?tts_state\.sock\s*=\s*None", body)

        self.assertIsNotNone(
            bad_socket_block,
            "failed socket health check must clear tts_state.sock before reconnecting",
        )

    def test_status_helper_reports_socket_process_and_speed(self):
        body = self._function_body("tts_status_message")

        self.assertIn("tts_state.sock", body)
        self.assertIn("tts_state.proc", body)
        self.assertIn("tts_state.speed", body)
        self.assertIn("socket=", body)
        self.assertIn("process=", body)
        self.assertIn("speed=", body)

    def test_renpy_startup_exposes_and_passes_configured_voice(self):
        source = self._source()

        self.assertIn('TTS_LANG = "a"', source)
        self.assertIn('TTS_VOICE = "af_heart"', source)
        self.assertIn("TTS_VOICE", source)
        self.assertIn("server_script, TTS_LANG, TTS_VOICE", source)

    def test_phone_callback_wrappers_preserve_custom_callbacks_and_speak_text(self):
        source = self._source()
        hooks = self._module_source("tts_client_hooks.py")

        self.assertIn("_tts_install_phone_callback_wrappers", source)
        self.assertIn("Phone_SendSound", source)
        self.assertIn("Phone_ReceiveSound", source)
        self.assertIn("original(event, interact=interact, **kwargs)", hooks)
        self.assertIn("on_text(extract_callback_text(kwargs))", hooks)

    def test_phone_callback_wrappers_patch_existing_function_references(self):
        hooks = self._module_source("tts_client_hooks.py")

        self.assertIn("patch_phone_callback_function", hooks)
        self.assertIn("types.FunctionType", hooks)
        self.assertIn("original.__code__ = patched.__code__", hooks)
        self.assertIn("setattr(store, name, patch_phone_callback_function(original, on_text))", hooks)

    def test_tts_speak_sends_stop_before_set_voice(self):
        body = self._module_source("tts_client_speech.py")

        self.assertIn('b"STOP\\n"', body)
        self.assertIn('"SET_VOICE:"', body)
        self.assertLess(body.index('b"STOP\\n"'), body.index('"SET_VOICE:"'))

    def test_gender_aware_voice_resolution(self):
        with open(os.path.join(ROOT_DIR, "renpy_mod", "tts_client_voice.py"), "r", encoding="utf-8") as f:
            source = f.read()
        self.assertIn("FEMALE_POOL", source)
        self.assertIn("MALE_POOL", source)

    def test_client_reads_the_backend_instance_token_from_the_status_file(self):
        body = self._function_body("_tts_backend_instance_token")

        self.assertIn("_tts_read_status()", body)
        self.assertIn("READY|", body)
        self.assertIn("tts_ready.txt", self._function_body("_tts_read_status"))

    def test_client_requests_the_instance_token_with_hello(self):
        body = self._function_body("_tts_send_hello")

        self.assertIn("HELLO", body)
        self.assertIn("sendall", body)

    def test_listener_rejects_a_backend_belonging_to_another_instance(self):
        body = self._function_body("_tts_socket_listener")

        self.assertIn("HELLO:", body)
        self.assertIn("expected_backend_token", body)

    def test_spawned_backend_token_is_captured_before_the_listener_starts(self):
        self.assertIn("_tts_open_socket(", self._function_body("tts_connect"))
        body = self._function_body("_tts_open_socket")

        self.assertIn("expected_backend_token", body)
        self.assertLess(body.index("_tts_send_hello"), body.index("_tts_socket_listener"))



    def test_quit_callback_registered_for_owned_backend_cleanup(self):
        source = self._source()
        self.assertIn("config.quit_callbacks.append(tts_shutdown)", source)
        self.assertIn("def tts_shutdown():", source)

    def test_spawn_passes_parent_pid_to_backend(self):
        body = self._function_body("tts_connect")
        self.assertIn('"--parent-pid"', body)
        self.assertIn("os.getpid()", body)

    def _exec_client_namespace(self, tmpdir, run_start_callbacks=True):
        import types
        from tests.test_tts_client_layout import _python_blocks

        source = self._source()
        blocks = _python_blocks(source)

        fake_config = types.SimpleNamespace(
            gamedir=tmpdir,
            basedir=tmpdir,
            all_character_callbacks=[],
            underlay=[],
            keymap={},
            start_callbacks=[],
            after_load_callbacks=[],
            quit_callbacks=[],
            overlay_screens=[],
            load_failed_label=None,
        )
        fake_persistent = types.SimpleNamespace(
            tts_auto_forward=False,
            tts_audio_enabled=True,
            tts_speed=1.25,
        )
        fake_renpy = types.SimpleNamespace(
            config=fake_config,
            persistent=fake_persistent,
            store=types.SimpleNamespace(_preferences=types.SimpleNamespace(afm_enable=False)),
            game=types.SimpleNamespace(script=None),
            Keymap=lambda **kw: kw,
            notify=lambda msg: None,
            substitute=lambda s: s,
            restart_interaction=lambda: None,
        )
        ns = {
            "renpy": fake_renpy,
            "config": fake_config,
            "persistent": fake_persistent,
            "_preferences": fake_renpy.store._preferences,
            "Action": object,
        }
        exec(blocks[0], ns)
        if run_start_callbacks:
            for callback in fake_config.start_callbacks:
                callback()
        return ns

    def test_init_execution_defers_backend_spawn_to_start_callback(self):
        import tempfile
        from unittest import mock

        spawned = []

        class RefusingSocket:
            def settimeout(self, t):
                pass
            def connect(self, addr):
                raise ConnectionRefusedError("offline")
            def close(self):
                pass

        threads = []
        with tempfile.TemporaryDirectory() as tmpdir, \
                mock.patch("subprocess.Popen", side_effect=lambda cmd, **kw: spawned.append(list(cmd))), \
                mock.patch("socket.socket", return_value=RefusingSocket()), \
                mock.patch("threading.Thread", _recording_thread(threads)), \
                mock.patch("time.sleep"):
            ns = self._exec_client_namespace(tmpdir, run_start_callbacks=False)
            self.assertEqual(spawned, [], "init block must not spawn backend or open sockets")
            for callback in ns["config"].start_callbacks:
                callback()
            self.assertEqual(spawned, [], "the start callback must not probe the port on the game thread")
            self.assertEqual([t.target for t in threads], [ns["tts_connect"]])
            _run_connect_threads(threads, ns)
            self.assertEqual(len(spawned), 1)

    def test_backend_error_is_shown_even_in_quiet_mode(self):
        """Backend que nao sobe (ex.: modelo ausente) precisa explicar por que o jogo esta mudo."""
        import tempfile
        from unittest import mock

        notes = []

        class ExitedProc:
            def poll(self):
                return 1

        class RefusingSocket:
            def settimeout(self, t):
                pass
            def connect(self, addr):
                raise ConnectionRefusedError("offline")
            def close(self):
                pass

        threads = []
        with tempfile.TemporaryDirectory() as tmpdir, \
                mock.patch("subprocess.Popen", return_value=ExitedProc()), \
                mock.patch("socket.socket", return_value=RefusingSocket()), \
                mock.patch("threading.Thread", _recording_thread(threads)), \
                mock.patch("time.sleep"):
            ns = self._exec_client_namespace(tmpdir, run_start_callbacks=False)
            ns["renpy"].notify = notes.append
            with open(os.path.join(tmpdir, "tts_ready.txt"), "w", encoding="utf-8") as handle:
                handle.write("ERROR|o modelo Kokoro nao carregou: rode o instalar.bat")
            real_kill = ns["tts_kill"]
            ns["tts_kill"] = lambda: None  # mantem o ERROR| que o backend acabou de publicar
            ns["tts_connect"](True)
            ns["tts_kill"] = real_kill
            _run_connect_threads(threads, ns)

        self.assertIn("TTS: o modelo Kokoro nao carregou: rode o instalar.bat", notes)

    def test_listener_closes_makefile_and_uses_shutdown_on_token_mismatch(self):
        import io
        import tempfile
        from unittest import mock

        events = []

        class FakeReader(io.StringIO):
            def close(self):
                events.append("reader_close")
                super().close()

        class FakeExternalSock:
            def __init__(self):
                self.sent = []
            def settimeout(self, t):
                pass
            def connect(self, addr):
                pass
            def sendall(self, data):
                self.sent.append(data)
            def makefile(self, mode="r"):
                return FakeReader("HELLO:other-game-token\n")
            def shutdown(self, how):
                events.append(("shutdown", how))
            def close(self):
                events.append("sock_close")

        with tempfile.TemporaryDirectory() as tmpdir, \
                mock.patch("socket.socket", return_value=FakeExternalSock()), \
                mock.patch("threading.Thread") as thread_cls:
            ns = self._exec_client_namespace(tmpdir, run_start_callbacks=False)
            ready_path = os.path.join(tmpdir, "tts_ready.txt")
            with open(ready_path, "w", encoding="utf-8") as handle:
                handle.write("READY|expected-local-token\n")
            ns["tts_state"].pending_speech = ("Wait for hello", "af_heart")

            fake_sock = FakeExternalSock()
            with mock.patch("socket.socket", return_value=fake_sock):
                thread_cls.return_value.start = lambda: None
                ns["tts_connect"](True)

            # While listener hasn't verified HELLO yet, pending_speech must NOT be flushed prematurely
            self.assertIsNotNone(ns["tts_state"].pending_speech)
            ns["_tts_socket_listener"](fake_sock)

            self.assertIn("reader_close", events)
            self.assertIn("sock_close", events)
            self.assertTrue(any(isinstance(e, tuple) and e[0] == "shutdown" for e in events))
            self.assertTrue(ns["tts_state"].stale_backend)

    def test_callback_speaks_identical_consecutive_lines_and_clears_captured_say(self):
        import tempfile
        from unittest import mock

        sent = []

        class FakeSock:
            def sendall(self, data):
                sent.append(data)

        with tempfile.TemporaryDirectory() as tmpdir:
            ns = self._exec_client_namespace(tmpdir, run_start_callbacks=False)
            ns["tts_state"].sock = FakeSock()
            ns["tts_state"].last_say_who = "Alice"
            ns["tts_state"].last_say_what = "Yes."

            ns["_tts_callback"]("begin", what="Yes.", who="Alice")
            self.assertIsNone(ns["tts_state"].last_say_what)
            self.assertIsNone(ns["tts_state"].last_say_who)
            ns["_tts_callback"]("end")
            ns["_tts_callback"]("begin", what="Yes.", who="Alice")

            spoken_lines = [line for line in b"".join(sent).splitlines() if line == b"Yes."]
            self.assertEqual(len(spoken_lines), 2)

    def test_concurrent_connect_calls_do_not_double_spawn_warming_backend(self):
        import tempfile
        from unittest import mock

        spawned = []

        class FakeProc:
            def poll(self):
                return None
            def terminate(self):
                spawned.append("terminated")
            def wait(self, timeout=None):
                events.append("proc_wait")
                if "proc_terminate" not in events:
                    raise TimeoutError("still shutting down")
                return 0
            def kill(self):
                spawned.append("killed")

        def fake_popen(cmd, **kwargs):
            spawned.append(list(cmd))
            return FakeProc()

        class RefusingSocket:
            def settimeout(self, t):
                pass
            def connect(self, addr):
                raise ConnectionRefusedError("warming")
            def close(self):
                pass

        threads = []
        with tempfile.TemporaryDirectory() as tmpdir,                 mock.patch("subprocess.Popen", side_effect=fake_popen),                 mock.patch("socket.socket", return_value=RefusingSocket()),                 mock.patch("threading.Thread", _recording_thread(threads)),                 mock.patch("time.sleep"):
            ns = self._exec_client_namespace(tmpdir)
            # So a thread de conexao do start callback; o retry fica pendente,
            # como um backend ainda aquecendo.
            threads[0].target(*threads[0].args)
            self.assertEqual(len([x for x in spawned if isinstance(x, list)]), 1)
            ns["tts_connect"](True)
            self.assertEqual(
                len([x for x in spawned if isinstance(x, list)]),
                1,
                "a warming backend must not be killed and respawned by a second tts_connect",
            )
            self.assertNotIn("terminated", spawned)

    def test_shutdown_kills_owned_backend_but_only_detaches_external_backend(self):
        import tempfile
        from unittest import mock

        events = []

        class FakeProc:
            def poll(self):
                return None
            def terminate(self):
                events.append("proc_terminate")
            def wait(self, timeout=None):
                events.append("proc_wait")
                if "proc_terminate" not in events:
                    raise TimeoutError("still shutting down")
                return 0
            def kill(self):
                events.append("proc_kill")

        class FakeSock:
            def sendall(self, data):
                events.append(("sendall", data))
            def close(self):
                events.append("sock_close")

        class RefusingSocket:
            def settimeout(self, t):
                pass
            def connect(self, addr):
                raise ConnectionRefusedError("offline")
            def close(self):
                pass

        threads = []
        with tempfile.TemporaryDirectory() as tmpdir,                 mock.patch("subprocess.Popen", return_value=FakeProc()),                 mock.patch("socket.socket", return_value=RefusingSocket()),                 mock.patch("threading.Thread", _recording_thread(threads)),                 mock.patch("time.sleep"):
            ns = self._exec_client_namespace(tmpdir)
            threads[0].target(*threads[0].args)  # conexao do start callback sobe o backend
            ns["tts_state"].sock = FakeSock()
            ns["tts_shutdown"]()
            self.assertIn(("sendall", b"QUIT\n"), events)
            self.assertIn("proc_terminate", events)

            events.clear()
            ns["tts_state"].proc = None
            ns["tts_state"].owns_backend = False
            ns["tts_state"].sock = FakeSock()
            ns["tts_shutdown"]()
            self.assertNotIn(("sendall", b"QUIT\n"), events)
            self.assertIn("sock_close", events)

    def test_start_callback_clears_stale_self_voicing_from_persistent(self):
        import tempfile
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmpdir, \
                mock.patch("threading.Thread"):
            ns = self._exec_client_namespace(tmpdir, run_start_callbacks=False)
            ns["_preferences"].self_voicing = True
            ns["tts_connect_async"] = lambda quiet=False: None
            for callback in ns["config"].start_callbacks:
                callback()
            self.assertFalse(ns["_preferences"].self_voicing)
            self.assertIn("'K_v': tts_connect_async", self._source())

    def test_start_callback_notifies_when_voice_map_json_is_corrupted(self):
        import tempfile
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmpdir, \
                mock.patch("threading.Thread"):
            with open(os.path.join(tmpdir, "voice_map.json"), "w", encoding="utf-8") as handle:
                handle.write("{invalid json")
            ns = self._exec_client_namespace(tmpdir, run_start_callbacks=False)
            ns["tts_connect_async"] = lambda quiet=False: None
            notices = []
            ns["renpy"].notify = notices.append
            for callback in ns["config"].start_callbacks:
                callback()
            self.assertTrue(any("voice_map.json" in msg for msg in notices), f"expected notify, got {notices}")

    def test_old_socket_listener_exit_does_not_clobber_reconnected_socket(self):
        import io
        import tempfile
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmpdir, \
                mock.patch("threading.Thread"):
            ns = self._exec_client_namespace(tmpdir, run_start_callbacks=False)
            state = ns["tts_state"]

            class ClosedSock(object):
                def makefile(self, mode):
                    return io.StringIO("")

            old_sock = ClosedSock()
            new_sock = object()
            state.sock = new_sock
            state.listening = True
            state.is_playing = True

            ns["_tts_socket_listener"](old_sock)

            self.assertIs(state.sock, new_sock)
            self.assertTrue(state.listening)
            self.assertTrue(state.is_playing)

    def test_tts_kill_waits_for_graceful_quit_before_terminating(self):
        import tempfile
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmpdir, \
                mock.patch("threading.Thread"):
            ns = self._exec_client_namespace(tmpdir, run_start_callbacks=False)
            state = ns["tts_state"]
            events = []

            class GracefulProc(object):
                def wait(self, timeout=None):
                    events.append(("wait", timeout))
                    return 0

                def terminate(self):
                    events.append(("terminate",))

                def kill(self):
                    events.append(("kill",))

            state.proc = GracefulProc()
            ns["tts_kill"]()

            self.assertEqual(len(events), 1)
            self.assertEqual(events[0][0], "wait")
            self.assertIsNone(state.proc)


class TestRenpyAutoForwardLifecycle(unittest.TestCase):
    def _source(self):
        with open(TTS_MOD_PATH, "r", encoding="utf-8") as f:
            return f.read()

    def _module_source(self, filename):
        return read_client_module(filename)

    def _function_body(self, name):
        source = self._source()
        match = re.search(r"(?ms)^    def " + re.escape(name) + r"\([^)]*\):\n(.*?)(?=^    def |^    class |^init python:|\Z)", source)
        self.assertIsNotNone(match, f"expected function {name} in tts_mod.rpy")
        return match.group(1)

    def test_no_problematic_afm_callback_blocking_auto_forward(self):
        source = self._source()
        self.assertNotIn(
            "config.afm_callback = _tts_afm_callback",
            source,
            "config.afm_callback must not be overridden with a function returning False, as Ren'Py cancels auto mode",
        )

    def test_tts_toggle_auto_synchronizes_preferences_and_forces_interaction_restart(self):
        body = self._module_source("tts_client_commands.py")
        self.assertIn("preferences.afm_enable", body)
        self.assertIn("preferences.afm_after_click", body)
        self.assertIn("preferences.afm_time", body)
        self.assertIn("restart_interaction()", body)

    def test_tts_toggle_auto_advances_immediately_if_not_playing(self):
        body = self._module_source("tts_client_commands.py")
        self.assertIn("auto_advance_flag", body)

    def test_auto_advance_action_synchronizes_quick_menu_and_respects_choice_screen(self):
        source = self._source()
        auto = self._module_source("tts_client_auto.py")
        self.assertIn("class TTSAutoAdvanceAction(Action):", source)
        self.assertIn('get_screen("choice")', auto)
        self.assertIn("end_interaction(True)", auto)
        self.assertIn("afm_after_click", auto)

    def test_screen_auto_button_accessible_regardless_of_socket(self):
        source = self._source()
        screen_match = re.search(r"(?ms)screen tts_auto_forward_checker\(\):.*?\Z", source)
        self.assertIsNotNone(screen_match)
        screen_body = screen_match.group(0)
        self.assertNotIn(
            "if tts_state.sock:\n        vbox:\n            xalign 0.99",
            screen_body,
            "Auto forward UI should not be hidden completely when socket is reconnecting or not yet initialized",
        )

    def test_tts_state_setstate_does_not_clobber_active_connection(self):
        with open(os.path.join(ROOT_DIR, "renpy_mod", "tts_client_state.py"), "r", encoding="utf-8") as f:
            source = f.read()
        self.assertIn("def __setstate__(self", source)
        setstate_match = re.search(r"(?ms)def __setstate__\(self, d\):.*?(?=def |\Z)", source)
        self.assertIsNotNone(setstate_match)
        setstate_body = setstate_match.group(0)
        self.assertIn("self.is_playing = False", setstate_body)

    def test_save_compat_hook_registered_and_safeguards_loads(self):
        source = self._source()
        hooks = self._module_source("tts_client_hooks.py")
        self.assertIn("_tts_install_save_compat_hook()", source)
        self.assertIn("def _tts_install_save_compat_hook():", source)
        self.assertIn('config.load_failed_label = "_after_load"', hooks)
        self.assertIn("script.has_label = compat_has_label", hooks)
        self.assertIn("script.lookup = compat_lookup", hooks)

    def test_auto_forward_watchdog_unfreezes_stuck_playback(self):
        auto = self._module_source("tts_client_auto.py")
        self.assertIn("speak_start_time", auto)
        self.assertIn("expected_duration", auto)
        self.assertIn("auto_advance_flag = True", auto)

    def test_toggle_auto_advances_if_audio_expired_or_stuck(self):
        body = self._module_source("tts_client_commands.py")
        self.assertIn("speak_start_time", body)
        self.assertIn("expected_duration", body)

    def test_keymap_covers_both_uppercase_and_lowercase_a(self):
        source = self._source()
        self.assertIn("'a': tts_toggle_auto", source)
        self.assertIn("'A': tts_toggle_auto", source)
        self.assertIn("'shift_K_a': tts_toggle_auto", source)
        self.assertIn("'K_a': tts_toggle_auto", source)
        self.assertIn("toggle_afm", source)

    def test_socket_disconnect_resets_is_playing(self):
        body = self._function_body("_tts_socket_listener")
        self.assertIn("tts_state.is_playing = False", body)

    def test_kokoro_engine_implements_stop_and_queue_drain(self):
        with open("renpy_mod/tts_engines.py", "r", encoding="utf-8") as f:
            engine_source = f.read()
        self.assertIn("def stop(self):", engine_source)
        stop_match = re.search(r"(?ms)class KokoroEngine.*?def stop\(self\):(.*?)(?=def |\Z)", engine_source)
        self.assertIsNotNone(stop_match, "KokoroEngine must implement stop()")
        stop_body = stop_match.group(1)
        self.assertIn("self.stop_flag = True", stop_body)
        self.assertIn('"STOP"', stop_body)

    def test_display_hook_installed_to_prevent_premature_renpy_say_advance(self):
        source = self._source()
        hooks = self._module_source("tts_client_hooks.py")
        self.assertIn("def _tts_install_display_hook():", source)
        self.assertIn("_tts_install_display_hook()", source)
        self.assertIn("renpy.display.tts", source)
        self.assertIn("is_active", hooks)

    def test_auto_advance_action_respects_post_playback_pause(self):
        auto = self._module_source("tts_client_auto.py")
        self.assertIn("playback_done_time", auto)

    def test_watchdog_uses_relaxed_timeout_to_never_cut_legitimate_speech(self):
        auto = self._module_source("tts_client_auto.py")
        # Deve usar no mínimo 30s ou 40s de tolerância para não cortar falas longas
        self.assertTrue(
            "30.0" in auto or "40.0" in auto,
            "Watchdog must have at least 30s tolerance to prevent cut-off",
        )


    def test_init_runs_in_isolated_store_so_imports_do_not_clobber_game_characters(self):
        """Imports como `import os` nao podem sobrescrever personagens do jogo (ex: `define os = Character(...)`)."""
        with open(TTS_MOD_PATH, "r", encoding="utf-8") as f:
            source = f.read()

        self.assertRegex(
            source,
            r"(?m)^init\s+999\s+python\s+in\s+_tts_mod:\s*$",
            "main init block must run in isolated `_tts_mod` store",
        )


if __name__ == "__main__":
    unittest.main()

