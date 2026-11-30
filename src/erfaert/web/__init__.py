"""A small web front end for the agent: FastAPI backend plus one static page."""
from .app import Settings, create_app

__all__ = ["Settings", "create_app"]
