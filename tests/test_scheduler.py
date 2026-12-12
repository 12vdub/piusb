import queue

from pi_keymux.daemon import Daemon
from pi_keymux.mapping import Output


def test_macro_delay_is_preserved_when_outputs_enter_daemon_queue():
    daemon = Daemon.__new__(Daemon)
    daemon.generation = 4
    daemon.outbound = queue.SimpleQueue()
    daemon._push([
        Output("key", "KEY_A", True),
        Output("delay", delay_ms=80),
        Output("key", "KEY_B", True),
    ])
    first = daemon.outbound.get_nowait()
    second = daemon.outbound.get_nowait()
    assert first[0:2] == (4, Output("key", "KEY_A", True))
    assert second[0:2] == (4, Output("key", "KEY_B", True))
    assert second[2] - first[2] >= .079
