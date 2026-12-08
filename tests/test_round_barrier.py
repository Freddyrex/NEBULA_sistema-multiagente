"""Failure simulations for the distributed round barrier."""
import asyncio
from types import SimpleNamespace

from nebula.core.aggregation.aggregator import Aggregator
from nebula.core.aggregation.updatehandlers.cflupdatehandler import CFLUpdateHandler
from nebula.core.aggregation.updatehandlers.dflupdatehandler import DFLUpdateHandler
from nebula.core.aggregation.updatehandlers.sdflupdatehandler import SDFLUpdateHandler
from nebula.core.aggregation.updatehandlers.updatehandler import UpdateHandler
from nebula.core.eventmanager import EventManager
from nebula.core.engine import Engine
from nebula.core.nebulaevents import UpdateNeighborEvent
from nebula.core.noderole import SDFLTrainerRoleBehavior


class _FakeUpdateHandler:
    def __init__(self, missing):
        self.missing = set(missing)

    async def notify_if_all_updates_received(self):
        return None

    async def get_round_missing_nodes(self):
        return self.missing


class _BarrierHarness(Aggregator):
    def run_aggregation(self, models):
        return models


def test_aggregator_does_not_release_round_on_timeout_with_missing_node():
    async def run():
        barrier = _BarrierHarness.__new__(_BarrierHarness)
        barrier._update_storage = _FakeUpdateHandler({"node-2"})
        barrier._aggregation_waiting_skip = asyncio.Event()

        waiting = asyncio.create_task(barrier._wait_for_round_updates(timeout=0.01))
        await asyncio.sleep(0.03)  # several timeout intervals pass
        assert not waiting.done()

        # The event represents either receipt of every update or explicit removal
        # of the missing participant from the expected set.
        barrier.us.missing.clear()
        barrier._aggregation_waiting_skip.set()
        await asyncio.wait_for(waiting, timeout=0.2)
        assert not barrier._aggregation_waiting_skip.is_set()

    asyncio.run(run())


def test_sdfl_trainer_keeps_waiting_after_global_model_timeout():
    async def run():
        behavior = SDFLTrainerRoleBehavior.__new__(SDFLTrainerRoleBehavior)
        received = asyncio.Event()
        behavior._engine = SimpleNamespace(
            _global_model_received=received,
            _global_model_source="aggregator-1",
            round=3,
        )
        behavior._config = SimpleNamespace(
            participant={"aggregator_args": {"aggregation_timeout": 0.01}}
        )

        waiting = asyncio.create_task(behavior._waiting_global_model())
        await asyncio.sleep(0.03)
        assert not waiting.done()

        received.set()
        await asyncio.wait_for(waiting, timeout=0.2)

    asyncio.run(run())


def test_stale_or_future_update_cannot_satisfy_current_round():
    class _Engine:
        async def get_round(self):
            return 4

    handler = SimpleNamespace(_aggregator=SimpleNamespace(engine=_Engine()))

    async def run():
        assert await UpdateHandler.is_current_round(handler, 4)
        assert not await UpdateHandler.is_current_round(handler, 3)
        assert not await UpdateHandler.is_current_round(handler, 5)

    asyncio.run(run())


def test_all_update_handlers_release_previous_round_barrier_before_reset():
    async def run():
        handlers = [
            CFLUpdateHandler(SimpleNamespace(), "self"),
            DFLUpdateHandler(SimpleNamespace(), "self"),
            SDFLUpdateHandler(SimpleNamespace(), "self"),
        ]
        for handler in handlers:
            await handler._round_updates_lock.acquire_async()
            await handler.round_expected_updates({"peer"})
            assert not handler._round_updates_lock.locked(), type(handler).__name__

    asyncio.run(run())


def test_disconnect_notifies_live_round_barrier():
    async def run():
        class _Monitor:
            def note_disconnection(self, _source):
                return None

        class _Communications:
            async def disconnect(self, _source, mutual_disconnection=False):
                assert mutual_disconnection is False

        engine = Engine.__new__(Engine)
        engine._excluded_federation_nodes = set()
        engine._network_monitor = _Monitor()
        engine._cm = _Communications()
        received = []

        async def capture(event):
            received.append(await event.get_event_data())

        manager = EventManager.get_instance()
        await manager.subscribe_node_event(UpdateNeighborEvent, capture)
        try:
            await engine._connection_disconnect_callback("peer-2", None)
        finally:
            await manager.unsubscribe_event(UpdateNeighborEvent, capture)

        assert "peer-2" in engine._excluded_federation_nodes
        assert received == [("peer-2", True)]

    asyncio.run(run())


def test_sdfl_expected_trainers_keep_explicitly_excluded_nodes_out():
    engine = Engine.__new__(Engine)
    engine.addr = "10.0.0.1:5000"
    engine.config = SimpleNamespace(participant={"trust_args": {"scenario": {"nodes": {
        "0": {"role": "aggregator", "ip": "10.0.0.1", "port": 5000},
        "1": {"role": "trainer", "ip": "10.0.0.2", "port": 5001},
        "2": {"role": "trainer", "ip": "10.0.0.3", "port": 5002},
    }}}})
    engine._excluded_federation_nodes = {"10.0.0.2:5001"}

    assert engine.get_sdfl_expected_trainers() == {"10.0.0.3:5002"}
