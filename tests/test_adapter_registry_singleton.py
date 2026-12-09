"""The adapter registry is initialised exactly once, even under concurrent first calls.

``get_registered_registry()`` is a lazy singleton: without a lock, several threads arriving while
``_adapter_registry`` is still ``None`` each run ``register_all_adapters()``. Two things make that
worth pinning rather than leaving to a comment:

* ``adapters/base/registry.get_adapter_registry()`` is a lazy singleton of its own, so concurrent
  callers can end up building **two** ``ProtocolAdapterRegistry`` instances and registering
  adapters into the one that later loses the assignment — the other views then see an empty or
  partial registry;
* ``ProtocolAdapterRegistry.register()`` appends to ``_protocol_map[proto]`` without a guard, so a
  second registration of the same vendor would surface the adapter twice from
  ``get_adapter_by_protocol()``.

The test widens the window on purpose (a sleeping fake registrar) so the race is deterministic
instead of hoping for bad luck, and asserts both halves: one initialisation, and one shared object
handed to every thread.
"""

from __future__ import annotations

import threading
import time

import adapters
from adapters.base import registry as registry_module

THREADS = 8


def _reset_singletons() -> None:
    """Forget both lazy initialisations (they are module-level globals)."""
    adapters._adapter_registry = None
    registry_module._adapter_registry = None


def test_get_registered_registry_initialises_once_under_concurrent_calls(monkeypatch):
    """Eight threads racing on the first call must produce one initialisation, one object."""
    _reset_singletons()

    calls = []
    started = threading.Barrier(THREADS)

    def fake_register_all_adapters():
        # Sleep widens the window: every thread that does not wait on the lock arrives here.
        calls.append(threading.current_thread().name)
        time.sleep(0.05)
        return registry_module.get_adapter_registry()

    monkeypatch.setattr(adapters, "register_all_adapters", fake_register_all_adapters)

    results: list[object] = []
    errors: list[BaseException] = []
    results_lock = threading.Lock()

    def worker() -> None:
        try:
            started.wait(timeout=5)
            registry = adapters.get_registered_registry()
        except BaseException as exc:  # noqa: BLE001 - surfaced below, not swallowed
            with results_lock:
                errors.append(exc)
            return
        with results_lock:
            results.append(registry)

    threads = [threading.Thread(target=worker, name=f"registry-{i}") for i in range(THREADS)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    assert not errors, f"the initialisation raised in a thread: {errors!r}"
    assert len(results) == THREADS, f"a thread never got a registry: {len(results)} results"
    assert len(calls) == 1, f"register_all_adapters() ran {len(calls)} times: {calls}"
    assert all(result is results[0] for result in results), "threads got different registry objects"


def test_get_registered_registry_reuses_the_initialised_registry(monkeypatch):
    """Once initialised, the lock is not taken again: the second call must not re-register."""
    _reset_singletons()

    calls = []

    def fake_register_all_adapters():
        calls.append(1)
        return registry_module.get_adapter_registry()

    monkeypatch.setattr(adapters, "register_all_adapters", fake_register_all_adapters)

    first = adapters.get_registered_registry()
    second = adapters.get_registered_registry()

    assert first is second
    assert len(calls) == 1, f"the registry was rebuilt: {len(calls)} initialisations"


def test_the_real_registry_registers_every_standard_protocol():
    """The locked path still builds a fully populated registry (no behaviour change)."""
    _reset_singletons()

    registry = adapters.get_registered_registry()

    vendors = registry.list_vendors()
    assert vendors, "the registry came back empty"
    assert len(vendors) == len(set(vendors)), "a vendor was registered twice"
    for proto_def in adapters.STANDARD_PROTOCOL_DEFINITIONS:
        if proto_def.adapter_class:
            assert registry.get_adapter(proto_def.adapter_vendor or proto_def.name) is not None
