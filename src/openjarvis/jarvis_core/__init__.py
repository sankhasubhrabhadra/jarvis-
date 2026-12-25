"""JARVIS Core modular assistant package.

Provides unified AI brain routing, persistent SQLite memory, safe Windows
automation, separated web intelligence, explicit computer vision, voice APIs,
and a FastAPI router mounted under ``/api/jarvis``.
"""

from openjarvis.jarvis_core.routes import router as jarvis_core_router

__all__ = ["jarvis_core_router"]
