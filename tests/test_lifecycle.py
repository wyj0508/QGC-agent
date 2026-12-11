"""Deterministic cancellation and restart regression tests, no network."""
import threading
from test_control import (FakeClock, FakeRelay, TelemetryStore, make_service,
                          refresh, request, KEY, command_ack, inject)
from test_agent import FakeApi, plan
from qgc_agent.agent.orchestrator import AgentOrchestrator
from qgc_agent.control import ControlError


def main():
    clock, relay, store = FakeClock(), FakeRelay(), TelemetryStore(link_id='primary')
    service = make_service(clock, store, relay)
    refresh(store, clock)
    generation = service.intent_generation
    service.shutdown()
    assert service.intent_generation > generation
    try:
        service.submit(request())
    except ControlError as exc:
        assert exc.code == 'service_stopped'
    else:
        raise AssertionError('stopped service accepted request')
    assert relay.lease_epoch == 0
    for _ in range(3):
        service.start()
        service.start()
        assert relay.observers.count(service.notify_link_event) == 1
        assert store._ack_listeners.count(service._on_ack) == 1
        service.shutdown()
        assert not relay.observers and not store._ack_listeners
    service.start()
    entered, release = threading.Event(), threading.Event()
    class BlockedApi(FakeApi):
        def chat(self, messages):
            entered.set()
            assert release.wait(3)
            return self.response
    api = BlockedApi(plan([{'kind': 'hold', 'duration_s': 1}]))
    agent = AgentOrchestrator(api, service, store, service.limits, clock=clock)
    results = []
    thread = threading.Thread(target=lambda: results.append(agent.ask('向前飞1米', KEY)))
    thread.start()
    assert entered.wait(3)
    service.shutdown()
    service.start()
    release.set()
    thread.join(3)
    assert not thread.is_alive() and results[0]['state'] == 'cancelled', results
    assert relay.lease_epoch == 0 and not relay.sent
    # Pause a confirmed request before the controller acquires its lease.
    entered.clear(); release.clear()
    expected = service.intent_generation
    def submit_confirmed():
        entered.set()
        assert release.wait(3)
        try:
            service.submit(request(), expected_generation=expected)
        except ControlError as exc:
            results.append(exc.code)
    results.clear()
    thread = threading.Thread(target=submit_confirmed)
    thread.start()
    assert entered.wait(3)
    service.cancel()
    release.set(); thread.join(3)
    assert not thread.is_alive() and results == ['intent_cancelled'], results
    assert relay.lease_epoch == 0 and not relay.sent
    service.submit(request())
    inject(store, command_ack(), clock.t)
    service.preempt()
    assert service._active is None
    service.shutdown()
    print('PASS lifecycle: stopped submit, restart listeners, delayed model, atomic cancellation')

    # Runtime cleanup must attempt Relay even when an earlier cleanup fails,
    # and remain available for a second stop attempt.
    from qgc_agent.config import AppConfig
    from qgc_agent.runtime import Runtime

    class Relay:
        backend_name = 'fake'
        def __init__(self):
            self.starts = 0
            self.stops = 0
        def observe(self, _callback):
            pass
        def remove_observer(self, _callback):
            pass
        def start(self):
            self.starts += 1
        def stop(self):
            self.stops += 1
            if self.stops == 1:
                raise RuntimeError('injected Relay stop failure')

    fake_relay = Relay()
    runtime = Runtime(AppConfig(), relay=fake_relay, manage_link=True)
    runtime.control.start = lambda: None
    runtime.control.shutdown = lambda: (_ for _ in ()).throw(
        RuntimeError('injected control cleanup failure'))
    runtime.skills.stop_all = lambda: (_ for _ in ()).throw(
        RuntimeError('injected Skill cleanup failure'))
    runtime._started = True
    try:
        runtime.stop()
    except RuntimeError as exc:
        assert '控制服务清理失败' in str(exc) and 'Relay 清理失败' in str(exc), str(exc)
    else:
        raise AssertionError('cleanup failures were not reported')
    assert fake_relay.stops == 1 and runtime.started
    runtime.control.shutdown = lambda: None
    runtime.skills.stop_all = lambda: None
    runtime.stop()
    assert fake_relay.stops == 2 and not runtime.started
    print('PASS Runtime stop attempts Relay after earlier failures and supports retry')

    rollback_relay = Relay()
    rollback = Runtime(AppConfig(), relay=rollback_relay, manage_link=True)
    rollback.control.start = lambda: None
    rollback.control.shutdown = lambda: (_ for _ in ()).throw(
        RuntimeError('injected rollback control failure'))
    rollback.start_ipc = lambda: (_ for _ in ()).throw(RuntimeError('injected IPC start failure'))
    try:
        rollback.start()
    except RuntimeError as exc:
        assert '启动失败' in str(exc) and 'Relay 清理失败' in str(exc), str(exc)
    else:
        raise AssertionError('startup failure was not reported')
    assert rollback_relay.starts == 1 and rollback_relay.stops == 1
    assert rollback.started, 'incomplete rollback must stay occupied for cleanup retry'
    rollback.control.shutdown = lambda: None
    rollback.skills.stop_all = lambda: None
    rollback.stop()
    assert not rollback.started
    print('PASS Runtime startup rollback tries Relay and preserves retryable cleanup state')

if __name__ == '__main__':
    main()
