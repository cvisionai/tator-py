import importlib

from .client import OpenAPIClient, get_api
from .api_object import APIObject
from .models import ModelFactory


def __getattr__(name):
    """Lazy-load tator_openapi subpackage to avoid circular import."""
    if name == "tator_openapi":
        return importlib.import_module(f"{__name__}.tator_openapi")
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
