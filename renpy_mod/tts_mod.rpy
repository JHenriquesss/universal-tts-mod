# TTS MOD - VERSÃO FINAL (CARREGAMENTO TARDIO)
# Usamos init 999 in _tts_mod para nao colidir com personagens do jogo (ex.: os)
init 999 python in _tts_mod:
    import atexit, os, socket, subprocess, sys, threading, time
    config = renpy.config
    persistent = getattr(renpy.store, "persistent", None) or getattr(renpy, "persistent", None)
    _preferences = getattr(renpy.store, "_preferences", None)

    # Os modulos do cliente ficam ao lado do tts_mod.rpy na pasta game/. O
    # Ren'Py nem sempre coloca essa pasta no sys.path, entao ela e adicionada
    # aqui antes dos imports.
    _tts_client_dir = getattr(renpy.config, "gamedir", None)
    if _tts_client_dir and _tts_client_dir not in sys.path:
        sys.path.insert(0, _tts_client_dir)

    from tts_client_state import TTSState, find_backend_python
    from tts_client_voice import BF_NAME_KEYS, PLAYER_NAME_KEYS, clean_speaker_name, collect_context_names, resolve_voice
    from tts_client_hooks import current_say_text, current_say_who, extract_callback_text, install_display_hook, install_phone_callback_wrappers, install_save_compat_hook, install_say_capture, resolve_say_text, resolve_say_who
    from tts_client_auto import AutoAdvanceController
    from tts_client_speech import speak
    from tts_client_commands import decrease_speed, increase_speed, send_speed, toggle_audio, toggle_auto

    TTS_ENGINE = "kokoro"
    TTS_LANG = "a"
    TTS_VOICE = "af_heart"
    TTS_PORT = 5050

    tts_state = TTSState(persistent=persistent, default_voice=TTS_VOICE, config=renpy.config)
    _tts_connect_lock = threading.Lock()

    # O callback de personagem do Ren'Py 7 nao entrega o texto da fala, entao
    # o say do jogo e envolto para registrar a linha antes de ela ser exibida.
    install_say_capture(tts_state, renpy)

    def _tts_read_status():
        """Conteudo do tts_ready.txt do backend ("READY|token|vozes" ou "ERROR|motivo")."""
        try:
            with open(os.path.join(renpy.config.gamedir, "tts_ready.txt"), "r", encoding="utf-8") as f:
                return f.read().strip()
        except Exception:
            return ""

    def _tts_backend_instance_token():
        """Le o token de instancia publicado pelo backend no arquivo de prontidao."""
        status = _tts_read_status()
        return (status.split("|")[1].strip() or None) if status.startswith("READY|") else None

    def _tts_backend_error():
        """Motivo publicado por um backend que nao conseguiu subir (ex.: modelo ausente)."""
        status = _tts_read_status()
        return status[6:].strip() if status.startswith("ERROR|") else None

    def _tts_send_hello(sock, expected_token=None):
        """Pede ao backend o token da instancia corrente (comando HELLO)."""
        try:
            payload = "HELLO:" + expected_token if expected_token else "HELLO"
            sock.sendall((payload + "\n").encode("utf-8"))
        except Exception:
            pass
        return expected_token

    def _tts_close_socket(sock):
        if not sock:
            return
        for method in ("shutdown", "close"):
            try:
                getattr(sock, method)(socket.SHUT_RDWR) if method == "shutdown" else getattr(sock, method)()
            except Exception:
                pass

    def _tts_flush_pending_speech():
        pending = getattr(tts_state, "pending_speech", None)
        if pending and tts_state.sock and getattr(tts_state, "tts_audio_enabled", True):
            tts_state.pending_speech = None
            speak(tts_state, pending[0], pending[1], TTS_VOICE, renpy.substitute, tts_notify)

    def _tts_socket_listener(sock):
        f = None
        try:
            f = sock.makefile('r')
            expected_token = getattr(tts_state, "expected_backend_token", None)
            while tts_state.listening:
                line = f.readline()
                if not line:
                    if tts_state.listening and getattr(tts_state, "tts_audio_enabled", True):
                        tts_notify("TTS: Conexão encerrada pelo servidor.")
                    break
                line = line.strip()
                if line.startswith("HELLO:"):
                    remote_token = line[6:].strip()
                    tts_state.backend_token = remote_token
                    if expected_token and remote_token and remote_token != expected_token:
                        tts_notify("TTS: outra instancia do backend esta na porta. Pressione v para reconectar.")
                        tts_state.stale_backend = True
                        tts_state.sock = None
                        tts_state.listening = False
                        _tts_close_socket(sock)
                        return
                    _tts_flush_pending_speech()
                    continue
                if line == "PLAYBACK_DONE":
                    tts_state.is_playing = False
                    tts_state.playback_done_time = time.time()
                    auto_active = getattr(tts_state, "auto_forward", False) or getattr(renpy.store._preferences, "afm_enable", False)
                    if auto_active:
                        tts_state.auto_advance_flag = True
        except Exception as e:
            tts_notify("TTS Listener Erro: " + str(e))
        finally:
            if f is not None:
                try:
                    f.close()
                except Exception:
                    pass
        if tts_state.sock is sock:
            tts_state.listening = False
            tts_state.sock = None
            tts_state.is_playing = False

    def tts_notify(message):
        try:
            getattr(renpy, "notify")(message)
        except Exception:
            pass

    def tts_status_message():
        socket_status = "connected" if tts_state.sock else "disconnected"
        process_status = "running" if tts_state.proc and tts_state.proc.poll() is None else "stopped"
        auto_status = "ON" if tts_state.auto_forward else "OFF"
        return "socket={} process={} speed={:.2f} auto={}".format(socket_status, process_status, tts_state.speed, auto_status)

    def tts_kill():
        tts_state.listening = False
        tts_state.connecting = False
        tts_state.owns_backend = False
        if tts_state.sock:
            try:
                tts_state.sock.sendall(b"QUIT\n")
            except Exception:
                pass
            try:
                tts_state.sock.shutdown(socket.SHUT_RDWR)
            except Exception:
                pass
            try:
                tts_state.sock.close()
            except Exception:
                pass
            tts_state.sock = None

        if tts_state.proc:
            proc = tts_state.proc
            try:
                try:
                    proc.wait(timeout=0.8)
                except Exception:
                    tts_state.proc.terminate()
                    try:
                        tts_state.proc.wait(timeout=0.5)
                    except Exception:
                        tts_state.proc.kill()
            except Exception:
                pass
            tts_state.proc = None

        status_path = os.path.join(renpy.config.gamedir, "tts_ready.txt")
        if os.path.exists(status_path):
            try:
                os.remove(status_path)
            except Exception:
                pass

    def tts_shutdown():
        """Encerra o backend proprio ao fechar o jogo; se externo, so desconecta."""
        if getattr(tts_state, "owns_backend", False) or tts_state.proc is not None:
            tts_kill()
            return
        tts_state.listening = False
        tts_state.connecting = False
        if tts_state.sock:
            _tts_close_socket(tts_state.sock)
            tts_state.sock = None

    def _tts_open_socket(timeout, expected_token):
        """Conecta ao backend, pede o HELLO e liga o listener. False se a porta recusar."""
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            s.settimeout(timeout)
            s.connect(("127.0.0.1", TTS_PORT))
            try:
                s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except Exception:
                pass
            s.settimeout(None)
        except Exception:
            try:
                s.close()
            except Exception:
                pass
            return False
        tts_state.sock = s
        tts_state.listening = True
        tts_state.stale_backend = False
        tts_state.expected_backend_token = expected_token
        _tts_send_hello(s, expected_token)
        t = threading.Thread(target=_tts_socket_listener, args=(s,))
        t.daemon = True
        t.start()
        return True

    def tts_connect(quiet=False):
        with _tts_connect_lock:
            if tts_state.sock:
                try:
                    tts_state.sock.sendall(b"\n")
                    if not quiet:
                        tts_notify("TTS já está conectado.")
                    return True
                except Exception:
                    tts_state.listening = False
                    tts_state.sock = None

            if getattr(tts_state, "connecting", False) or (tts_state.proc and tts_state.proc.poll() is None):
                if not quiet:
                    tts_notify("TTS inicializando...")
                return True
            tts_state.connecting = True

        if not quiet:
            tts_notify("Conectando ao servidor TTS...")

        # 2. Tentar conectar ao Socket (caso o usuário já tenha aberto o backend manualmente).
        # No Windows uma porta fechada so recusa depois do timeout, entao ele e curto:
        # um backend vivo em 127.0.0.1 aceita em milissegundos.
        for attempt in range(3):
            if _tts_open_socket(0.5, _tts_backend_instance_token()):
                tts_state.owns_backend = False
                tts_state.connecting = False
                if not quiet:
                    tts_notify("Conectado ao Backend Externo!")
                return True
            time.sleep(0.4)

        # 3. Abrir o processo se não estiver rodando
        with _tts_connect_lock:
            tts_kill()
            tts_state.connecting = True

        env = os.environ.copy()
        env["TTS_ENGINE"] = TTS_ENGINE
        env["TTS_LOG_DIR"] = renpy.config.gamedir
        env["TTS_PORT"] = str(TTS_PORT)

        try:
            startupinfo = None
            if os.name == 'nt':
                startupinfo = subprocess.STARTUPINFO()
                startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
                startupinfo.wShowWindow = 0

            import shutil
            py_path = find_backend_python(os.environ, os.path.exists, shutil.which, os.name)

            server_script = os.path.join(renpy.config.gamedir, "tts_server.py")

            tts_state.proc = subprocess.Popen(
                [py_path, "-u", server_script, TTS_LANG, TTS_VOICE, str(tts_state.speed), "--parent-pid", str(os.getpid())],
                env=env,
                startupinfo=startupinfo,
                creationflags=0x08000000 if os.name == 'nt' else 0
            )
            tts_state.owns_backend = True

            def _retry_connect():
                try:
                    time.sleep(2)
                    for i in range(60):
                        if tts_state.proc and tts_state.proc.poll() is not None:
                            break
                        token = _tts_backend_instance_token()
                        if tts_state.proc and not token:
                            time.sleep(1.5)
                            continue
                        if _tts_open_socket(2.0, token or _tts_backend_instance_token()):
                            if not quiet:
                                tts_notify("TTS Online (Auto-start)")
                            try:
                                renpy.restart_interaction()
                            except Exception:
                                pass
                            return
                        time.sleep(2)
                    # O motivo do backend aparece mesmo no modo silencioso: sem ele o
                    # jogo so ficaria mudo (ex.: modelo Kokoro nao baixado).
                    backend_error = _tts_backend_error()
                    if backend_error:
                        tts_notify("TTS: " + backend_error)
                    elif not quiet:
                        tts_notify("Erro: Não foi possível conectar ao servidor TTS.")
                finally:
                    tts_state.connecting = False

            t = threading.Thread(target=_retry_connect)
            t.daemon = True
            t.start()
            return True
        except Exception as e:
            tts_state.connecting = False
            tts_state.owns_backend = False
            tts_notify("Erro ao iniciar processo TTS: " + str(e))
        return False

    def tts_connect_async(quiet=False):
        """Conecta fora da thread do jogo: sondar a porta e subir o backend leva segundos."""
        t = threading.Thread(target=tts_connect, args=(quiet,))
        t.daemon = True
        t.start()

    def tts_speak(text, voice=None):
        if not text or not getattr(tts_state, "tts_audio_enabled", True):
            return
        if not tts_state.sock:
            tts_state.pending_speech = (text, voice)
            if not getattr(tts_state, "connecting", False):
                tts_connect_async(True)
            return
        speak(tts_state, text, voice, TTS_VOICE, renpy.substitute, tts_notify)

    def _tts_extract_speaker(kwargs=None):
        who = resolve_say_who(kwargs, getattr(tts_state, "last_say_who", None), renpy.store)
        if who:
            if isinstance(who, str):
                who_str = who.strip()
                char_obj = getattr(renpy.store, who_str, None)
                if char_obj and hasattr(char_obj, "name"):
                    cleaned = clean_speaker_name(getattr(char_obj, "name", None), renpy.substitute)
                    if cleaned:
                        return cleaned
                return who_str
            if hasattr(who, "name"):
                cleaned = clean_speaker_name(who.name, renpy.substitute)
                if cleaned:
                    return cleaned
            return str(who).strip()
        return None

    def _tts_resolve_voice(speaker=None):
        sources = (getattr(renpy, "store", None), getattr(renpy, "persistent", None))
        return resolve_voice(
            speaker=speaker, voice_map=getattr(tts_state, "voice_map", {}),
            player_names=collect_context_names(PLAYER_NAME_KEYS, sources),
            bf_names=collect_context_names(BF_NAME_KEYS, sources),
            current_voice=getattr(tts_state, "current_voice", None),
            default_voice=TTS_VOICE, last_speaker=getattr(renpy.store, "_last_say_who", ""),
        )

    def tts_speak_once(text, voice=None):
        if not text:
            return
        actual_voice = voice or _tts_resolve_voice(_tts_extract_speaker())
        dedup_key = (text, actual_voice)
        if dedup_key != getattr(tts_state, "last_spoken", None):
            tts_state.last_spoken = dedup_key
            tts_speak(text, voice=actual_voice)

    def _tts_extract_callback_text(kwargs):
        return resolve_say_text(kwargs, getattr(tts_state, "last_say_what", None), renpy.store)

    def _tts_install_phone_callback_wrappers():
        install_phone_callback_wrappers(renpy.store, lambda text: tts_speak_once(text), ("Phone_SendSound", "Phone_ReceiveSound"))

    def tts_increase_speed(): increase_speed(tts_state, persistent, tts_notify)
    def tts_decrease_speed(): decrease_speed(tts_state, persistent, tts_notify)
    def tts_toggle_auto(): toggle_auto(tts_state, persistent, _preferences, tts_notify, lambda: renpy.restart_interaction())

    def _tts_wake_audio():
        cur = getattr(tts_state, "current_text", "")
        if cur:
            tts_state.pending_speech = (cur, _tts_resolve_voice(_tts_extract_speaker()))
        tts_connect_async(True)

    def tts_toggle_audio():
        return toggle_audio(tts_state, persistent, tts_notify, lambda: renpy.restart_interaction(), on_disable=tts_kill, on_enable=_tts_wake_audio)

    def _tts_callback(event, **kwargs):
        if event == "begin":
            tts_state.auto_advance_flag = False
            tts_state.native_voice_detected = False
            tts_state.native_voice_end_time = None
            tts_state.say_start_time = time.time()
            what = _tts_extract_callback_text(kwargs)
            tts_state.current_text = str(what or "")
            speaker = _tts_extract_speaker(kwargs)
            # Consome o estado capturado do say atual para nao vazar para dialogos futuros.
            tts_state.last_say_what = None
            tts_state.last_say_who = None
            voice = _tts_resolve_voice(speaker)
            if what and getattr(tts_state, "tts_audio_enabled", True):
                tts_speak_once(what, voice=voice)
            else:
                tts_state.last_spoken = (what, voice) if what else None
                tts_state.is_playing = False
        elif event == "end":
            tts_state.last_spoken = None

    config.all_character_callbacks.append(_tts_callback)

    km_dict = {
        'v': tts_connect_async, 'V': tts_connect_async, 'shift_K_v': tts_connect_async, 'K_v': tts_connect_async,
        'a': tts_toggle_auto, 'A': tts_toggle_auto, 'shift_K_a': tts_toggle_auto, 'K_a': tts_toggle_auto,
        't': tts_toggle_audio, 'T': tts_toggle_audio, 'shift_K_t': tts_toggle_audio, 'K_t': tts_toggle_audio,
        'm': tts_toggle_audio, 'M': tts_toggle_audio,
        'K_EQUALS': tts_increase_speed, 'K_MINUS': tts_decrease_speed,
        'K_KP_PLUS': tts_increase_speed, 'K_KP_MINUS': tts_decrease_speed,
    }
    config.underlay.append(renpy.Keymap(**km_dict))

    try:
        if hasattr(config, "keymap") and isinstance(config.keymap, dict):
            afm_keys = config.keymap.setdefault("toggle_afm", [])
            for k in ('a', 'A', 'shift_K_a', 'K_a'):
                if k not in afm_keys:
                    afm_keys.append(k)
    except Exception:
        pass

    def _tts_install_save_compat_hook():
        install_save_compat_hook(getattr(renpy.game, "script", None), config, renpy.store)

    def _tts_install_display_hook():
        try:
            import renpy.display.tts as rtts
        except Exception:
            return
        install_display_hook(rtts, lambda: getattr(tts_state, "is_playing", False))

    def tts_start_callback():
        # Evita que self_voicing residual no persistent reduza o volume do jogo
        # ou dispare o narrador nativo/trave o auto-avanco por foco de janela.
        try:
            if getattr(_preferences, "self_voicing", False):
                _preferences.self_voicing = False
        except Exception:
            pass
        _tts_install_display_hook()
        _tts_install_save_compat_hook()
        _tts_install_phone_callback_wrappers()
        if hasattr(tts_state, "reload_voice_map"):
            tts_state.reload_voice_map(tts_notify)
        elif hasattr(tts_state, "_load_voice_map"):
            tts_state._load_voice_map()
        if getattr(tts_state, "tts_audio_enabled", True):
            tts_connect_async(True)

    _tts_install_display_hook()
    _tts_install_save_compat_hook()
    _tts_install_phone_callback_wrappers()
    config.start_callbacks.append(tts_start_callback)
    config.after_load_callbacks.append(tts_start_callback)
    if hasattr(config, "quit_callbacks"):
        config.quit_callbacks.append(tts_shutdown)
    atexit.register(tts_shutdown)
    config.overlay_screens.append("tts_auto_forward_checker")

    _tts_auto_controller = AutoAdvanceController(tts_state, renpy, persistent)

    def tts_auto_advance_tick():
        _tts_auto_controller.tick()

    for _tts_export in ("tts_state", "tts_connect", "tts_connect_async", "tts_kill", "tts_notify", "tts_status_message", "tts_speak", "tts_speak_once", "tts_start_callback", "tts_increase_speed", "tts_decrease_speed", "tts_toggle_auto", "tts_toggle_audio", "tts_auto_advance_tick"):
        setattr(renpy.store, _tts_export, globals()[_tts_export])

