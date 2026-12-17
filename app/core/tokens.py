"""Tokens de descarga por fuente con owner y generation.

Cada fuente de datos (general / sucursales) tiene un token que identifica a
quien esta haciendo la descarga (owner) y una generation que se incrementa
en cada adquisicion exitosa. Permite detectar tokens huérfanos: si un hilo
muere mientras tiene el token, la generation del token queda rezagada respecto
a la generation actual y cualquier operacion que use ese token se rechaza.

El umbral de huérfano es 600 s >= 2 x (126 + 60 + 30) = 432 s (margen >= 2x, segun NH-3).
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Optional


@dataclass
class Token:
    owner: str = ""
    generation: int = 0
    tomado_en: float = field(default_factory=time.monotonic)


class TokensFuente:
    """Registro de tokens por fuente con deteccion de huérfanos.

    Thread-safe: todas las mutaciones pasan por el lock interno.
    """

    def __init__(self, umbral_huerfano_seg: float = 600.0, reloj=time.monotonic):
        self._lock = threading.Lock()
        self._tokens: dict[str, Token] = {}
        self._umbral_huerfano_seg = umbral_huerfano_seg
        self._reloj = reloj

    def _ahora(self) -> float:
        return self._reloj()

    def adquirir(self, fuente: str, owner: str) -> Token:
        """Crea/renueva el token de una fuente para un owner.

        Incrementa la generation. Cualquier token previo con menor generation
        se vuelve huérfano y queda inutilizable.
        """
        with self._lock:
            token = self._tokens.get(fuente)
            if token is None:
                token = Token(owner=owner, generation=1, tomado_en=self._ahora())
            else:
                token = Token(
                    owner=owner,
                    generation=token.generation + 1,
                    tomado_en=self._ahora(),
                )
            self._tokens[fuente] = token
            return token

    def intentar_adquirir(
        self, fuente: str, owner: str
    ) -> Optional[Token]:
        """Intenta adquirir el token de la fuente de forma atomica (try_acquire).

        Retorna None si ya hay un token vigente (no huérfano): el llamante es
        perdedor y no debe descargar. Crea un nuevo token (generation+1) si no
        hay ninguno, o si el token existente ya es huérfano (se recupera).
        """
        with self._lock:
            actual = self._tokens.get(fuente)
            if actual is not None and (self._ahora() - actual.tomado_en) <= self._umbral_huerfano_seg:
                return None
            token = Token(
                owner=owner,
                generation=(actual.generation + 1 if actual else 1),
                tomado_en=self._ahora(),
            )
            self._tokens[fuente] = token
            return token

    def es_valido(self, fuente: str, token: Token) -> bool:
        """True si el token sigue vigente (coincide owner+generation y no es huérfano)."""
        with self._lock:
            actual = self._tokens.get(fuente)
            if actual is None:
                return False
            if actual.owner != token.owner or actual.generation != token.generation:
                return False
            # Deteccion de huérfano: el token no puede estar tomado mas de
            # umbral_huerfano_seg sin ser renovado.
            if self._ahora() - token.tomado_en > self._umbral_huerfano_seg:
                return False
            return True

    def es_huerfano(self, fuente: str, token: Token) -> bool:
        """True si el token pertenece a la fuente pero ya es huérfano."""
        with self._lock:
            actual = self._tokens.get(fuente)
            if actual is None:
                return False
            if actual.owner != token.owner or actual.generation != token.generation:
                return True  # generation distinta -> pertenece a otro ciclo
            return self._ahora() - token.tomado_en > self._umbral_huerfano_seg

    def release(self, fuente: str, token: Optional[Token]) -> None:
        """Libera el token solo si sigue siendo el vigente (no borra uno mas nuevo).

        Tolerar token=None para no fallar cuando quien adquirio no dejo token
        propio que liberar.
        """
        if token is None:
            return
        with self._lock:
            actual = self._tokens.get(fuente)
            if (
                actual is not None
                and actual.owner == token.owner
                and actual.generation == token.generation
            ):
                self._tokens.pop(fuente, None)

    def generation_actual(self, fuente: str) -> int:
        with self._lock:
            actual = self._tokens.get(fuente)
            return actual.generation if actual else 0

    def tiene_token(self, fuente: str) -> bool:
        with self._lock:
            return fuente in self._tokens
