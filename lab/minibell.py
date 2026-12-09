"""Minimal, in-process stand-in for the Redis bell used by the Compose topology.

It speaks only the RESP subset that cape.bell needs (EVAL/BLPOP/LPUSH/LTRIM)
so the real ferry process can wait on and receive wake notifications without a
Redis server. Intended for local verification outside Docker.
"""
import os
import socket
import threading
import time


class MiniBell:
    def __init__(self, host='127.0.0.1', port=None):
        self.host = host
        self.port = int(port if port is not None else os.environ.get('CAPE_BELL_PORT', 6390))
        self.queue = []
        self.condition = threading.Condition()
        self._stop = threading.Event()

    def _reply(self, conn, payload):
        conn.sendall(payload)

    def _handle(self, conn):
        stream = conn.makefile('rb')
        try:
            while not self._stop.is_set():
                header = stream.readline()
                if not header:
                    return
                if not header.startswith(b'*'):
                    return
                argc = int(header[1:])
                args = []
                for _ in range(argc):
                    stream.readline()  # $len
                    args.append(stream.readline().rstrip(b'\r\n'))
                command = args[0].upper()
                if command == b'EVAL':
                    with self.condition:
                        self.queue.insert(0, b'ready')
                        del self.queue[64:]
                        self.condition.notify_all()
                    self._reply(conn, b':1\r\n')
                elif command == b'LPUSH':
                    with self.condition:
                        for value in args[2:]:
                            self.queue.insert(0, value)
                        self._reply(conn, f':{len(self.queue)}\r\n'.encode())
                        self.condition.notify_all()
                elif command == b'LTRIM':
                    keep = int(args[3])
                    with self.condition:
                        self.queue = self.queue[:keep + 1]
                    self._reply(conn, b'+OK\r\n')
                elif command == b'BLPOP':
                    timeout = float(args[2])
                    deadline = time.monotonic() + timeout
                    with self.condition:
                        popped = None
                        while not self.queue:
                            remaining = deadline - time.monotonic()
                            if remaining <= 0:
                                break
                            self.condition.wait(min(remaining, 0.2))
                        else:
                            popped = self.queue.pop()
                    if popped is None:
                        # RESP null array: a normal empty timeout, not an error.
                        self._reply(conn, b'*-1\r\n')
                    else:
                        self._reply(conn, b'*2\r\n$' + str(len(args[1])).encode() +
                                    b'\r\n' + args[1] + b'\r\n$' + str(len(popped)).encode() +
                                    b'\r\n' + popped + b'\r\n')
                elif command == b'PING':
                    self._reply(conn, b'+PONG\r\n')
                else:
                    self._reply(conn, b'+OK\r\n')
        except (ConnectionResetError, BrokenPipeError, OSError):
            return
        finally:
            conn.close()

    def serve_forever(self):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as server:
            server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            server.bind((self.host, self.port))
            server.listen(32)
            server.settimeout(0.25)
            while not self._stop.is_set():
                try:
                    conn, _ = server.accept()
                except socket.timeout:
                    continue
                threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def stop(self):
        self._stop.set()


if __name__ == '__main__':
    MiniBell().serve_forever()
