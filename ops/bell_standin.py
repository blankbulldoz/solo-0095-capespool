"""Minimal Redis stand-in for hosts without a Redis server.

Implements exactly the commands cape.bell uses (PING, LLEN, LPUSH, LTRIM,
BLPOP, EVAL of the wake script) over the RESP wire protocol on 127.0.0.1:6379.
It is a test double for the native rig only; the Compose stack uses the real
redis image. Deliberately no persistence: the catalog is the recovery
authority, and this stand-in should drop its queue on restart just like the
ephemeral bell in compose.yaml.
"""

import socket
import threading
import time

KEY = 'cape:replica-wake'
LOCK = threading.Condition()
QUEUE = []


def parse_command(stream):
    line = stream.readline()
    if not line:
        return None
    if not line.startswith(b'*'):
        return line.strip().split()
    count = int(line[1:])
    parts = []
    for _ in range(count):
        header = stream.readline()
        if header.startswith(b'$'):
            length = int(header[1:])
            parts.append(stream.readline()[:length].decode())
        else:
            parts.append(header.strip().decode())
    return parts


def reply(fields):
    out = b'*' + str(len(fields)).encode() + b'\r\n'
    for field in fields:
        raw = field.encode()
        out += b'$' + str(len(raw)).encode() + b'\r\n' + raw + b'\r\n'
    return out


def handle(conn):
    stream = conn.makefile('rb')
    try:
        while True:
            command = parse_command(stream)
            if not command:
                return
            name = command[0].upper()
            if name == 'PING':
                conn.sendall(b'+PONG\r\n')
            elif name == 'LLEN':
                with LOCK:
                    conn.sendall(b':' + str(len(QUEUE)).encode() + b'\r\n')
            elif name == 'LPUSH':
                with LOCK:
                    QUEUE.insert(0, command[-1])
                    del QUEUE[64:]
                    LOCK.notify()
                    conn.sendall(b':' + str(len(QUEUE)).encode() + b'\r\n')
            elif name == 'LTRIM':
                conn.sendall(b'+OK\r\n')
            elif name == 'BLPOP':
                timeout = float(command[-1])
                end = time.monotonic() + timeout
                with LOCK:
                    while not QUEUE:
                        remaining = end - time.monotonic()
                        if remaining <= 0:
                            break
                        LOCK.wait(remaining)
                    if QUEUE:
                        conn.sendall(reply([command[1], QUEUE.pop(0)]))
                    else:
                        conn.sendall(b'*-1\r\n')
            elif name == 'EVAL':
                with LOCK:
                    QUEUE.insert(0, 'ready')
                    del QUEUE[64:]
                    LOCK.notify()
                    conn.sendall(b':1\r\n')
            else:
                conn.sendall(b'-ERR unknown command\r\n')
    finally:
        conn.close()


def serve():
    server = socket.create_server(('127.0.0.1', 6379), reuse_port=False)
    while True:
        conn, _ = server.accept()
        threading.Thread(target=handle, args=(conn,), daemon=True).start()


if __name__ == '__main__':
    print('bell stand-in listening on 127.0.0.1:6379', flush=True)
    serve()
