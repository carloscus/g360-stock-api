"""Configuracion de pytest.

Sin esto, el ejecutable `pytest` no encuentra el paquete `app` (que vive en la
raiz del repo y no esta instalado). `python -m pytest` funciona porque agrega
el directorio actual al sys.path, pero el comando de verificacion del repo
declarado en AGENTS.md es `pytest`. Este archivo pone la raiz del repo en el
sys.path para que ambos sean equivalentes.
"""

import sys
from pathlib import Path

# conftest.py vive en la raiz del repo, asi que .parent ES la raiz.
RAIZ = Path(__file__).resolve().parent
if str(RAIZ) not in sys.path:
    sys.path.insert(0, str(RAIZ))
