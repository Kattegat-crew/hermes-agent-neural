# Spec — Auditoría SIGTERM mínima en el scheduler vivo (A)

- **Estado:** aprobado ("ok" del Admin), 29-nov-2026.
- **Objetivo:** distinguir si un `code -15` en crons de script viene del runner (timeout/cancel)
  o de un agente externo, sin cambiar el comportamiento de los kills.
- **Restricción:** no reemplazar el módulo vivo con
  `/opt/data/scripts/patches/scheduler_script_sigterm_audit-20261104.py`: es una copia del engine
  del 04-nov (646 líneas) con KILLGUARD, frente al vivo del 10-nov (601 líneas). Sería un downgrade.

## Alcance

Port mínimo de 4 inserciones sobre `/opt/hermes/cron/scheduler_script.py` (contenedor PROD):

1. `_PIDS_SENALADOS: set[int]` junto al logger.
2. Helper `_log_sigterm_audit(path, proc)` que emite
   `cron.sigterm_audit: ... origen=runner|EXTERNO`.
3. Marcar `proc.pid` en `_terminate_process_group` y `_terminate_cron_script_tree`.
4. Llamar al helper solo cuando `returncode == -SIGTERM`.

## Fuera de alcance

- No se cambian timeouts, killguard, dedupe ni la plantilla de avisos de fallo.
- No se modifica el repo `/opt/hermes-agent` más allá de este SDD (la copia del repo es del
  19-nov y no coincide con el módulo vivo del contenedor).

## Aceptación

- `compile()` del módulo OK; diff de 4 bloques; dueño/modo sin cambios.
- Prueba unitaria del helper con pid marcado y no marcado → `origen=runner` / `origen=EXTERNO`.
- Gateway reiniciado y sin errores nuevos; la línea de auditoría aparecerá en el próximo `-15`.
