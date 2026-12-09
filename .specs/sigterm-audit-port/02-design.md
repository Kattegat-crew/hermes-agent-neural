# Design — port mínimo de auditoría SIGTERM

Archivo destino: `/opt/hermes/cron/scheduler_script.py` dentro del contenedor `hermes-agent` (PROD).
Backup previo en `/opt/data/ops/fase2b-hardening-20261129/scheduler_script.py.bak`.

## Inserción 1 (junto al logger, línea 33)

```python
_PIDS_SENALADOS: set[int] = set()


def _log_sigterm_audit(path, proc) -> None:
    """Registra si un SIGTERM fue enviado por el runner o por un agente externo."""
    propio = int(proc.pid) in _PIDS_SENALADOS
    logger.warning(
        "cron.sigterm_audit: script=%s pid=%s origen=%s gateway_pid=%s",
        path, proc.pid, "runner(timeout/cancel)" if propio else "EXTERNO", os.getpid())
```

## Inserción 2 (`_terminate_process_group`)

Tras `process_group = os.getpgid(proc.pid)` y antes de `os.killpg(...)`:

```python
    _PIDS_SENALADOS.add(int(proc.pid))
```

## Inserción 3 (`_terminate_cron_script_tree`)

Tras validar `pid` y antes del `try: from agent.deadline import ...`:

```python
    _PIDS_SENALADOS.add(int(pid))
```

## Inserción 4 (rama `if proc.returncode != 0`)

```python
        if proc.returncode == -getattr(signal, "SIGTERM", 15):
            _log_sigterm_audit(path, proc)
```

No se toca el texto del mensaje de fallo entregado al chat; solo se añade una línea de log.

## Verificación

```python
import logging, sys
logging.basicConfig(level=logging.WARNING)
sys.path.insert(0, "/opt/hermes")
from cron import scheduler_script as s
class P: pid = 424242
s._PIDS_SENALADOS.add(424242); s._log_sigterm_audit("/tmp/t.sh", P())
s._PIDS_SENALADOS.discard(424242); s._log_sigterm_audit("/tmp/t.sh", P())
```

Esperado: dos líneas `cron.sigterm_audit`, una con `origen=runner(timeout/cancel)` y otra con
`origen=EXTERNO`.

## Rollback

Restaurar `scheduler_script.py.bak` y reiniciar el gateway.
