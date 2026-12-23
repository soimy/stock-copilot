"""Optional local workerd transport. Only synthetic requests pass between the processes."""
import json
import subprocess
import threading
from contextlib import contextmanager
from pathlib import Path

import httpx2

SITE = "https://stock.nanoo.app"
ROOT = Path(__file__).resolve().parents[1] / "integrations/mobile-relay/cloudflare"


@contextmanager
def cloudflare_client(*args):
    lock = threading.Lock()
    with subprocess.Popen(["node", "transport.mjs", *args], cwd=ROOT, text=True,
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE) as process:
        def dispatch(req):
            assert str(req.url).startswith(SITE + "/")
            data = dict(method=req.method, path=req.url.raw_path.decode(),
                        headers=dict(req.headers), body=req.content.decode())
            with lock:
                process.stdin.write(json.dumps(data) + "\n")
                process.stdin.flush()
                result = json.loads(process.stdout.readline())
            return httpx2.Response(result["status"], headers=result["headers"], text=result["text"])

        with httpx2.Client(transport=httpx2.MockTransport(dispatch), base_url=SITE,
                           follow_redirects=False, trust_env=False) as client:
            yield client
        process.stdin.close()
        assert process.wait(timeout=10) == 0
