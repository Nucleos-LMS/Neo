"""Domain modules.

A client that moved into its app's plugin keeps answering to its old name:
``neo.domain.<slug>`` is ``neo.domain.app_plugins.<slug>.client``, also for
``python -m``. A plugin whose modules had other names lists them in its
``old_names.json`` (``{"<old name>": "<submodule>"}``). Skills, app scripts and reminders saved on a deployment use the
old name, and no release can rewrite them. A real module always wins."""
import importlib
import importlib.abc
import importlib.machinery
import importlib.util
import json
import sys
from pathlib import Path

_PLUGINS = Path(__file__).resolve().parent / "app_plugins"


_old: dict[str, tuple[str, str]] | None = None


def _moved(name: str) -> tuple[str, str] | None:
    """``(slug, submodule)`` the old name ``neo.domain.<name>`` now lives in."""
    global _old
    if (_PLUGINS / name / "client.py").is_file():
        return name, "client"
    if _old is None:
        found: dict[str, tuple[str, str]] = {}
        for f in sorted(_PLUGINS.glob("*/old_names.json")):
            try:
                for old, sub in json.loads(f.read_text(encoding="utf-8")).items():
                    if (f.parent / f"{sub}.py").is_file():
                        found.setdefault(old, (f.parent.name, sub))
            except (OSError, ValueError, AttributeError):
                continue  # one bad list never breaks another app's names
        _old = found
    return _old.get(name)


class _MovedClient(importlib.abc.MetaPathFinder, importlib.abc.InspectLoader):
    def find_spec(self, fullname, path=None, target=None):
        pkg, _, name = fullname.rpartition(".")
        where = _moved(name) if pkg == __name__ else None
        if where is None:
            return None
        return importlib.machinery.ModuleSpec(
            fullname, self, origin=str(_PLUGINS / where[0] / f"{where[1]}.py"))

    @staticmethod
    def _real(fullname: str) -> str:
        slug, sub = _moved(fullname.rpartition(".")[2])
        return f"{__name__}.app_plugins.{slug}.{sub}"

    def create_module(self, spec):
        module = importlib.import_module(self._real(spec.name))
        spec.loader_state = module.__spec__
        return module

    def exec_module(self, module):
        # The one module object under two names; it keeps its own identity.
        spec = module.__spec__
        if spec.loader_state is not None and spec.loader is self:
            module.__spec__ = spec.loader_state
            module.__loader__ = module.__spec__.loader

    def get_code(self, fullname):  # python -m
        spec = importlib.util.find_spec(self._real(fullname))
        return spec.loader.get_code(spec.name)

    def get_source(self, fullname):
        spec = importlib.util.find_spec(self._real(fullname))
        return spec.loader.get_source(spec.name)


if not any(type(f).__name__ == "_MovedClient" for f in sys.meta_path):
    sys.meta_path.append(_MovedClient())
