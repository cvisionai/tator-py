import importlib

import pytest

import tator


def test_openapi_tator_openapi_attribute_does_not_recurse():
    openapi = tator.openapi
    openapi.__dict__.pop("tator_openapi", None)

    module = openapi.tator_openapi

    assert module is importlib.import_module("tator.openapi.tator_openapi")
    assert hasattr(module, "exceptions")
    assert module.exceptions.ApiException is tator.exceptions.ApiException


def test_openapi_unknown_attribute_raises_attribute_error():
    with pytest.raises(AttributeError):
        tator.openapi.does_not_exist