init python:
    class TTSAutoAdvanceAction(Action):
        def __call__(self):
            tts_auto_advance_tick()

screen tts_auto_forward_checker():
    zorder 100
    $ current_auto = getattr(tts_state, "auto_forward", False) or getattr(_preferences, "afm_enable", False)
    $ current_tts_audio = getattr(tts_state, "tts_audio_enabled", True)
    timer (0.1 if current_auto else 0.5) repeat True action TTSAutoAdvanceAction()
    vbox:
        xalign 0.99
        yalign 0.01
        spacing 4
        if current_auto:
            textbutton "Parar Modo Automático" action Function(tts_toggle_auto) text_size 14 text_color "#ff5555" text_outlines [(1, "#000", 0, 0)]
        else:
            textbutton "Iniciar Modo Automático" action Function(tts_toggle_auto) text_size 14 text_color "#55ff55" text_outlines [(1, "#000", 0, 0)]

        if current_tts_audio:
            textbutton "Áudio TTS: Ligado" action Function(tts_toggle_audio) text_size 14 text_color "#55ccff" text_outlines [(1, "#000", 0, 0)]
        else:
            textbutton "Áudio TTS: Desligado" action Function(tts_toggle_audio) text_size 14 text_color "#ffaa55" text_outlines [(1, "#000", 0, 0)]
