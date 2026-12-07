"""Повідомлення про копії: збій шле POST, успіх запитує «пульс»; жодна біда з ними не міняє результат і не друкує адресу."""
import json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from dronewatch.service import backup, notify

RECIPIENT = "age1ql3z7hjy54pw3hyww5ayyfg7zqgvc7w3j2elw8zmrj2kg5sfn9aqmcac8p"
DSN = "postgresql://dw_backup@db:5432/dronewatch?sslmode=verify-full&target_session_attrs=read-write"


@pytest.fixture
def hook(monkeypatch):
    seen: list[tuple[str, str, str | None, bytes]] = []

    class Handler(BaseHTTPRequestHandler):
        def _take(self):
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            seen.append((self.command, self.path, self.headers.get("Content-Type"), body))
            self.send_response(200)
            self.end_headers()

        do_GET = do_POST = _take

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    monkeypatch.setenv("DRONEWATCH_NOTIFY_URL", base + "/fail")
    monkeypatch.setenv("DRONEWATCH_HEARTBEAT_URL", base + "/alive")
    yield seen
    server.shutdown()
    server.server_close()


def test_failure_posts_json_text(hook):
    notify.failed("run", 1)
    [(method, path, kind, body)] = hook
    assert (method, path, kind) == ("POST", "/fail", "application/json")
    assert json.loads(body) == {"text": "Drone Watch backup: run FAILED (exit 1). See the log."}


def test_success_requests_the_heartbeat(hook):
    notify.succeeded()
    assert [(m, p) for m, p, _, _ in hook] == [("GET", "/alive")]


def test_unset_urls_do_nothing(hook, monkeypatch, capsys):
    monkeypatch.delenv("DRONEWATCH_NOTIFY_URL")
    monkeypatch.setenv("DRONEWATCH_HEARTBEAT_URL", "")
    notify.failed("run", 1)
    notify.succeeded()
    assert hook == [] and capsys.readouterr() == ("", "")


def test_unreachable_webhook_is_logged_without_the_url(monkeypatch, capsys):
    monkeypatch.setenv("DRONEWATCH_NOTIFY_URL", "http://127.0.0.1:1/hook/SECRETTOKEN")
    notify.failed("run", 1)
    err = capsys.readouterr().err
    assert err and "SECRETTOKEN" not in err


@pytest.mark.parametrize("url", ["file:///etc/passwd", "ftp://x/y", "SECRETTOKEN"])
def test_non_http_scheme_is_refused(monkeypatch, capsys, url):
    monkeypatch.setenv("DRONEWATCH_HEARTBEAT_URL", url)
    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **k: pytest.fail("не мало відкриватись"))
    notify.succeeded()
    err = capsys.readouterr().err
    assert err and url not in err


@pytest.fixture
def calls(monkeypatch):
    made: list[tuple] = []
    monkeypatch.setattr(notify, "failed", lambda command, code: made.append(("failed", command, code)))
    monkeypatch.setattr(notify, "succeeded", lambda: made.append(("succeeded",)))
    return made


def run_main(tmp_path, dsn=DSN):
    return backup.main(["run", "--dsn", dsn, "--out", str(tmp_path), "--recipient", RECIPIENT, "--scratch-dsn", "postgresql:///postgres"])


def raising(error):
    def run_backup(*args, **kwargs):
        raise error

    return run_backup


def test_main_reports_the_result_and_keeps_the_exit_code(tmp_path, monkeypatch, calls):
    monkeypatch.setattr(backup, "run_backup", raising(backup.BackupError("ні")))
    assert run_main(tmp_path) == 1
    monkeypatch.setattr(backup, "run_backup", lambda *a, **k: {"file": "f", "size": 1, "audit_rows": 0})
    assert run_main(tmp_path) == 0
    monkeypatch.setattr(backup, "run_backup", raising(RuntimeError("несподіване")))
    with pytest.raises(RuntimeError):
        run_main(tmp_path)
    assert run_main(tmp_path, dsn="postgresql://dw_backup@db:5432/dronewatch") == 2
    assert calls == [("failed", "run", 1), ("succeeded",), ("failed", "run", 1), ("failed", "run", 2)]


def test_check_sends_nothing(tmp_path, calls):
    assert backup.main(["check", "--out", str(tmp_path)]) == 1
    assert calls == []


def test_a_trickling_webhook_cannot_hold_the_loop(monkeypatch, capsys):
    """Тайм-аут сокета діє на кожне читання: байт раз на пів секунди тримав би запит без кінця."""
    before = set(threading.enumerate())
    listener = socket.create_server(("127.0.0.1", 0))
    stop = threading.Event()

    def trickle():
        connection, _ = listener.accept()
        with connection:
            for byte in b"HTTP/1.1 200 OK\r\n" * 20:
                if stop.wait(0.3):
                    return
                connection.send(bytes([byte]))

    threading.Thread(target=trickle, daemon=True).start()
    monkeypatch.setattr(notify, "TIMEOUT_S", 1)
    monkeypatch.setenv("DRONEWATCH_NOTIFY_URL", f"http://127.0.0.1:{listener.getsockname()[1]}/SECRETTOKEN")
    started = time.monotonic()
    try:
        notify.failed("run", 1)
        assert time.monotonic() - started < 4
        err = capsys.readouterr().err
        assert err and "SECRETTOKEN" not in err
    finally:
        stop.set()
        listener.close()
        # notify кидає запит, що тягнеться довше за межу, у фоні (так і треба). Тут його треба дочекатись: інакше він друкує
        # вже після тесту, посеред чужого захоплення виводу, і в CI це валило всі наступні тести UnicodeDecodeError.
        for thread in set(threading.enumerate()) - before:
            thread.join(10)
    assert not [t for t in threading.enumerate() if t not in before and t.is_alive()]
    assert "SECRETTOKEN" not in capsys.readouterr().err   # пізнє повідомлення теж без секрету
