# Tasks — Auditoría SIGTERM mínima

- [x] **S-01 — SDD** — spec/diseño creados antes de tocar engine.
- [x] **S-02 — Backup** — copia de `scheduler_script.py` en `/opt/data/ops/fase2b-hardening-20261129/`.
- [x] **S-03 — Port** — 4 inserciones exactas; `compile()` OK; diff revisado.
- [x] **S-04 — Prueba unitaria** — helper con pid marcado y no marcado → `runner` / `EXTERNO`.
- [x] **S-05 — Reinicio** — `docker restart hermes-agent`; gateway sin errores nuevos.
- [x] **S-06 — Cierre** — doc/Engram; la línea de auditoría queda a la espera del próximo `-15`.

## Evidencia observada

- Backup `scheduler_script.py.bak` (sha previo `93086d3f…`); diff de 4 bloques, sin cambios de
  modo/owner; `COMPILE_OK`.
- Prueba unitaria: `cron.sigterm_audit: … origen=runner(timeout/cancel)` y
  `… origen=EXTERNO` con el mismo pid simulado 424242.
- Reinicio 15:09; gateway activo 15:13:40 con 4 plataformas; webhook con 3 rutas; 0 errores
  nuevos; 0 líneas de auditoría hasta ahora (esperado, los `-15` son esporádicos).
- Rollback: restaurar el backup y reiniciar.

## Pendiente

- C: separar canales y deduplicar reportes lucky.
- D: migración event-driven (Gmail/ActivePieces + red).
