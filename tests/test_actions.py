import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from time import monotonic, sleep

from pi_keymux import actions
from pi_keymux.actions import ActionDispatcher, execute_http
from pi_keymux.mapping import MappingEngine


class MockHandler(BaseHTTPRequestHandler):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.received = (self.headers.get("Authorization"), body)
        encoded = b'{"ok":true}'
        self.send_response(200)
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def log_message(self, *_args):
        _ = _args


def test_http_transport_posts_json_and_bearer_token():
    server = ThreadingHTTPServer(("127.0.0.1", 0), MockHandler)
    server.received = None
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        result = execute_http({
            "transport": "http", "method": "POST",
            "url": f"http://127.0.0.1:{server.server_port}/action",
            "bearer_token": "secret", "body": {"name": "mute_mic", "args": []},
            "timeout_seconds": 1, "retries": 0,
        })
        assert result["ok"] is True
        assert server.received == ("Bearer secret", {"name": "mute_mic", "args": []})
    finally:
        server.shutdown()
        server.server_close()


def test_slow_pc_command_does_not_block_mapping_engine(monkeypatch):
    def slow(_action):
        _ = _action
        sleep(.25)
        return {"ok": True}

    monkeypatch.setattr(actions, "execute_http", slow)
    dispatcher = ActionDispatcher(workers=1)
    try:
        dispatcher.submit({"transport": "http", "url": "http://unused"})
        engine = MappingEngine({"active_mode": "Normal", "modes": {"Normal": {"rules": {}}}})
        start = monotonic()
        output = engine.process("KEY_A", True, 0)
        assert monotonic() - start < .1
        assert output[0].code == "KEY_A"
    finally:
        dispatcher.close()
