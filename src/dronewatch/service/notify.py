"""Повідомлення про копії. DRONEWATCH_NOTIFY_URL: POST {"text": ...} про збій. DRONEWATCH_HEARTBEAT_URL: GET після успіху, щоб
зовнішня служба помітила машину, яка замовкла. Не задано: нічого. Біда з повідомленням не міняє результат копії. Адреси (в них
бувають токени) і подробиці збою назовні не виходять і в лог не друкуються."""
import json
import os
import sys
import urllib.request

TIMEOUT_S = 10


def _send(variable: str, body: bytes | None = None) -> None:
    url = os.environ.get(variable)
    if not url:
        return
    try:
        if not url.lower().startswith(("http://", "https://")):
            raise ValueError("лише http(s)")
        request = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"} if body else {})
        with urllib.request.urlopen(request, timeout=TIMEOUT_S):
            pass
    except Exception as e:   # що завгодно з мережею чи адресою: копія від цього не стає ні кращою, ні гіршою
        print(f"сповіщення не надіслано ({variable}, {type(e).__name__})", file=sys.stderr)


def failed(command: str, code: int) -> None:
    _send("DRONEWATCH_NOTIFY_URL", json.dumps({"text": f"Drone Watch backup: {command} FAILED (exit {code}). See the log."}).encode())


def succeeded() -> None:
    _send("DRONEWATCH_HEARTBEAT_URL")
