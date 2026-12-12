import threading

from pi_keymux.daemon import _ControlServer
from pi_keymux.ipc import request


class ControlStub:
    def handle_control(self, payload):
        return {"ok": True, "op": payload["op"]}


def test_unix_control_socket_round_trip(tmp_path):
    server = _ControlServer(str(tmp_path / "control.sock"), ControlStub())
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        assert request({"op": "status"}, path=str(tmp_path / "control.sock")) == {
            "ok": True, "op": "status",
        }
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=1)
