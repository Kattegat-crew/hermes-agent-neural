"""Un turno de cron que muere no puede entregar su frontera de transcript como informe."""
import pytest

from agent.turn_failure_copy import (
    AUTOMATION_INTERRUPTED_NOTICE,
    FAILED_TURN_NOTICE,
    PARTIAL_FAILED_TURN_NOTICE,
)
from cron.scheduler import _final_response_from_result


@pytest.mark.parametrize(
    "noticia",
    [FAILED_TURN_NOTICE, PARTIAL_FAILED_TURN_NOTICE, AUTOMATION_INTERRUPTED_NOTICE],
)
def test_failed_turn_notice_suppressed(noticia):
    result = {"final_response": noticia, "messages": []}
    with pytest.raises(RuntimeError):
        _final_response_from_result(result, "job-1", "vigilancia-vuelos-jacqueline", None)


def test_notice_with_trailing_whitespace_suppressed():
    result = {"final_response": f"  {FAILED_TURN_NOTICE}\n\n ", "messages": []}
    with pytest.raises(RuntimeError):
        _final_response_from_result(result, "job-1", "job", None)


def test_legit_response_with_word_processed_delivered():
    texto = "Tu vuelo fue processed correctamente por la aerolinea. Sale a las 14:20."
    result = {"final_response": texto, "messages": []}
    assert _final_response_from_result(result, "job-1", "job", None) == texto
