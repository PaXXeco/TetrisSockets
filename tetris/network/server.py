import os
import random
import select
import socket
import threading
import time

from tetris.network.protocol import (Decoder, encode, valid_board, clean_name, MAX_PLAYERS,
                                     SERVER_SILENCE)

FAILURES = (OSError, ValueError, UnicodeError)


class Player:
    def __init__(self, connection):
        self.socket = connection
        self.decoder = Decoder()
        self.name = ''
        self.score = 0
        self.alive = True
        self.buffer = bytearray()  # bytes aguardando espaço na rede
        self.heard = time.monotonic()

    def read(self):
        try:
            data = self.socket.recv(65536)
        except BlockingIOError:
            return []
        if not data:
            raise ConnectionError('Jogador desconectado')
        self.heard = time.monotonic()
        return self.decoder.feed(data)

    def send(self, message, optional=False):
        """Devolve False se o jogador não puder mais receber mensagens.

        Mensagens opcionais (prévias de tabuleiro) são descartadas enquanto a
        rede do jogador estiver travada, para não acumular quadros velhos.
        """
        if self.socket is None:
            return False
        if optional and self.buffer:
            return True
        self.buffer += encode(message)
        return len(self.buffer) <= 262144 and self.flush()

    def flush(self):
        try:
            while self.buffer:
                del self.buffer[:self.socket.send(self.buffer)]
        except BlockingIOError:
            pass  # sem espaço agora; o restante vai na próxima rodada
        except OSError:
            return False
        return True

    def close(self):
        if self.socket is not None:
            self.socket.close()
            self.socket = None


