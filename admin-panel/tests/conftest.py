"""Fija el directorio de templates para pruebas fuera de Docker."""
import os
import pathlib

# admin-panel/main.py hardcodea /app/templates; en tests usamos la ruta real
os.environ.setdefault(
    "TEMPLATES_DIR",
    str(pathlib.Path(__file__).resolve().parent.parent / "templates"),
)

import fastapi.templating  # noqa: E402
import jinja2  # noqa: E402

# Parchamos antes de importar main para que templates apunte al dir local
_real_init = fastapi.templating.Jinja2Templates.__init__

def _patched_init(self, directory=None, **kwargs):  # type: ignore[override]
    if directory == "/app/templates":
        directory = os.environ["TEMPLATES_DIR"]
    _real_init(self, directory=directory, **kwargs)

fastapi.templating.Jinja2Templates.__init__ = _patched_init  # type: ignore[method-assign]
