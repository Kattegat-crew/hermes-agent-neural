import asyncio
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from gateway.config import Platform, PlatformConfig
from gateway.platforms.base import BasePlatformAdapter, MessageEvent
from gateway.session_ingress import busy_commit
from gateway.session_ingress_burst import dispatch_busy_burst
from gateway.session import SessionSource
from plugins.platforms.whatsapp.adapter import WhatsAppAdapter


def _wa_event(text: str, msg_id: str) -> MessageEvent:
    source = SessionSource(
        platform=Platform.WHATSAPP,
        chat_id="43001262956766@lid",
        chat_type="dm",
        user_id="573166910728@s.whatsapp.net",
    )
    return MessageEvent(text=text, source=source, message_id=msg_id)


def test_whatsapp_adapter_defaults_batch_delay_to_4_seconds():
    adapter = WhatsAppAdapter(PlatformConfig(enabled=True, extra={"mode": "bot"}))
    assert adapter._text_batch_delay_seconds == 4.0

    overridden = WhatsAppAdapter(
        PlatformConfig(enabled=True, extra={"mode": "bot", "text_batch_delay_seconds": 1.5})
    )
    assert overridden._text_batch_delay_seconds == 1.5


@pytest.mark.asyncio
async def test_idle_head_commit_serializes_before_busy_burst():
    """Msg 2 arriving while Msg 1 is still in session_reset/admission must wait for Msg 1's commit."""

    class _DummyAdapter(BasePlatformAdapter):
        async def connect(self) -> bool:
            return True

        async def disconnect(self) -> None:
            return None

        async def send(self, chat_id: str, content: str, **kwargs):
            return SimpleNamespace(success=True)

        async def get_chat_info(self, chat_id: str):
            return {"name": "test", "type": "dm"}

    adapter = _DummyAdapter(PlatformConfig(enabled=True), Platform.WHATSAPP)
    adapter._busy_text_mode = "queue"
    adapter._busy_text_debounce_seconds = 0.01
    adapter._busy_text_hard_cap_seconds = 0.05

    admitted_order = []
    head_started = asyncio.Event()
    release_head_reset = asyncio.Event()

    async def fake_message_handler(event: MessageEvent):
        head_started.set()
        # Simulate session_reset async yield before admit_message commits
        await release_head_reset.wait()
        admitted_order.append(event.text)
        committed = busy_commit.get()
        if committed is not None and not committed.done():
            committed.set_result(None)
        return None

    async def fake_dispatch_shared_busy(adp, event: MessageEvent, session_key: str, durable: bool = False):
        admitted_order.append(event.text)
        return None

    fake_runner = SimpleNamespace(session_authority=object())
    fake_message_handler.__self__ = fake_runner
    adapter.set_message_handler(fake_message_handler)
    adapter.gateway_runner = fake_runner

    msg1 = _wa_event("Hola", "m1")
    msg2 = _wa_event("Necesito", "m2")

    with patch("gateway.session_ingress.dispatch_shared_busy", side_effect=fake_dispatch_shared_busy):
        await adapter.handle_message(msg1)
        await head_started.wait()
        # Msg 2 arrives while Msg 1 is still in session_reset (not yet committed)
        burst_task = asyncio.create_task(dispatch_busy_burst(adapter, msg2, adapter._event_session_key(msg2)))
        await asyncio.sleep(0.03)
        assert admitted_order == []

        # Release Msg 1's session_reset -> Msg 1 commits first, then Msg 2 commits second
        release_head_reset.set()
        await burst_task
        head_task = adapter._session_tasks.get(adapter._event_session_key(msg1))
        if head_task is not None:
            await head_task

    assert admitted_order == ["Hola", "Necesito"]


@pytest.mark.asyncio
async def test_head_commit_resolves_when_task_cancelled_before_start():
    class _DummyAdapter(BasePlatformAdapter):
        async def connect(self) -> bool:
            return True

        async def disconnect(self) -> None:
            return None

        async def send(self, chat_id: str, content: str, **kwargs):
            return SimpleNamespace(success=True)

        async def get_chat_info(self, chat_id: str):
            return {"name": "test", "type": "dm"}

    adapter = _DummyAdapter(PlatformConfig(enabled=True), Platform.WHATSAPP)
    fake_runner = SimpleNamespace(session_authority=object())

    async def fake_handler(event: MessageEvent):
        return None

    fake_handler.__self__ = fake_runner
    adapter.set_message_handler(fake_handler)
    adapter.gateway_runner = fake_runner

    msg1 = _wa_event("Hola", "m-cancel")
    session_key = adapter._event_session_key(msg1)
    await adapter.handle_message(msg1)
    head_commit = adapter._shared_burst_commits.get(session_key)
    assert head_commit is not None
    # Cancel the spawned task before it starts executing _process_message_background
    task = adapter._session_tasks[session_key]
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert head_commit.done()
    await asyncio.sleep(0)
    assert session_key not in adapter._shared_burst_commits
