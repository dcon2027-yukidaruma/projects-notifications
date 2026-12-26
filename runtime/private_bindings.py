"""Load validated private deployment values without modifying signed release bytes.

Only string constants in verified first-party modules are substituted. Values
cannot introduce Python statements. Vendor code and files outside the release
are never transformed. No tokens, environment values or key material belong here.
"""

import ast
from contextlib import contextmanager
import hashlib
import importlib.abc
import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import re
import stat
import sys


class BindingError(ValueError):
    pass


def fingerprint(data):
    return hashlib.sha256(data).hexdigest()


def valid_value(value, kind):
    patterns = {
        "discord_id": r"[1-9][0-9]{16,19}",
        "github_node": r"[A-Za-z][A-Za-z0-9_-]{3,150}",
        "hex8": r"[a-f0-9]{8}",
        "sha256": r"[a-f0-9]{64}",
        "slug": r"[A-Za-z0-9][A-Za-z0-9_-]{0,99}",
        "sheet_id": r"[A-Za-z0-9_-]{20,100}",
        "service_account": r"[a-z0-9-]+@[a-z0-9-]+\.iam\.gserviceaccount\.com",
    }
    return (
        isinstance(value, str)
        and kind in patterns
        and re.fullmatch(patterns[kind], value) is not None
    )


def load(path, schema):
    path = Path(path)
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 65536:
        raise BindingError("private_bindings_file_invalid")
    if os.name == "posix":
        info = path.stat()
        if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600:
            raise BindingError("private_bindings_owner_or_mode")
    value = json.loads(path.read_text(encoding="utf-8"))
    if set(value) != {"version", "replacements"} or value["version"] != 1:
        raise BindingError("private_bindings_schema")
    replacements = value["replacements"]
    if not isinstance(replacements, dict) or set(replacements) != set(schema):
        raise BindingError("private_bindings_inventory")
    for placeholder, kind in schema.items():
        actual = replacements[placeholder]
        if not valid_value(actual, kind) or actual == placeholder:
            raise BindingError("private_bindings_value_invalid")
    return replacements


class Constants(ast.NodeTransformer):
    def __init__(self, replacements):
        self.replacements = replacements
        self.pattern = re.compile(
            "|".join(re.escape(s) for s in sorted(replacements, key=len, reverse=True))
        )

    def visit_Constant(self, node):
        if isinstance(node.value, str):
            node.value = self.pattern.sub(
                lambda match: self.replacements[match.group()], node.value
            )
        return node


def manifests(root):
    root = Path(root).resolve()
    expected = {}
    for base in (root, root / "runtime"):
        manifest = json.loads((base / "MANIFEST.sha256.json").read_text(encoding="utf-8"))
        for relative, digest in manifest.items():
            path = base / relative
            if path.is_symlink() or not path.resolve().is_relative_to(base) or not path.is_file():
                raise BindingError("release_path_invalid")
            if fingerprint(path.read_bytes()) != digest:
                raise BindingError("release_file_hash_mismatch")
            if path.suffix == ".py" and "vendor" not in path.relative_to(base).parts:
                expected[path.resolve()] = digest
    return expected


class Loader(importlib.abc.Loader):
    def __init__(self, path, digest, replacements):
        self.path, self.digest, self.replacements = path, digest, replacements

    def create_module(self, spec):
        return None

    def exec_module(self, module):
        data = self.path.read_bytes()
        if fingerprint(data) != self.digest:
            raise BindingError("release_file_changed_during_load")
        tree = Constants(self.replacements).visit(ast.parse(data, filename=str(self.path)))
        module.__file__ = str(self.path)
        exec(compile(tree, str(self.path), "exec", dont_inherit=True), module.__dict__)


class Finder(importlib.abc.MetaPathFinder):
    def __init__(self, files, replacements):
        self.files, self.replacements = files, replacements

    def find_spec(self, fullname, path=None, target=None):
        spec = importlib.machinery.PathFinder.find_spec(fullname, path)
        if spec is None or spec.origin is None:
            return None
        origin = Path(spec.origin).resolve()
        if origin not in self.files:
            return None
        return importlib.util.spec_from_file_location(
            fullname,
            origin,
            loader=Loader(origin, self.files[origin], self.replacements),
            submodule_search_locations=spec.submodule_search_locations,
        )


@contextmanager
def application(root, bindings_file):
    root = Path(root).resolve()
    schema = json.loads((root / "runtime/bindings.schema.json").read_text(encoding="utf-8"))
    replacements = load(bindings_file, schema)
    files = manifests(root)
    finder = Finder(files, replacements)
    previous = {
        name: module
        for name, module in list(sys.modules.items())
        if getattr(module, "__file__", None) and Path(module.__file__).resolve() in files
    }
    for name in previous:
        del sys.modules[name]
    old_path = sys.path[:]
    sys.path[:0] = [
        str(root / "runtime"),
        str(root / "task/projects-change-bot"),
        str(root / "task-2"),
    ]
    sys.meta_path.insert(0, finder)
    try:
        import entrypoint

        yield entrypoint
    finally:
        sys.meta_path.remove(finder)
        for name, module in list(sys.modules.items()):
            if getattr(module, "__file__", None) and Path(module.__file__).resolve() in files:
                del sys.modules[name]
        sys.modules.update(previous)
        sys.path[:] = old_path
