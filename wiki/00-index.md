# LLM Wiki Index

Universal TTS Mod (Ren'Py, Unity, RPG Maker MZ, Falcom ED6): game-side clients send dialogue over a local TCP socket to a shared Kokoro-82M ONNX Runtime backend (auto CUDA GPU with CPU fallback). Runtime is Kokoro-only; tests use mock backend. Current state: safe startup/lifecycle, TTS-only installer, smoke check, manifest-verified `renpy-tts-mod-1.0.0.zip`, final release checklist.

## Contents
- [[01-architecture.md#architecture]] — runtime shape, module roles, decisions.
- [[02-test-tree.md#test-tree]] — trunk command, test branches, assertions.
- [[03-phases.md#phases]] — closed phase outcomes and current DV state.
- [[04-decisions.md#decisions]] — decision log by date/phase.
- [[05-glossary.md#glossary]] — project terms.
- [[06-open-threads.md#open-threads]] — unresolved follow-ups.
- [[07-review-2026-10.md#revisão-de-código--2026-10]] — code review, findings by severity, execution order.
- [[08-session-log.md#session-log]] — ledger de evidência do workflow: schema das entradas e onde vive o estado.

## Source Pointers
- README: `README.md`
- DV state: `.dv-state.json`
- Session log: `sessions/2026-06-07.md`
- Always-on rules: no `CLAUDE.md`; project has `GEMINI.md` engineering guidance.

---
last-consolidated: 2026-12-20, sessions: 1
