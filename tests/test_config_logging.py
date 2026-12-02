"""Tests de la configuracion de logging de la app.

Sin `logging.basicConfig`, el logger raiz queda en WARNING y todos los
`logger.info` de la app (latencia por request, duracion de los refrescos de
cache) se descartan silenciosamente: la instrumentacion existe pero nunca
llega al log del servicio.

El test de tupla es el importante: en el cuerpo de una clase, un default con
coma final (`x: str = 'INFO',`) es una TUPLA en Python, no un string.
Pydantic-settings explota un campo con default tupla y el error aparece al
arrancar, no al escribir el codigo.
"""
from __future__ import annotations

import ast
import logging
import re
from pathlib import Path

import pytest

from app.config import settings

RAIZ = Path(__file__).parent.parent


class TestNivelDeLog:
    def test_log_nivel_es_string(self):
        """El default no debe ser tupla: 'INFO', en una clase, es ('INFO',)."""
        assert isinstance(settings.log_nivel, str)
        assert settings.log_nivel

    def test_log_nivel_es_un_nivel_valido(self):
        validos = {"CRITICAL", "ERROR", "WARNING", "INFO", "DEBUG", "NOTSET"}
        assert settings.log_nivel.upper() in validos

    def test_el_modulo_principal_configura_el_logging(self):
        """app.main debe llamar a basicConfig con force=True.

        Importante por dos motivos:
        - sin basicConfig, el logger raiz queda en WARNING y los logger.info
          de la app se descartan;
        - basicConfig() sin force=True es no-op si el root ya tiene handlers,
          y uvicorn los tiene: el nivel no se aplicaria en produccion.

        Se verifica el codigo y no el estado del proceso porque pytest
        reconfigura el logging del root y taparia el efecto real.
        """
        argumentos = self._argumentos_de_basic_config()
        assert argumentos is not None, "app.main no configura el logging"
        claves = {kw.arg for kw in argumentos.keywords if kw.arg}
        assert "force" in claves, (
            "basicConfig sin force=True no aplica el nivel en produccion: "
            "uvicorn ya instalo sus handlers en el logger raiz"
        )
        assert "level" in claves, "basicConfig sin level no cambia el nivel"
        valores = {ast.unparse(kw.value) for kw in argumentos.keywords if kw.arg}
        assert any("settings.log_nivel" in v for v in valores), (
            "el nivel de log debe venir de settings, no hardcodeado"
        )

    @staticmethod
    def _argumentos_de_basic_config() -> ast.Call | None:
        """Extrae la llamada a logging.basicConfig del AST de app/main.py."""
        arbol = ast.parse((RAIZ / "app" / "main.py").read_text(encoding="utf-8"))
        for nodo in ast.walk(arbol):
            if (
                isinstance(nodo, ast.Call)
                and isinstance(nodo.func, ast.Attribute)
                and nodo.func.attr == "basicConfig"
            ):
                return nodo
        return None

    def test_el_nivel_configurado_es_efectivo(self):
        """Reconfigura el logging como hace la app y comprueba el efecto."""
        raiz = logging.getLogger()
        handlers_previos = list(raiz.handlers)
        nivel_previo = raiz.level
        try:
            logging.basicConfig(
                level=getattr(logging, settings.log_nivel.upper(), logging.INFO),
                force=True,
            )
            assert raiz.getEffectiveLevel() <= logging.INFO
            assert logging.getLogger("g360").getEffectiveLevel() <= logging.INFO
        finally:
            raiz.handlers = handlers_previos
            raiz.setLevel(nivel_previo)


class TestBarridoDeDefaultsTupla:
    """Ninguna anotacion con default debe quedar como tupla en todo el codigo."""

    @pytest.mark.parametrize("directorio", ["app", "tests"])
    def test_sin_defaults_tupla(self, directorio):
        problemas = []
        for path in sorted((RAIZ / directorio).rglob("*.py")):
            arbol = ast.parse(path.read_text(encoding="utf-8-sig"))
            for nodo in ast.walk(arbol):
                if not isinstance(nodo, ast.ClassDef):
                    continue
                for stmt in nodo.body:
                    if not isinstance(stmt, ast.AnnAssign) or stmt.value is None:
                        continue
                    if isinstance(stmt.value, ast.Tuple):
                        problemas.append(
                            f"{path.relative_to(RAIZ)}:{stmt.lineno} "
                            f"{getattr(stmt.target, 'id', '?')}"
                        )
        assert not problemas, "defaults que son tupla: " + ", ".join(problemas)


class TestEnvExampleCompleto:
    """Toda variable de Settings debe estar documentada en .env.example."""

    def _campos_de_settings(self) -> set[str]:
        fuente = (RAIZ / "app" / "config.py").read_text(encoding="utf-8")
        return set(re.findall(r"^\s{4}([a-z_0-9]+):\s", fuente, re.M))

    def _vars_de_env_example(self) -> set[str]:
        contenido = (RAIZ / ".env.example").read_text(encoding="utf-8")
        return set(re.findall(r"^S1_([A-Z_0-9]+)=", contenido, re.M))

    def test_toda_variable_de_settings_esta_documentada(self):
        campos = self._campos_de_settings()
        documentadas = self._vars_de_env_example()
        faltantes = {c.upper() for c in campos} - documentadas
        assert not faltantes, "variables sin documentar: " + ", ".join(sorted(faltantes))

    def test_no_hay_variables_huerfanas(self):
        campos = self._campos_de_settings()
        documentadas = self._vars_de_env_example()
        huerfanas = {v for v in documentadas if v.lower() not in campos}
        assert not huerfanas, "variables sin usar en config: " + ", ".join(sorted(huerfanas))

    def test_log_nivel_esta_documentada(self):
        # El regex captura el nombre SIN el prefijo S1_.
        assert "LOG_NIVEL" in self._vars_de_env_example()
