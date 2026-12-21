from .routes import main_bp
from . import wall  # noqa: F401  (registers the ideas wall routes on main_bp)

__all__ = ['main_bp']
