"""Tests unitarios de TokensFuente (app/core/tokens.py).

Usa un reloj inyectable (constructor parametro `reloj`) para no dormir de
verdad y controlar con exactitud el umbral de huérfano (600 s).
"""
from __future__ import annotations

from app.core.tokens import Token, TokensFuente


class _Reloj:
    """Reloj inyectable que avanza solo cuando el test lo decide."""

    def __init__(self, inicio: float = 1000.0):
        self.now = inicio

    def __call__(self) -> float:
        return self.now


def _nuevo_tokens(reloj_now: float = 1000.0) -> TokensFuente:
    return TokensFuente(umbral_huerfano_seg=600.0, reloj=_Reloj(reloj_now))


class TestTokensFuente:
    def test_generation_monotona_no_vuelve_a_uno(self):
        """Tras adquirir + release, la siguiente generation es mayor (no 1)."""
        reloj = _Reloj()
        t = TokensFuente(reloj=reloj)
        tok1 = t.adquirir("general", "dueno-a")
        t.release("general", tok1)
        tok2 = t.adquirir("general", "dueno-b")
        assert tok2.generation == tok1.generation + 1
        assert tok2.generation == 2
        # generation_actual refleja el contador aunque no haya token vigente.
        t.release("general", tok2)
        assert t.generation_actual("general") == 2
        tok3 = t.adquirir("general", "dueno-c")
        assert tok3.generation == 3

    def test_huerfano_mas_de_600_s_recupera(self):
        """Con el token tomado hace > 600 s, intentar_adquirir recupera."""
        reloj = _Reloj(1000.0)
        t = TokensFuente(umbral_huerfano_seg=600.0, reloj=reloj)
        tok = t.adquirir("general", "dueno")
        assert t.es_valido("general", tok) is True
        reloj.now = 1000.0 + 601
        assert t.es_valido("general", tok) is False
        tok2 = t.intentar_adquirir("general", "otro")
        assert tok2 is not None
        assert tok2.generation == tok.generation + 1

    def test_en_exactamente_600_s_sigue_bloqueando(self):
        """En exactamente 600 s el token sigue bloqueando (comparacion estricta)."""
        reloj = _Reloj(1000.0)
        t = TokensFuente(umbral_huerfano_seg=600.0, reloj=reloj)
        tok = t.adquirir("general", "dueno")
        reloj.now = 1000.0 + 600
        assert t.es_valido("general", tok) is True
        assert t.intentar_adquirir("general", "otro") is None

    def test_release_token_de_otro_owner_no_borra_el_vigente(self):
        """release con owner/generation distintos no borra el token vigente."""
        reloj = _Reloj()
        t = TokensFuente(reloj=reloj)
        tok_vigente = t.adquirir("general", "dueno-a")
        tok_otro = Token(owner="dueno-b", generation=999, tomado_en=reloj.now)
        t.release("general", tok_otro)
        assert t.tiene_token("general") is True
        assert t.es_valido("general", tok_vigente) is True

    def test_release_token_correcto_si_borra(self):
        """release con el token correcto lo borra."""
        reloj = _Reloj()
        t = TokensFuente(reloj=reloj)
        tok = t.adquirir("general", "dueno")
        t.release("general", tok)
        assert t.tiene_token("general") is False

    def test_release_none_no_falla(self):
        """release(fuente, None) no falla ni borra el token vigente."""
        reloj = _Reloj()
        t = TokensFuente(reloj=reloj)
        t.adquirir("general", "dueno")
        t.release("general", None)
        assert t.tiene_token("general") is True

    def test_owner_unico_por_adquisicion(self):
        """Dos adquisiciones seguidas producen owners distintos (sufijo uuid4)."""
        reloj = _Reloj()
        t = TokensFuente(reloj=reloj)
        tok1 = t.adquirir("general", "dueno")
        tok2 = t.adquirir("general", "dueno")
        assert tok1.owner != tok2.owner
        assert tok1.owner.startswith("dueno:")
        assert tok2.owner.startswith("dueno:")
