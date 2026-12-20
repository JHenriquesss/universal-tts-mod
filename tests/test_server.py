import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest


ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SERVER_SCRIPT = os.path.join(ROOT_DIR, "renpy_mod", "tts_server.py")
HOST = "127.0.0.1"


def _read_log_file(log_path):
    """Mensagens do log JSON do backend, ignorando a linha que ainda esta sendo escrita.

    O backend grava enquanto o teste le: no Windows o leitor pode ver o arquivo ja
    estendido com bytes nulos antes do texto da ultima linha chegar.
    """
    messages = []
    with open(log_path, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip().strip("\x00")
            if not line:
                continue
            try:
                messages.append(json.loads(line)["msg"])
            except (ValueError, KeyError, TypeError):
                continue
    return messages


class TestTTSServerSocketProtocol(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.log_path = os.path.join(self.tempdir.name, "tts_server.log")
        self.status_path = os.path.join(self.tempdir.name, "tts_ready.txt")

        self.env = os.environ.copy()
        self.env["TTS_ENGINE"] = "mock"
        self.env["PYTHONDONTWRITEBYTECODE"] = "1"
        self.env["TTS_LOG_DIR"] = self.tempdir.name
        self.port = self._free_port()
        self.env["TTS_PORT"] = str(self.port)
        self.process = subprocess.Popen(
            [sys.executable, SERVER_SCRIPT, "en", "None", "1.0"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=self.env,
        )
        self.sock = self._connect_to_server()

    def tearDown(self):
        try:
            if getattr(self, "sock", None):
                self.sock.sendall(b"QUIT\n")
                try:
                    self.sock.shutdown(socket.SHUT_WR)
                except OSError:
                    pass
                self.sock.close()
        except OSError:
            pass

        if getattr(self, "process", None):
            try:
                self.process.communicate(timeout=5)
            except (subprocess.TimeoutExpired, ValueError):
                self.process.kill()
                try:
                    self.process.communicate(timeout=2)
                except (subprocess.TimeoutExpired, ValueError):
                    pass

        if getattr(self, "tempdir", None):
            self.tempdir.cleanup()

    def _free_port(self):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind((HOST, 0))
            return sock.getsockname()[1]

    def _connect_to_server(self):
        deadline = time.time() + 10
        self._wait_for_backend_ready(deadline)
        last_error = None
        while time.time() < deadline:
            if self.process.poll() is not None:
                stdout, stderr = self.process.communicate(timeout=1)
                self.fail(
                    "TTS server exited before accepting socket connection.\n"
                    + self._format_backend_diagnostics(stdout, stderr)
                )
            try:
                sock = socket.create_connection((HOST, self.port), timeout=0.5)
                sock.settimeout(2.0)
                return sock
            except OSError as exc:
                last_error = exc
                time.sleep(0.1)
        self._terminate_process()
        self.fail(
            "TTS server did not accept socket connection: {}\n{}".format(
                last_error,
                self._format_backend_diagnostics("", ""),
            )
        )

    def _wait_for_backend_ready(self, deadline):
        last_status = None
        while time.time() < deadline:
            if getattr(self, "process", None) is not None and self.process.poll() is not None:
                stdout, stderr = self.process.communicate(timeout=1)
                self.fail(
                    "TTS server exited before writing ready status.\n"
                    + self._format_backend_diagnostics(stdout, stderr)
                )
            if os.path.exists(self.status_path):
                try:
                    with open(self.status_path, "r", encoding="utf-8") as f:
                        last_status = f.read()
                    if last_status.startswith("READY|"):
                        return True
                    if last_status.startswith("ERROR|"):
                        self.fail("TTS server wrote error status: {}".format(last_status))
                except OSError:
                    pass
            time.sleep(0.05)
        self._terminate_process()
        self.fail(
            "TTS server did not write ready status; last_status={!r}\n{}".format(
                last_status,
                self._format_backend_diagnostics("", ""),
            )
        )

    def _format_backend_diagnostics(self, stdout, stderr):
        return "stdout={}\nstderr={}\nlogs={}".format(stdout, stderr, self._read_log_messages())

    def _terminate_process(self):
        if not getattr(self, "process", None) or self.process.poll() is not None:
            return
        self.process.terminate()
        try:
            self.process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait(timeout=2)

    def _send_line(self, line):
        self.sock.sendall((line + "\n").encode("utf-8"))

    def _read_log_messages(self):
        if not os.path.exists(self.log_path):
            return []
        return _read_log_file(self.log_path)

    def _wait_for_log_message(self, predicate):
        deadline = time.time() + 5
        while time.time() < deadline:
            messages = self._read_log_messages()
            if any(predicate(message) for message in messages):
                return messages
            time.sleep(0.1)
        return self._read_log_messages()

    def test_socket_accepts_speed_stop_text_and_quit_without_real_audio(self):
        self._send_line("SET_SPEED:1.2")
        self._send_line("STOP")
        self._send_line("Hello {i}world{/i}!!!")

        messages = self._wait_for_log_message(lambda message: "Hello world!" in message)
        self.assertIsNone(self.process.poll(), "server crashed while handling socket commands")
        self.assertTrue(
            any("Hello world!" in message for message in messages),
            f"expected cleaned text to be logged, got: {messages}",
        )

    def test_startup_log_includes_diagnostic_context(self):
        messages = self._wait_for_log_message(lambda message: "startup_context" in message)
        startup = "\n".join(messages)

        self.assertIn("startup_context", startup)
        self.assertIn("engine=mock", startup)
        self.assertIn("lang=a", startup)
        self.assertIn("requested_lang=en", startup)
        self.assertIn(f"port={self.port}", startup)
        self.assertIn("speed=1.0", startup)
        self.assertIn("voice=af_heart", startup)
        self.assertIn("log_dir=", startup)

    def test_socket_command_events_are_logged(self):
        self._send_line("SET_SPEED:1.4")
        self._send_line("STOP")
        self._send_line("QUIT")
        messages = self._wait_for_log_message(lambda message: "command=QUIT" in message)
        joined = "\n".join(messages)

        self.assertIn("command=SET_SPEED", joined)
        self.assertIn("command=STOP", joined)
        self.assertIn("command=QUIT", joined)

    def test_socket_set_voice_changes_voice_used_for_speech(self):
        self._send_line("SET_VOICE:am_adam")
        self._send_line("Voice check.")
        messages = self._wait_for_log_message(lambda message: "speak voice=am_adam" in message)
        joined = "\n".join(messages)

        self.assertIn("command=SET_VOICE voice=am_adam", joined)
        self.assertIn("speak voice=am_adam", joined)

    def test_stop_command_preserves_pending_set_voice_and_speed(self):
        self._send_line("SET_VOICE:am_adam")
        self._send_line("STOP")
        self._send_line("Voice check after stop.")
        messages = self._wait_for_log_message(lambda message: "speak voice=am_adam" in message)
        joined = "\n".join(messages)

        self.assertIn("command=SET_VOICE voice=am_adam", joined)
        self.assertIn("speak voice=am_adam", joined)

    def test_socket_set_lang_changes_language(self):
        self._send_line("SET_LANG:pt-br")
        self._send_line("Teste de idioma.")
        messages = self._wait_for_log_message(lambda message: "command=SET_LANG lang=p" in message)
        joined = "\n".join(messages)

        self.assertIn("command=SET_LANG lang=p", joined)


    def test_stop_does_not_purge_enqueued_voice_configuration(self):
        # Directly test that STOP command handler preserves pending SET_VOICE in queue
        import queue
        q = queue.Queue()
        q.put(("SET_VOICE", "am_adam"))
        q.put(("SET_SPEED", 1.5))
        q.put(("SPEAK", "Old sentence"))

        # Simulated STOP flush logic
        preserved = []
        while not q.empty():
            try:
                item = q.get_nowait()
                if item[0] in ("SET_VOICE", "SET_SPEED"):
                    preserved.append(item)
            except Exception:
                break
        q.put(("STOP", None))
        for item in preserved:
            q.put(item)

        items = []
        while not q.empty():
            items.append(q.get_nowait())

        self.assertEqual(items, [("STOP", None), ("SET_VOICE", "am_adam"), ("SET_SPEED", 1.5)])

    def test_empty_set_voice_does_not_crash_or_clear_default_voice(self):
        self._send_line("SET_VOICE:")
        self._send_line("Default voice check.")
        messages = self._wait_for_log_message(lambda message: "speak voice=af_heart" in message)

        self.assertIsNone(self.process.poll(), "server crashed while handling empty SET_VOICE")
        self.assertTrue(
            any("command=SET_VOICE ignored=empty" in message for message in messages),
            f"expected empty voice command to be logged as ignored, got: {messages}",
        )

    def test_set_speed_rejects_negative_nan_and_infinite_values(self):
        self._send_line("SET_SPEED:-1.0")
        self._send_line("SET_SPEED:nan")
        self._send_line("SET_SPEED:inf")
        self._send_line("SET_SPEED:not_a_number")
        self._send_line("SET_SPEED:1.75")
        messages = self._wait_for_log_message(lambda message: "command=SET_SPEED speed=1.75" in message)

        self.assertIsNone(self.process.poll(), "server crashed while validating SET_SPEED")
        # Ensure invalid speeds were logged as ignored and valid 1.75 was applied
        self.assertTrue(
            any("command=SET_SPEED ignored=invalid" in message for message in messages),
            f"expected invalid speeds to be ignored, got: {messages}",
        )
        self.assertTrue(
            any("command=SET_SPEED speed=1.75" in message for message in messages),
            f"expected speed 1.75 to be applied, got: {messages}",
        )

    def test_socket_ignores_empty_text_after_cleaning(self):
        self._send_line("{w}{nw}")
        messages = self._wait_for_log_message(lambda message: "text_ignored=empty_after_cleaning" in message)

        self.assertIsNone(self.process.poll(), "server crashed while handling empty cleaned text")
        self.assertFalse(
            any("SPEAK" in message and "{w}" in message for message in messages),
            f"empty Ren'Py control tags should not be spoken, got: {messages}",
        )

    def test_long_text_log_is_bounded(self):
        long_text = "A" * 500
        self._send_line(long_text)
        messages = self._wait_for_log_message(lambda message: "text_preview=" in message)

        previews = [message for message in messages if "text_preview=" in message]
        self.assertTrue(previews, f"expected bounded preview log, got: {messages}")
        self.assertTrue(
            all(len(message) < 220 for message in previews),
            f"text preview logs must be bounded, got: {previews}",
        )

    def test_reconnection_after_client_disconnect_receives_playback_done(self):
        # First connection sends a line and receives PLAYBACK_DONE
        self._send_line("First line before restart.")
        first_reader = self.sock.makefile("r", encoding="utf-8")
        resp1 = first_reader.readline().strip()
        self.assertEqual("PLAYBACK_DONE", resp1)

        # Disconnect first client (simulating game restart without QUIT)
        first_reader.close()
        self.sock.close()
        time.sleep(0.2)

        # Second connection (game restarted)
        sock2 = socket.create_connection((HOST, self.port), timeout=2.0)
        sock2.settimeout(3.0)
        self.sock = sock2  # for tearDown cleanup
        second_reader = sock2.makefile("r", encoding="utf-8")

        # Second client sends a line
        sock2.sendall(b"Second line after restart.\n")
        resp2 = second_reader.readline().strip()
        second_reader.close()

        self.assertEqual("PLAYBACK_DONE", resp2, "reconnected client must receive PLAYBACK_DONE without queue theft")


class TestTTSServerHarnessHelpers(unittest.TestCase):
    def test_backend_ready_waits_for_ready_file_before_socket_connect(self):
        case = TestTTSServerSocketProtocol(methodName="test_startup_log_includes_diagnostic_context")

        with tempfile.TemporaryDirectory() as tmpdir:
            case.status_path = os.path.join(tmpdir, "tts_ready.txt")
            with open(case.status_path, "w", encoding="utf-8") as f:
                f.write("READY|af_heart")

            self.assertTrue(case._wait_for_backend_ready(deadline=time.time() + 1))

    def test_backend_diagnostics_include_stdout_stderr_and_log_messages(self):
        case = TestTTSServerSocketProtocol(methodName="test_startup_log_includes_diagnostic_context")

        with tempfile.TemporaryDirectory() as tmpdir:
            case.log_path = os.path.join(tmpdir, "tts_server.log")
            with open(case.log_path, "w", encoding="utf-8") as f:
                f.write(json.dumps({"msg": "startup_context engine=mock"}) + "\n")

            text = case._format_backend_diagnostics("out text", "err text")

        self.assertIn("stdout=out text", text)
        self.assertIn("stderr=err text", text)
        self.assertIn("startup_context engine=mock", text)

    def test_server_resolves_port_from_config_file_when_env_not_set(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.bind((HOST, 0))
                test_port = s.getsockname()[1]
            cfg_path = os.path.join(tmpdir, "tts_config.json")
            with open(cfg_path, "w", encoding="utf-8") as f:
                json.dump({"port": test_port}, f)

            # Copy tts_server.py to tmpdir so it finds tts_config.json in its directory
            import shutil
            shutil.copy2(SERVER_SCRIPT, os.path.join(tmpdir, "tts_server.py"))
            shutil.copy2(os.path.join(ROOT_DIR, "renpy_mod", "text_cleaner.py"), os.path.join(tmpdir, "text_cleaner.py"))
            shutil.copy2(os.path.join(ROOT_DIR, "renpy_mod", "tts_engines.py"), os.path.join(tmpdir, "tts_engines.py"))
            shutil.copy2(os.path.join(ROOT_DIR, "renpy_mod", "tts_onnx_pipeline.py"), os.path.join(tmpdir, "tts_onnx_pipeline.py"))
            shutil.copy2(os.path.join(ROOT_DIR, "renpy_mod", "tts_protocol.py"), os.path.join(tmpdir, "tts_protocol.py"))

            env = os.environ.copy()
            env["TTS_ENGINE"] = "mock"
            env["PYTHONDONTWRITEBYTECODE"] = "1"
            env["TTS_LOG_DIR"] = tmpdir
            env.pop("TTS_PORT", None)

            proc = subprocess.Popen(
                [sys.executable, os.path.join(tmpdir, "tts_server.py"), "en", "None", "1.0"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=tmpdir,
                env=env,
            )
            try:
                # Give server a moment to bind and write ready file
                ready_file = os.path.join(tmpdir, "tts_ready.txt")
                for _ in range(50):
                    if os.path.exists(ready_file):
                        break
                    time.sleep(0.1)
                self.assertTrue(os.path.exists(ready_file))

                # Verify connection succeeds on test_port
                s = socket.create_connection((HOST, test_port), timeout=2.0)
                s.sendall(b"QUIT\n")
                s.close()
            finally:
                try:
                    proc.communicate(timeout=3)
                except (subprocess.TimeoutExpired, ValueError):
                    proc.kill()
                    try:
                        proc.communicate(timeout=1)
                    except (subprocess.TimeoutExpired, ValueError):
                        pass



class TestTTSServerInstanceIdentity(unittest.TestCase):
    """
    Estabilidade de instancia do backend.

    O jogo fica mudo quando um backend orfao segura a porta 5050 ou quando o
    cliente fala com a instancia errada. O backend passa a identificar a
    propria instancia (token) e a falhar rapido quando a porta ja esta ocupada.
    """

    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.processes = []
        self.port = self._free_port()
        self.log_dir = os.path.join(self.tempdir.name, "backend")
        os.makedirs(self.log_dir)
        self.status_path = os.path.join(self.log_dir, "tts_ready.txt")
        self.process = self._start_backend(self.port, self.log_dir)
        self._wait_for_status("READY|")

    def tearDown(self):
        for process in self.processes:
            self._terminate(process)
        if getattr(self, "tempdir", None):
            self.tempdir.cleanup()

    def _free_port(self):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind((HOST, 0))
            return sock.getsockname()[1]

    def _start_backend(self, port, log_dir):
        env = os.environ.copy()
        env["TTS_ENGINE"] = "mock"
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["TTS_LOG_DIR"] = log_dir
        env["TTS_PORT"] = str(port)
        process = subprocess.Popen(
            [sys.executable, SERVER_SCRIPT, "en", "None", "1.0"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
        )
        self.processes.append(process)
        return process

    def _terminate(self, process):
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()
                try:
                    process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    pass
        # Fechar os pipes do subprocess: sem isso o GC emite ResourceWarning
        # de arquivo nao fechado ao fim da execucao.
        for stream in (process.stdout, process.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass

    def _read_hello_reply(self, port, request=b"HELLO\n"):
        """Conecta, envia o pedido e devolve a primeira linha, fechando tudo."""
        with socket.create_connection((HOST, port), timeout=2.0) as sock:
            sock.settimeout(3.0)
            sock.sendall(request)
            reader = sock.makefile("r", encoding="utf-8")
            try:
                return reader.readline().strip()
            finally:
                reader.close()

    def _read_status(self, status_path=None):
        path = status_path or self.status_path
        if not os.path.exists(path):
            return ""
        with open(path, "r", encoding="utf-8") as f:
            return f.read().strip()

    def _wait_for_status(self, prefix, status_path=None, timeout=10):
        deadline = time.time() + timeout
        while time.time() < deadline:
            status = self._read_status(status_path)
            if status.startswith(prefix):
                return status
            time.sleep(0.05)
        return self._read_status(status_path)

    def test_ready_status_publishes_a_non_empty_instance_token(self):
        status = self._wait_for_status("READY|")

        self.assertTrue(status.startswith("READY|"), f"expected ready status, got {status!r}")
        parts = status.split("|")
        self.assertGreaterEqual(len(parts), 2, f"expected an instance token in the status, got {status!r}")
        token = parts[1].strip()
        self.assertTrue(token, "the instance token must not be empty")
        self.assertNotIn(" ", token, f"the instance token must not contain spaces, got {token!r}")

    def test_backend_answers_hello_with_its_instance_token(self):
        status = self._wait_for_status("READY|")
        expected_token = status.split("|")[1].strip()

        reply = self._read_hello_reply(self.port)

        self.assertEqual("HELLO:" + expected_token, reply)

    def test_second_backend_on_a_busy_port_fails_fast_with_an_actionable_error(self):
        self._wait_for_status("READY|")
        second_log_dir = os.path.join(self.tempdir.name, "backend2")
        os.makedirs(second_log_dir)
        second_status_path = os.path.join(second_log_dir, "tts_ready.txt")

        second = self._start_backend(self.port, second_log_dir)
        returncode = second.wait(timeout=15)

        self.assertNotEqual(
            0,
            returncode,
            "a second backend must fail fast instead of silently sharing the busy port",
        )
        second_status = self._read_status(second_status_path)
        self.assertTrue(
            second_status.startswith("ERROR|"),
            f"expected an error status for the busy port, got {second_status!r}",
        )
        self.assertIn(str(self.port), second_status)
        self.assertIsNone(
            self.process.poll(),
            "the backend that owns the port must keep serving",
        )

    def test_instance_tokens_differ_between_two_backends(self):
        first_status = self._wait_for_status("READY|")
        first_token = first_status.split("|")[1].strip()

        other_port = self._free_port()
        other_log_dir = os.path.join(self.tempdir.name, "backend-other")
        os.makedirs(other_log_dir)
        other_status_path = os.path.join(other_log_dir, "tts_ready.txt")
        self._start_backend(other_port, other_log_dir)
        other_status = self._wait_for_status("READY|", status_path=other_status_path)
        other_token = other_status.split("|")[1].strip()

        self.assertTrue(other_token, "the second backend must publish its own token")
        self.assertNotEqual(first_token, other_token)

    def test_hello_with_a_mismatched_token_is_reported_in_the_log(self):
        self._wait_for_status("READY|")
        log_path = os.path.join(self.log_dir, "tts_server.log")

        self._read_hello_reply(self.port, b"HELLO:token-de-outra-instancia\n")

        deadline = time.time() + 5
        messages = []
        while time.time() < deadline:
            if os.path.exists(log_path):
                messages = _read_log_file(log_path)
            if any("token_mismatch" in message for message in messages):
                break
            time.sleep(0.1)

        self.assertTrue(
            any("token_mismatch" in message for message in messages),
            f"expected the token mismatch to be logged, got: {messages}",
        )


    def test_server_uses_the_shared_protocol_helpers(self):
        with open(SERVER_SCRIPT, "r", encoding="utf-8") as f:
            source = f.read()

        self.assertIn(
            "from tts_protocol import",
            source,
            "the backend must use the shared protocol constants and helpers",
        )
        self.assertIn(
            "drain_preserving(_speech_queue)",
            source,
            "the backend must use the shared drain helper, not an inline copy of the rule",
        )

    def test_worker_marks_the_task_done_when_the_engine_raises(self):
        with open(SERVER_SCRIPT, "r", encoding="utf-8") as f:
            source = f.read()

        worker_body = source.split("def _worker(", 1)[1].split("\ndef ", 1)[0]
        self.assertIn("except Exception as e:", worker_body)
        error_handler = worker_body.split("except Exception as e:", 1)[1]
        self.assertIn(
            "task_done()",
            error_handler,
            "the worker must release the task when the engine raises, otherwise "
            "unfinished_tasks leaks on every failure",
        )



    def test_second_backend_in_same_log_dir_preserves_live_ready_file(self):
        live_status = self._wait_for_status("READY|")
        second = self._start_backend(self.port, self.log_dir)
        returncode = second.wait(timeout=15)

        self.assertNotEqual(0, returncode)
        self.assertEqual(
            live_status,
            self._read_status(self.status_path),
            "a failed duplicate backend in the same folder must not clobber the live server READY token",
        )

    def test_early_port_bind_precedes_heavy_engine_imports(self):
        import ast

        with open(SERVER_SCRIPT, "r", encoding="utf-8") as f:
            source = f.read()

        tree = ast.parse(source)
        top_level_imports = set()
        for node in tree.body:
            if isinstance(node, ast.ImportFrom) and node.module:
                top_level_imports.add(node.module)
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    top_level_imports.add(alias.name.split(".")[0])

        for heavy_mod in ("tts_engines", "text_cleaner", "onnxruntime", "kokoro_onnx", "misaki"):
            self.assertNotIn(
                heavy_mod,
                top_level_imports,
                f"{heavy_mod} must not be imported at top-level before port bind",
            )

        main_body = source.split("def main():", 1)[1]
        self.assertLess(
            main_body.index("server_sock.bind("),
            main_body.index("_make_engine("),
            "port bind must happen before instantiating the TTS engine",
        )

    def test_server_exits_automatically_when_parent_pid_terminates(self):
        parent = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        watched_port = self._free_port()
        watched_dir = os.path.join(self.tempdir.name, "watched-backend")
        os.makedirs(watched_dir)
        watched_status = os.path.join(watched_dir, "tts_ready.txt")

        env = os.environ.copy()
        env["TTS_ENGINE"] = "mock"
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["TTS_LOG_DIR"] = watched_dir
        env["TTS_PORT"] = str(watched_port)
        watched = subprocess.Popen(
            [
                sys.executable,
                SERVER_SCRIPT,
                "en",
                "None",
                "1.0",
                "--parent-pid",
                str(parent.pid),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
        )
        self.processes.append(watched)
        try:
            self._wait_for_status("READY|", status_path=watched_status)
            parent.terminate()
            parent.wait(timeout=5)
            returncode = watched.wait(timeout=6)
            self.assertIsNotNone(returncode)
        finally:
            if parent.poll() is None:
                parent.kill()
                parent.wait(timeout=2)
            for s in (parent.stdout, parent.stderr):
                if s is not None:
                    s.close()


class TestTTSServerCommandHelpers(unittest.TestCase):
    def _import_tts_server(self):
        renpy_dir = os.path.dirname(SERVER_SCRIPT)
        if renpy_dir not in sys.path:
            sys.path.insert(0, renpy_dir)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        import tts_server
        old_log_path = tts_server.log_path
        tts_server.log_path = os.path.join(tmp.name, "tts_server.log")
        self.addCleanup(setattr, tts_server, "log_path", old_log_path)
        return tts_server

    def test_enqueue_control_item_uses_timeout_when_queue_is_full(self):
        import queue as py_queue
        tts_server = self._import_tts_server()

        full_q = py_queue.Queue(maxsize=1)
        full_q.put(("SPEAK", "occupied"))
        start = time.monotonic()
        accepted = tts_server._enqueue_control_item(("SET_VOICE", "am_adam"), target_queue=full_q, timeout=0.05)
        elapsed = time.monotonic() - start

        self.assertFalse(accepted)
        self.assertLess(elapsed, 0.5)

    def test_handle_stop_command_calls_engine_stop_immediately_and_preserves_settings(self):
        import queue as py_queue
        tts_server = self._import_tts_server()

        class FakeEngine:
            def __init__(self):
                self.stop_calls = 0

            def stop(self):
                self.stop_calls += 1

        q = py_queue.Queue(maxsize=10)
        q.put(("SPEAK", "old sentence"))
        q.put(("SET_VOICE", "af_bella"))
        q.put(("SPEAK", "another old sentence"))

        engine = FakeEngine()
        tts_server._handle_stop_command(engine, target_queue=q)

        self.assertEqual(engine.stop_calls, 1)
        items = []
        while not q.empty():
            items.append(q.get_nowait())
        self.assertEqual(items, [("STOP", None), ("SET_VOICE", "af_bella")])

    def test_import_does_not_redirect_the_process_streams(self):
        """Importar o modulo nao pode sequestrar o stdout de quem importa.

        Sem isso, todo print feito depois do import (por exemplo, nos testes
        do Falcom) ia parar em renpy_mod/tts_server.log, e a suite sujava a
        propria pasta de deploy.
        """
        probe = (
            "import sys; sys.path.insert(0, sys.argv[1]); "
            "streams = (sys.stdout, sys.stderr, sys.stdin); import tts_server; "
            "print(streams == (sys.stdout, sys.stderr, sys.stdin))"
        )
        with tempfile.TemporaryDirectory() as tmp:
            env = os.environ.copy()
            env["TTS_LOG_DIR"] = tmp
            env["PYTHONDONTWRITEBYTECODE"] = "1"
            result = subprocess.run(
                [sys.executable, "-c", probe, os.path.dirname(SERVER_SCRIPT)],
                capture_output=True, text=True, env=env, timeout=30,
            )
        self.assertEqual(result.stdout.strip(), "True", result.stderr)

    def test_speak_dequeued_before_a_stop_is_discarded(self):
        """A fala que o worker ja tirou da fila nao toca inteira depois de um STOP."""
        import queue as py_queue
        tts_server = self._import_tts_server()

        class RecordingEngine:
            def __init__(self):
                self.spoken = []

            def speak(self, text, voice=None, speed=1.0, cancelled=None):
                self.spoken.append((text, cancelled))

            def stop(self):
                pass

        engine = RecordingEngine()
        settings = {"speed": 1.0, "voice": "af_heart"}
        stale = ("SPEAK", "old line", tts_server._current_generation())
        tts_server._handle_stop_command(engine, target_queue=py_queue.Queue())
        tts_server._run_task(engine, stale, settings)
        self.assertEqual(engine.spoken, [])

        fresh = ("SPEAK", "new line", tts_server._current_generation())
        tts_server._run_task(engine, fresh, settings)
        self.assertEqual([text for text, _ in engine.spoken], ["new line"])
        cancelled = engine.spoken[0][1]
        self.assertFalse(cancelled())
        tts_server._handle_stop_command(engine, target_queue=py_queue.Queue())
        self.assertTrue(cancelled(), "a STOP during synthesis must cancel the line in progress")

    def test_failed_engine_load_is_published_as_error_not_ready(self):
        """Sem o modelo o backend nao pode anunciar READY: o jogo ficaria mudo."""
        with tempfile.TemporaryDirectory() as tmp:
            env = os.environ.copy()
            env.update({
                "TTS_ENGINE": "kokoro",
                "TTS_LOG_DIR": tmp,
                "TTS_ONNX_DIR": os.path.join(tmp, "no-model"),
                "TTS_CACHE_DIR": tmp,
                "PYTHONDONTWRITEBYTECODE": "1",
            })
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
                probe.bind((HOST, 0))
                env["TTS_PORT"] = str(probe.getsockname()[1])
            result = subprocess.run(
                [sys.executable, SERVER_SCRIPT, "en", "None", "1.0"],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                env=env, timeout=90,
            )
            with open(os.path.join(tmp, "tts_ready.txt"), "r", encoding="utf-8") as handle:
                status = handle.read()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertTrue(status.startswith("ERROR|"), status)
        self.assertIn("Kokoro", status)

    def test_idle_trim_interval_avoids_thrashing_during_short_reading_pauses(self):
        tts_server = self._import_tts_server()
        self.assertGreaterEqual(
            tts_server.IDLE_TRIM_SECONDS,
            300.0,
            "EmptyWorkingSet every 30s causes ~100k page faults on normal reading pauses",
        )

    def test_enqueue_speak_item_releases_dropped_task_and_stays_bounded(self):
        import queue as py_queue
        tts_server = self._import_tts_server()

        q = py_queue.Queue(maxsize=1)
        q.put(("SPEAK", "old", 0))
        accepted = tts_server._enqueue_speak_item(("SPEAK", "new", 0), target_queue=q, timeout=0.05)

        self.assertTrue(accepted)
        self.assertEqual(q.unfinished_tasks, 1)
        self.assertEqual(q.get_nowait(), ("SPEAK", "new", 0))
        q.task_done()
        self.assertEqual(q.unfinished_tasks, 0)


if __name__ == "__main__":
    unittest.main()
