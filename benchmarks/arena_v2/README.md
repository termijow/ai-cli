# AI-CLI Arena v2 (Real Chrome CDP + Strict DOM Harness)

Resultados estandarizados del torneo Arena v2 usando:

- Verificación real en navegador headless (Chrome/Edge CDP) + fallback Node DOM estricto (`lib/snake_verifier.py`).
- Pensamiento / reasoning habilitado (`8,192` tokens de thinking budget / `pi --thinking high`).
- Modos soportados: Loop Engineering TDD (`--mode 1`), Pi Coding Agent (`--mode 2`) y Single-Shot (`--mode 3`).
- Registro automático de todos los tokens locales consumidos en la Alcancía (`ai savings` / `~/.ai_cli_db.db`).

Los resultados históricos del harness anterior se conservan intactos en `benchmarks/arena/` (track `v1`).
