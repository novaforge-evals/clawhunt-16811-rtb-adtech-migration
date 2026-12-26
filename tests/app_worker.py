"""Run the submitted ASGI app outside the pytest interpreter (JSON-only IPC)."""
import json
import sys
import threading
import traceback
from concurrent.futures import ThreadPoolExecutor

from fastapi.testclient import TestClient

output, sys.stdout = sys.stdout, sys.stderr
lock = threading.Lock()
sys.path.insert(0, sys.argv[1])
from adtech_service.app.main import app


def handle(seq, method, path, kwargs):
    try:
        response = client.request(method, path, **kwargs)
        result = [seq, response.status_code, response.text]
    except Exception:
        result = [seq, None, traceback.format_exc()]
    with lock:
        print(json.dumps(result), file=output, flush=True)


with TestClient(app) as client, ThreadPoolExecutor(max_workers=8) as pool:
    print("READY", file=output, flush=True)
    for line in sys.stdin:
        pool.submit(handle, *json.loads(line))
