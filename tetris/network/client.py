import queue
import select
import socket
import threading
import time

from tetris.network.protocol import Decoder, encode, CLIENT_SILENCE


class Client:
    def __init__(self, ip, port, name='Jogador'):
        self.events = queue.Queue()
        self.outgoing = queue.Queue(maxsize=128)
        # A primeira mensagem identifica o jogador na sala.
        self.outgoing.put({'type': 'hello', 'name': name})
        self.stopped = threading.Event()
        self.socket = None
        self.lobby = None    # última lista da sala recebida
        self.closed = False  # a conexão com o servidor terminou
        self.thread = threading.Thread(target=self._run, args=(ip, port), daemon=True)
        self.thread.start()

    def send(self, message):
        try:
            self.outgoing.put_nowait(message)
        except queue.Full:
            self.events.put({'type': 'error', 'message': 'A conexão está lenta. Tente novamente.'})
            self.stopped.set()

    def poll(self):
        messages = []
        while True:
            try:
                messages.append(self.events.get_nowait())
            except queue.Empty:
                return messages

    def _run(self, ip, port):
        try:
            with socket.create_connection((ip, port), timeout=3) as connection:
                self.socket = connection
                connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                # Sem bloqueio: uma rede travada por alguns segundos só atrasa o envio.
                connection.setblocking(False)
                decoder = Decoder()
                pending = bytearray()  # bytes aguardando espaço na rede
                board = None
                playing = False
                heard = sent = time.monotonic()
                while not self.stopped.is_set():
                    while not self.outgoing.empty():
                        message = self.outgoing.get_nowait()
                        if message.get('type') == 'board':
                            board = message  # só a prévia mais recente interessa
                        else:
                            pending += encode(message)
                    now = time.monotonic()
                    if not pending:
                        if board is not None:
                            pending += encode(board)
                            board = None
                        elif playing and now - sent > 1:
                            # Mostra ao servidor que a conexão continua viva.
                            pending += encode({'type': 'ping'})
                    ready, writable, _ = select.select([connection], [connection] if pending else [], [], 0.05)
                    if writable:
                        try:
                            del pending[:connection.send(pending)]
                            sent = now
                        except BlockingIOError:
                            pass
                    if ready:
                        try:
                            data = connection.recv(65536)
                        except BlockingIOError:
                            continue
                        if not data:
                            self.events.put({'type': 'disconnected'})
                            return
                        heard = now
                        for message in decoder.feed(data):
                            if message.get('type') in ('start', 'result'):
                                playing = message['type'] == 'start'
                            elif message.get('type') == 'lobby':
                                self.lobby = message
                            self.events.put(message)
                    elif playing and now - heard > CLIENT_SILENCE:
                        self.events.put({'type': 'error', 'message': 'O host parou de responder.'})
                        return
        except (OSError, ValueError, UnicodeError):
            if not self.stopped.is_set():
                self.events.put({'type': 'error', 'message': 'Não foi possível manter a conexão com o host.'})
        finally:
            self.closed = True

    def close(self):
        self.stopped.set()
        if self.socket is not None:
            try:
                self.socket.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        self.thread.join(timeout=3.5)
