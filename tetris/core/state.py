from collections import deque

from tetris.core.board import create_grid, valid_space, check_lost, clear_rows
from tetris.core.piece import Piece, convert_shape_format
from tetris.core.sequence import PieceSequence
from tetris.core.shapes import shapes
from tetris.config import rows, columns

# Pontos por linhas limpas de uma vez, multiplicados pelo nível.
LINE_SCORES = {1: 100, 2: 300, 3: 500, 4: 800}

# Estado de uma partida, sem depender do pygame
class GameState(object):
    def __init__(self, sequence=None):
        # Compartilhe a sequência entre jogadores, mantendo um iterador por estado.
        self._piece_types = iter(sequence if sequence is not None else PieceSequence())
        self.score = 0
        self.lines = 0
        self.locked_positions = {}  # (x,y):(255,0,0)
        self.grid = create_grid(self.locked_positions)
        self.current_piece = self._new_piece()
        self.next_pieces = deque(self._new_piece() for _ in range(5))
        self.hold_piece = None
        self.can_hold = True
        self.change_piece = False
        self.overflow = False

    @property
    def next_piece(self):
        return self.next_pieces[0]

    # Sobe um nível a cada 10 linhas limpas.
    @property
    def level(self):
        return self.lines // 10 + 1

    # Segundos entre uma queda e outra: 15% mais rápido por nível, até o limite.
    @property
    def fall_speed(self):
        return max(0.05, 0.27 * 0.85 ** (self.level - 1))

    def _new_piece(self):
        return Piece(5, 0, shapes[next(self._piece_types)])

    def refresh_grid(self):
        self.grid = create_grid(self.locked_positions)

    def move(self, dx, dy):
        self.current_piece.x += dx
        self.current_piece.y += dy
        if not valid_space(self.current_piece, self.grid):
            self.current_piece.x -= dx
            self.current_piece.y -= dy

    def rotate(self):
        piece = self.current_piece
        piece.rotation = (piece.rotation + 1) % len(piece.shape)
        # Encostada na parede ou na pilha, a peça desliza até duas colunas para caber.
        x = piece.x
        for dx in (0, 1, -1, 2, -2):
            piece.x = x + dx
            if valid_space(piece, self.grid):
                return
        piece.x = x
        piece.rotation = (piece.rotation - 1) % len(piece.shape)

    # Queda automática: se a peça não pode descer, ela é travada no próximo update
    def fall(self):
        self.current_piece.y += 1
        if not valid_space(self.current_piece, self.grid) and self.current_piece.y > 0:
            self.current_piece.y -= 1
            self.change_piece = True

    def hard_drop(self):
        self.refresh_grid()
        while True:
            self.current_piece.y += 1
            if not valid_space(self.current_piece, self.grid):
                self.current_piece.y -= 1
                break
        self.change_piece = True

    # Onde a peça atual vai parar se cair em linha reta (peça fantasma).
    def ghost_positions(self):
        piece = self.current_piece
        grid = create_grid(self.locked_positions)
        y = piece.y
        if valid_space(piece, grid):
            while valid_space(piece, grid):
                piece.y += 1
            piece.y -= 1
        positions = convert_shape_format(piece)
        piece.y = y
        return positions

    # Guarda a peça atual e traz a guardada (ou a próxima da fila).
    # Só vale uma vez por peça: libera de novo quando a peça em jogo travar.
    def hold(self):
        if not self.can_hold or self.change_piece:
            return False
        held = self.hold_piece
        self.hold_piece = Piece(5, 0, self.current_piece.shape)
        if held is None:
            self.current_piece = self.next_pieces.popleft()
            self.next_pieces.append(self._new_piece())
        else:
            self.current_piece = held
        self.can_hold = False
        self.refresh_grid()
        if not valid_space(self.current_piece, self.grid):
            self.overflow = True
        return True

    # Desenha a peça atual no grid e, se ela travou, troca de peça e limpa as linhas
    def update(self):
        cleared = 0
        shape_pos = convert_shape_format(self.current_piece)

        for x, y in shape_pos:
            if 0 <= y < rows and 0 <= x < columns:
                self.grid[y][x] = self.current_piece.color

        if self.change_piece:
            for pos in shape_pos:
                self.locked_positions[pos] = self.current_piece.color
            self.current_piece = self.next_pieces.popleft()
            self.next_pieces.append(self._new_piece())
            self.change_piece = False
            self.can_hold = True
            cleared = clear_rows(self.grid, self.locked_positions)
            self.score += LINE_SCORES.get(cleared, 0) * self.level
            self.lines += cleared
            self.refresh_grid()
            if not valid_space(self.current_piece, self.grid):
                self.overflow = True
        return cleared

    def add_garbage(self, holes):
        for hole in holes:
            if any(y <= 0 for x, y in self.locked_positions):
                self.overflow = True
            self.locked_positions = {(x, y - 1): color
                                     for (x, y), color in self.locked_positions.items()}
            self.locked_positions.update({(x, rows - 1): (120, 120, 120)
                                          for x in range(columns) if x != hole})
        self.refresh_grid()
        # A peça em jogo sobe junto com a pilha em vez de causar a derrota.
        while not valid_space(self.current_piece, self.grid):
            self.current_piece.y -= 1

    def lost(self):
        return self.overflow or check_lost(self.locked_positions)
