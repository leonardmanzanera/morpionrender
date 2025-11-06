"""
Module ``game``
-----------------

Ce module contient la logique minimale du jeu de morpion (tic‑tac‑toe) utilisée
par le serveur Socket.IO. Il s'agit d'une implémentation simple destinée à
prendre en charge des parties à deux joueurs sans variantes ni pouvoirs. Les
fonctions d'intelligence artificielle ou de modes dynamiques ont été retirées
afin d'alléger le code et de le rendre plus clair. Les seules opérations
exposées sont celles nécessaires au déroulement de la version classique du
jeu : poser un symbole, vérifier les conditions de victoire ou de match nul,
changer de tour et fournir l'état courant de la grille.
"""

from dataclasses import dataclass, field
from typing import List


@dataclass
class GameLogic:
    """Logique principale pour une partie de morpion classique."""
    grid_vals: List[str] = field(default_factory=lambda: [' '] * 9)
    turn: str = 'X'
    game_over: bool = False

    def place(self, idx: int, sym: str) -> None:
        """
        Place le symbole ``sym`` sur la case d'indice ``idx``. Aucune
        vérification n'est réalisée ici ; l'appelant doit s'assurer que
        l'indice est libre et que la partie n'est pas terminée.
        """
        self.grid_vals[idx] = sym

    def is_winner(self, sym: str) -> bool:
        """Retourne ``True`` si le joueur ``sym`` a complété une ligne, une
        colonne ou une diagonale gagnante."""
        lines = [
            [0, 1, 2], [3, 4, 5], [6, 7, 8],  # lignes horizontales
            [0, 3, 6], [1, 4, 7], [2, 5, 8],  # colonnes verticales
            [0, 4, 8], [2, 4, 6],            # diagonales
        ]
        return any(all(self.grid_vals[i] == sym for i in line) for line in lines)

    def is_full(self) -> bool:
        """Indique si toutes les cases de la grille sont occupées."""
        return ' ' not in self.grid_vals

    def swap_turn(self) -> None:
        """Inverse le tour courant entre 'X' et 'O'."""
        self.turn = 'O' if self.turn == 'X' else 'X'

    def get_state(self) -> dict:
        """Renvoie l'état courant de la partie pour un envoi au client."""
        return {
            'grid': self.grid_vals,
            'turn': self.turn,
            'status': self.get_status(),
        }

    def get_status(self) -> str:
        """Renvoie une chaîne indiquant le tour actuel (ex. « Tour de X »)."""
        return f"Tour de {self.turn}"