class Server:
    """Servidor da sala; o próprio host também entra como cliente.

    Os jogadores entram na sala até o host chamar start_game(). Quando a
    partida termina, quem continua conectado volta para a mesma sala.
    """

    def __init__(self, port, host='0.0.0.0'):
        self.listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            # Sem isso, as conexões da partida anterior seguram a porta por
            # cerca de um minuto (TIME_WAIT) e não dá para hospedar de novo.
            # No Windows a opção deixaria dois hosts abrirem a mesma porta.
            if os.name != 'nt':
                self.listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            self.listener.bind((host, port))
            self.listener.listen(MAX_PLAYERS)
            self.listener.settimeout(0.2)
        except OSError:
            self.listener.close()
            raise
        self.port = self.listener.getsockname()[1]
        self.stopped = threading.Event()
        self.start_requested = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def start_game(self):
        """Pedido do host; só vale com pelo menos dois jogadores na sala."""
        self.start_requested.set()

    def _run(self):
        players = []
        try:
            returning = False
            while self._lobby(players, returning):
                self._game(players)
                # De volta à sala: saem os que caíram e todos podem jogar de novo.
                players[:] = [player for player in players if player.socket is not None]
                for player in players:
                    player.socket.settimeout(2)
                    player.alive, player.score = True, 0
                returning = True
        finally:
            for player in players:
                player.close()
            self.listener.close()

    def _unique_name(self, name, players):
        taken = {player.name.casefold() for player in players}
        candidate, number = name, 2
        while candidate.casefold() in taken:
            candidate = f'{name} ({number})'
            number += 1
        return candidate

    def _lobby(self, players, announce=False):
        self.start_requested.clear()
        changed = announce  # ao voltar de uma partida, reenvia a lista a todos
        while not self.stopped.is_set():
            named = [player for player in players if player.name]
            if changed:
                names = [player.name for player in named]
                for index, player in enumerate(named):
                    player.send({'type': 'lobby', 'players': names, 'you': index})
                changed = False
            if self.start_requested.is_set():
                self.start_requested.clear()
                if len(named) >= 2:
                    for player in players:
                        if not player.name:
                            player.close()
                    players[:] = named
                    return True
            ready, _, _ = select.select([self.listener] + [p.socket for p in players], [], [], 0.1)
            for connection in ready:
                if connection is self.listener:
                    try:
                        client, _ = self.listener.accept()
                    except OSError:
                        continue
                    client.settimeout(2)
                    # Envia as mensagens pequenas (ataques) sem esperar acumular.
                    client.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                    player = Player(client)
                    if len(players) >= MAX_PLAYERS:
                        player.send({'type': 'error', 'message': 'A sala está cheia.'})
                        player.close()
                    else:
                        players.append(player)
                    continue
                player = next(p for p in players if p.socket is connection)
                try:
                    for message in player.read():
                        kind = message.get('type')
                        if player.name and kind in ('board', 'attack', 'game_over', 'ping'):
                            continue  # restos da partida que acabou de terminar
                        name = clean_name(message.get('name'))
                        if kind != 'hello' or player.name or not name:
                            raise ValueError('Mensagem inválida')
                        player.name = self._unique_name(name, players)
                        changed = True
                except FAILURES:
                    changed = changed or bool(player.name)
                    player.close()
                    players.remove(player)
        return False

    def _game(self, players):
        eliminated = []  # na ordem em que saíram da partida

        def send(player, message, optional=False):
            if player.socket is not None and not player.send(message, optional):
                drop(player)

        def eliminate(player):
            if player.alive:
                player.alive = False
                eliminated.append(player)
                for other in players:
                    if other is not player:
                        send(other, {'type': 'eliminated', 'player': players.index(player)})

        # Quem desconecta ou manda mensagem inválida sai da partida; os outros continuam.
        def drop(player):
            player.close()
            eliminate(player)

        # Sem bloqueio: um jogador com a rede travada não segura os outros.
        for player in players:
            player.socket.setblocking(False)
            player.heard = time.monotonic()
        pinged = time.monotonic()
        seed = random.SystemRandom().randrange(2 ** 63)
        names = [player.name for player in players]
        for index, player in enumerate(players):
            send(player, {'type': 'start', 'seed': seed, 'player': index, 'names': names})

        while not self.stopped.is_set():
            alive = [player for player in players if player.alive]
            if len(alive) <= 1:
                # O vencedor vem primeiro; depois, do último ao primeiro eliminado.
                ranking = [{'player': players.index(player), 'name': player.name, 'score': player.score}
                           for player in alive + eliminated[::-1]]
                for player in players:
                    player.send({'type': 'result', 'won': player.alive, 'ranking': ranking})
                # Espera o resultado sair antes de fechar as conexões.
                deadline = time.monotonic() + 3
                while time.monotonic() < deadline:
                    waiting = [p for p in players if p.socket is not None and p.buffer]
                    if not waiting:
                        break
                    select.select([], [p.socket for p in waiting], [], 0.1)
                    for player in waiting:
                        if not player.flush():
                            player.close()
                for player in players:
                    if player.buffer:
                        player.close()  # não recebeu o resultado a tempo
                return
            ready, writable, _ = select.select([self.listener] + [p.socket for p in players if p.socket is not None],
                                               [p.socket for p in players if p.socket is not None and p.buffer],
                                               [], 0.1)
            for player in players:
                if player.socket in writable and not player.flush():
                    drop(player)
            for connection in ready:
                if connection is self.listener:
                    # A sala só volta a aceitar jogadores quando a partida acabar.
                    try:
                        client, _ = self.listener.accept()
                    except OSError:
                        continue
                    client.settimeout(2)
                    late = Player(client)
                    late.send({'type': 'error', 'message': 'Partida em andamento. Tente quando ela acabar.'})
                    late.close()
                    continue
                player = next((p for p in players if p.socket is connection), None)
                if player is None:
                    continue
                try:
                    for message in player.read():
                        kind = message.get('type')
                        if kind == 'board' and valid_board(message):
                            player.score = message['score']
                            for other in players:
                                if other is not player:
                                    send(other, {'type': 'board', 'player': players.index(player),
                                                 'grid': message['grid'], 'score': message['score']},
                                         optional=True)
                        elif kind == 'attack' and type(message.get('lines')) is int and message['lines'] in (1, 2, 4):
                            # O alvo vem do atacante. Se ele acabou de sair (ou não veio),
                            # o lixo vai para o próximo jogador vivo na ordem da sala.
                            index = players.index(player)
                            wanted = message.get('target')
                            start = wanted if type(wanted) is int and 0 <= wanted < len(players) else index + 1
                            ring = [players[(start + step) % len(players)] for step in range(len(players))]
                            targets = [other for other in ring if other.alive and other is not player]
                            if player.alive and targets:
                                holes = [random.randrange(10) for _ in range(message['lines'])]
                                send(targets[0], {'type': 'garbage', 'holes': holes})
                        elif kind == 'ping':
                            pass
                        elif kind == 'game_over':
                            score = message.get('score')
                            if type(score) is int and 0 <= score <= 1000000000:
                                player.score = score
                            # Se todos perderem quase juntos, o último que restou vence.
                            if sum(other.alive for other in players) > 1:
                                eliminate(player)
                        else:
                            raise ValueError('Mensagem inválida')
                except FAILURES:
                    drop(player)
            # Quem fica muito tempo sem mandar nada (cabo solto, PC travado) sai da partida.
            now = time.monotonic()
            for player in players:
                if player.socket is not None and now - player.heard > SERVER_SILENCE:
                    drop(player)
            # O servidor também avisa que está vivo: sem isso, quem joga contra alguém
            # com o jogo congelado não receberia nada e acharia que o host caiu.
            if now - pinged >= 1:
                pinged = now
                for player in players:
                    send(player, {'type': 'ping'}, optional=True)

    def close(self):
        self.stopped.set()
        self.thread.join(timeout=3)
        self.listener.close()
