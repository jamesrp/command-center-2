"""Loads private adapters that live outside this repository.

The configuration file lists them. Each is a Python file, or a directory with
__init__.py, that defines register(app, settings). It runs with the same rights
as this program, so list only code you trust.
"""
import importlib.util
import sys


def register(app):
    for number, extension in enumerate(app.config.extensions if app.config else ()):
        path = extension['path']
        file = path / '__init__.py' if path.is_dir() else path
        name = 'command_center_extension_' + str(number)
        try:
            spec = importlib.util.spec_from_file_location(
                name, file, submodule_search_locations=[str(path)] if path.is_dir() else None)
            module = importlib.util.module_from_spec(spec)
            sys.modules[name] = module  # A directory can then import its own files with "from . import x".
            spec.loader.exec_module(module)
            module.register(app, extension['settings'])
        except Exception as error:
            raise ValueError('Extension ' + str(path) + ' could not be loaded: ' + type(error).__name__ + ': ' + str(error)) from error
