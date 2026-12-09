import http.client
import json
import time
from urllib.parse import urlsplit

from drill.client import ORIGIN, require


def across_write(edition, action):
    target = urlsplit(ORIGIN)
    conn = http.client.HTTPConnection(target.hostname, target.port, timeout=12)
    start = time.monotonic()
    try:
        conn.putrequest('PUT', edition.url)
        conn.putheader('Content-Length', str(len(edition.raw)))
        conn.putheader('Idempotency-Key', edition.ticket)
        conn.endheaders()
        offset = len(edition.raw) // 2
        conn.send(edition.raw[:offset])
        result = action()
        conn.send(edition.raw[offset:])
        reply = conn.getresponse()
        receipt = json.loads(reply.read())
        require(reply.status == 201 and receipt['digest'] == edition.digest,
                'publication spanning control action was not confirmed')
        return result, receipt, (start, time.monotonic())
    finally:
        conn.close()
